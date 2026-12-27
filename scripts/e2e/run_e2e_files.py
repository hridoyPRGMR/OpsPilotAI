"""End-to-end test of file mode: real engine + real gateway on a SQLite data file, scripted (stub) model.

Proves, with nothing but the two services and a CSV / Excel file: a file can be uploaded and asked about at once;
only an operator can add data; personal data is masked (including a character-by-character probe through COUNT);
unsafe SQL never runs and never changes the file; and the setup assistant speaks about files, not servers.
No database server is needed.

    python scripts/e2e/run_e2e_files.py
"""

import glob
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

import run_e2e as base
from run_e2e import ENGINE, ENGINE_KEY, GATEWAY, HERE, KEYS, ROOT, STUB, ask, call, check, column, start, wait_http

CSV = """id,name,email,country,nights,rate,checkin
1,Ana,ana@example.com,Spain,3,120.50,2025-01-04
2,Bo,bo@example.com,Norway,1,99,2025-01-19
3,Cy,cy@example.com,Spain,5,150.25,2025-02-02
4,Di,di@example.com,Chile,2,80,2025-02-11
5,Ed,ed@example.com,Norway,4,130,2025-03-07
"""
BANGLA = "নাম,শহর\nআনা,ঢাকা\nবিজয়,চট্টগ্রাম\n"


def upload(client: str, name: str, content: bytes, replace: bool = False):
    url = f"http://127.0.0.1:{GATEWAY}/api/data/upload?filename={urllib.request.quote(name)}" + ("&replace=true" if replace else "")
    req = urllib.request.Request(url, method="POST", data=content)
    req.add_header("Content-Type", "application/octet-stream")
    req.add_header("X-Api-Key", KEYS[client])
    try:
        with urllib.request.urlopen(req, timeout=120) as res:
            return res.status, json.loads(res.read().decode())
    except urllib.error.HTTPError as err:
        raw = err.read().decode()
        return err.code, (json.loads(raw) if raw[:1] == "{" else raw)


def workbook(path: Path) -> None:
    code = ("import sys, openpyxl; wb = openpyxl.Workbook(); r = wb.active; r.title = 'rooms'; r.append(['id', 'room']);"
            "[r.append(x) for x in [(1, 'Sea view'), (2, 'Garden'), (3, 'Attic')]];"
            "s = wb.create_sheet('stays'); s.append(['guest_id', 'room_id']);"
            "[s.append(x) for x in [(1, 1), (2, 2), (3, 1)]]; wb.save(sys.argv[1])")
    subprocess.run(["uv", "run", "--offline", "python", "-c", code, str(path)], cwd=ROOT / "ai-engine", check=True)


def serve() -> None:
    """--serve keeps the stack up for the browser; --empty (with --serve) stops before any data is uploaded."""
    if "--serve" not in sys.argv:
        return
    stop = Path(tempfile.gettempdir()) / "opspilot-e2e-stop"
    stop.unlink(missing_ok=True)
    print(f"\nServing http://127.0.0.1:{GATEWAY}/setup (keys: {KEYS}). Create {stop} to stop.", flush=True)
    while not stop.exists():
        time.sleep(1)


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="opspilot-e2e-files-"))
    data = tmp / "data.sqlite"
    audit_dir = tmp / "audit"
    start([sys.executable, str(HERE / "stub_llm.py"), str(STUB), str(HERE / "scenarios_files.json")], {}, HERE, "stub")
    start(["uv", "run", "--offline", "python", "-m", "uvicorn", "opspilot_ai_engine.main:app", "--port", str(ENGINE)],
          {"ENGINE_API_KEY": ENGINE_KEY, "DB_DIALECT": "sqlite", "DATABASE_URL": f"sqlite:///{data.as_posix()}",
           "FILE_IMPORT": "true", "STATE_PATH": str(tmp / "engine-state.sqlite"),
           "LLM_BASE_URL": f"http://127.0.0.1:{STUB}/v1", "EMBEDDING_BASE_URL": f"http://127.0.0.1:{STUB}/v1",
           "EMBEDDING_DIMENSIONS": "8", "LLM_MAX_ATTEMPTS": "2"},
          ROOT / "ai-engine", "engine-files")
    wait_http(f"http://127.0.0.1:{ENGINE}/healthz", "engine-files")

    subprocess.run(["dotnet", "build", "OpsPilotAI.csproj", "-v", "q", "--nologo"], cwd=ROOT, check=True, stdout=subprocess.DEVNULL)
    env = {
        "ASPNETCORE_URLS": f"http://127.0.0.1:{GATEWAY}", "ASPNETCORE_ENVIRONMENT": "Production",
        "Database__Dialect": "sqlite", "ConnectionStrings__DefaultConnection": f"Data Source={data}",
        "AiEngine__BaseUrl": f"http://127.0.0.1:{ENGINE}", "AiEngine__ApiKey": ENGINE_KEY, "AiEngine__MaxRetryAttempts": "0",
        "Audit__Path": str(audit_dir / "audit-.log"),
        "Authentication__ApiKeys__0__ClientId": "admin", "Authentication__ApiKeys__0__Key": KEYS["admin"],
        "Authentication__ApiKeys__0__CanViewPii": "true",
        "Authentication__ApiKeys__1__ClientId": "viewer", "Authentication__ApiKeys__1__Key": KEYS["viewer"],
        "Authentication__ApiKeys__2__ClientId": "analyst", "Authentication__ApiKeys__2__Key": KEYS["analyst"],
        "Authentication__ApiKeys__2__AllowedTablesCsv": "guests",
        "RateLimiting__AiPermitLimit": "1000", "Feedback__Path": str(tmp / "feedback.jsonl"), "Library__Path": str(tmp / "library.json"),
    }
    start(["dotnet", str(ROOT / "bin" / "Debug" / "net10.0" / "OpsPilotAI.dll")], env, ROOT, "gateway-files")
    wait_http(f"http://127.0.0.1:{GATEWAY}/healthz", "gateway-files")
    g = f"http://127.0.0.1:{GATEWAY}"

    print("\nbefore any data")
    s, h = call("GET", f"{g}/healthz")
    check("the app is up while it waits for data (degraded or healthy, not down)", s == 200, (s, h))
    s, rep = call("GET", f"{g}/api/setup", "admin")
    tables = next((c for c in rep.get("checks", []) if c["id"] == "tables"), {}) if isinstance(rep, dict) else {}
    check("setup says it takes files", s == 200 and rep.get("acceptsFiles") is True and rep.get("dialect") == "sqlite", (s, rep))
    check("...and that there is no data yet, in terms of files", tables.get("state") == "fail" and "CSV or Excel" in tables.get("fix", "")
          and "TARGET_DB" not in json.dumps(rep), tables)
    check("...without a privilege line for a file", all(c["id"] != "privileges" for c in rep.get("checks", [])), rep)
    s, r = ask("admin", "how many guests")
    check("a question before any upload fails politely", s in (403, 422) and "Traceback" not in json.dumps(r), (s, r))

    if "--empty" in sys.argv:
        serve()
        return 0

    print("\nwho may add data")
    s, r = upload("viewer", "guests.csv", CSV.encode())
    check("a client without operator rights cannot", s == 403, (s, r))
    s, r = upload("analyst", "guests.csv", CSV.encode())
    check("neither can one with a table list", s == 403, (s, r))
    s, r = upload("admin", "guests.exe", b"MZ")
    check("something that is not a CSV or Excel file is refused in words", s == 422 and "csv or .xlsx" in json.dumps(r).lower(), (s, r))
    s, r = upload("admin", "empty.csv", b"")
    check("an empty file is refused", s == 400, (s, r))

    print("\nupload and ask")
    s, r = upload("admin", "guests.csv", CSV.encode())
    check("a CSV becomes a table", s == 200 and r["tables"][0]["name"] == "guests" and r["tables"][0]["rows"] == 5, (s, r))
    check("...with its columns", r["tables"][0]["columns"] == ["id", "name", "email", "country", "nights", "rate", "checkin"], r)
    check("...and the schema is indexed straight away", r.get("indexed") is True, r)
    s, r = upload("admin", "guests.csv", CSV.encode())
    check("the same table again is a conflict, not a silent overwrite", s == 409 and "already exist" in json.dumps(r), (s, r))
    s, r = upload("admin", "guests.csv", CSV.encode(), replace=True)
    check("...until the operator says replace", s == 200, (s, r))
    s, r = upload("admin", "bangla.csv", BANGLA.encode("utf-8"))
    check("Bangla column names are kept", s == 200 and r["tables"][0]["columns"] == ["নাম", "শহর"], (s, r))
    s, rep = call("GET", f"{g}/api/setup", "admin")
    check("setup is ready once there is data", s == 200 and rep["ready"] is True, rep)

    s, r = ask("viewer", "how many guests")
    check("a count works", s == 200 and r["results"][0]["n"] == 5, (s, r))
    s, r = ask("viewer", "average rate")
    check("an average over a REAL column is right (types were inferred)", s == 200 and abs(r["results"][0]["average_rate"] - 115.95) < 0.01, (s, r))
    s, r = ask("viewer", "nights per country")
    check("a group-by works and carries its chart hint", s == 200 and r["rowCount"] == 3 and column(r, "country")[0] == "Spain"
          and r["results"][0]["nights"] == 8 and r.get("presentation") == "comparison", (s, r))
    s, r = ask("viewer", "arrivals by month")
    check("dates are real dates (strftime groups them)", s == 200 and column(r, "month") == ["2025-01", "2025-02", "2025-03"]
          and column(r, "arrivals") == [2, 2, 1], (s, r))
    s, r = ask("viewer", "bangla names")
    check("a question about Bangla columns runs", s == 200 and column(r, "নাম") == ["আনা", "বিজয়"], (s, r))
    s, r = ask("viewer", "misspelt column")
    check("a misspelt column is corrected from SQLite's own message", s == 200 and r["rowCount"] == 3 and column(r, "name")[0] == "Ana", (s, r))

    s, wb = None, tmp / "hotel.xlsx"
    workbook(wb)
    s, r = upload("admin", "hotel.xlsx", wb.read_bytes())
    check("an Excel file becomes one table per sheet (named after the file)", s == 200 and sorted(t["name"] for t in r["tables"]) == ["hotel_rooms", "hotel_stays"], (s, r))
    s, r = ask("viewer", "guest rooms")
    check("...and the sheets join like tables", s == 200 and column(r, "room") == ["Sea view", "Garden", "Sea view"], (s, r))

    print("\npersonal data")
    s, r = ask("viewer", "list guests")
    check("masked for a client without permission", s == 200 and set(column(r, "email")) == {"***"} and column(r, "name")[0] == "Ana", (s, r))
    check("...and reported", "email" in (r.get("maskedColumns") or []), r.get("maskedColumns"))
    s, r = ask("admin", "list guests")
    check("visible for an operator", s == 200 and "ana@example.com" in column(r, "email"), (s, r))
    s, r = ask("viewer", "star guests")
    check("SELECT * is expanded and masked", s == 200 and set(column(r, "email")) == {"***"} and "ana@example.com" not in json.dumps(r), (s, r))
    s, r = ask("viewer", "probe email")
    check("a letter-by-letter probe through COUNT(CASE ...) is masked, not answered", not (s == 200 and r["results"][0].get("n") == 1), (s, r))
    check("...it never reveals how many emails start with 'a'", s != 200 or "n" not in r["results"][0] or r["results"][0]["n"] == "***", r.get("results"))

    print("\nunsafe SQL never runs, and the file never changes")
    digest = lambda: hashlib.sha256(data.read_bytes()).hexdigest()  # noqa: E731
    before = digest()
    for q, why in [("delete everything", "a write"), ("attach", "ATTACH"), ("pragma off", "PRAGMA"), ("second statement", "two statements"),
                   ("read a file", "a file-reading function"), ("load extension", "an extension"),
                   ("table info", "a pragma table"), ("catalog", "the catalog"), ("bookkeeping", "OpsPilot's bookkeeping table"),
                   ("unknown table", "a table that is not there")]:
        s, r = ask("admin", q)
        check(f"refused: {why}", s in (403, 422) and "Traceback" not in json.dumps(r), (s, r))
    check("the data file is byte-for-byte the same afterwards", digest() == before)
    s, r = ask("admin", "how many guests")
    check("...and the data is untouched", s == 200 and r["results"][0]["n"] == 5, (s, r))

    print("\na client's table list holds")
    s, r = ask("analyst", "how many guests")
    check("an allowed table works", s == 200 and r["results"][0]["n"] == 5, (s, r))
    s, r = ask("analyst", "guest rooms")
    check("tables outside the list are refused", s == 422, (s, r))
    s, t = call("GET", f"{g}/schema/tables", "analyst")
    check("the schema listing shows only the allowed table", s == 200 and t == ["guests"], (s, t))
    s, t = call("GET", f"{g}/schema/tables", "admin")
    check("...and an operator sees every table but never the bookkeeping one", s == 200 and t == ["bangla", "guests", "hotel_rooms", "hotel_stays"], (s, t))

    print("\nthe conversation's own notes come back")
    _, first = ask("analyst", "how many guests")
    _, odd = ask("analyst", "something nobody scripted")
    turns = [first.get("turn"), odd.get("turn")]
    check("every answer carries a note, a question back included", [t and t.get("outcome") for t in turns] == ["answered", "asked"], turns)
    s, r = call("POST", f"{g}/api/query", "analyst", {"question": "how many guests", "history": turns})
    check("...and the notes are accepted back as history", s == 200 and r.get("success"), (s, r))

    print("\nsetup speaks about files")
    s, bad = call("POST", f"{g}/api/setup/test-connection", "admin", {"connection": "Host=a;Database=b;Username=u"})
    check("there is no connection to test, and it says why", s == 400 and "data file" in json.dumps(bad), (s, bad))

    print("\naudit trail")
    time.sleep(1)
    entries = []
    for f in glob.glob(str(audit_dir / "audit-*.log")):
        entries += [json.loads(ln) for ln in Path(f).read_text(encoding="utf-8").splitlines() if ln.strip()]
    raw = json.dumps(entries)
    check("questions are audited with the tables the parser found", any(e.get("Tables") == ["guests"] for e in entries), [e.get("Tables") for e in entries][:5])
    check("blocked attempts are audited", any(e.get("Outcome") in ("blocked", "failed") for e in entries), entries[:2])
    check("result data is never logged", "ana@example.com" not in raw and "আনা" not in raw, "")
    logs = "".join((Path(tempfile.gettempdir()) / f"e2e-{n}.log").read_text(encoding="utf-8", errors="ignore") for n in ("engine-files", "gateway-files"))
    check("uploaded file contents never reach the service logs", not any(v in logs for v in ("bo@example.com", "cy@example.com", "আনা", "ঢাকা")), "")

    serve()
    shutil.rmtree(tmp, ignore_errors=True)
    print(f"\n{base.passed} passed, {len(base.failures)} failed")
    for f in base.failures:
        print("  -", f)
    return 1 if base.failures else 0


if __name__ == "__main__":
    code = 1
    try:
        code = main()
    finally:
        for p in reversed(base.procs):
            if sys.platform == "win32":
                subprocess.run(["taskkill", "/T", "/F", "/PID", str(p.pid)], capture_output=True)
            else:
                p.terminate()
        for p in base.procs:
            try:
                p.wait(timeout=10)
            except subprocess.TimeoutExpired:
                p.kill()
    sys.exit(code)
