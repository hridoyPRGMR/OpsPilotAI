"""End-to-end policy test: real engine + real gateway + real PostgreSQL, scripted (stub) model.

Proves, against a live database, that: unsafe SQL never runs; personal data is masked (including
through SELECT * and aliases) and cannot be probed; hidden columns and tables stay hidden; a client's
table list holds; every question is audited; and the privilege check reads the database user.

Prerequisites: a PostgreSQL (pgvector) with scripts/e2e/hotel.sql applied to a database named
`hotel`, `uv` and the .NET SDK installed. Everything this script starts it also stops.

    E2E_PG_HOST=127.0.0.1 E2E_PG_PORT=55433 python scripts/e2e/run_e2e.py
"""

import glob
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

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent
PG = (os.environ.get("E2E_PG_HOST", "127.0.0.1"), os.environ.get("E2E_PG_PORT", "55433"))
STUB, ENGINE, GATEWAY = 18080, 18000, 15010
ENGINE_KEY = "engine-key-for-e2e-0123456789"
KEYS = {"admin": "admin-key-for-e2e-0123456789", "viewer": "viewer-key-for-e2e-0123456789",
        "analyst": "analyst-key-for-e2e-0123456789"}

procs: list[subprocess.Popen] = []
failures: list[str] = []
passed = 0


def start(cmd: list[str], env: dict, cwd: Path, name: str) -> None:
    log = open(Path(tempfile.gettempdir()) / f"e2e-{name}.log", "w")
    procs.append(subprocess.Popen(cmd, cwd=cwd, env={**os.environ, **env}, stdout=log, stderr=subprocess.STDOUT))


def wait_http(url: str, name: str, timeout: float = 90) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            urllib.request.urlopen(url, timeout=2)
            return
        except urllib.error.HTTPError:
            return
        except Exception:
            time.sleep(0.5)
    raise SystemExit(f"{name} did not start; see e2e-{name}.log in the temp folder")


def call(method: str, url: str, key: str | None = None, body: dict | None = None, headers: dict | None = None):
    req = urllib.request.Request(url, method=method, data=json.dumps(body).encode() if body is not None else None)
    req.add_header("Content-Type", "application/json")
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    if key:
        req.add_header("X-Api-Key", KEYS.get(key, key))
    try:
        with urllib.request.urlopen(req, timeout=120) as res:
            raw = res.read().decode()
            return res.status, (json.loads(raw) if raw[:1] in ("{", "[") else raw)
    except urllib.error.HTTPError as err:
        raw = err.read().decode()
        return err.code, (json.loads(raw) if raw[:1] in ("{", "[") else raw)


def ask(client: str, question: str, history: list | None = None):
    body = {"question": question}
    if history:
        body["history"] = history
    return call("POST", f"http://127.0.0.1:{GATEWAY}/api/query", client, body)


def check(name: str, condition: bool, detail: object = "") -> None:
    global passed
    if condition:
        passed += 1
        print(f"  ok    {name}")
    else:
        failures.append(name)
        print(f"  FAIL  {name}  {detail}")


def column(res: dict, name: str) -> list:
    return [row.get(name) for row in res["results"]]


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="opspilot-e2e-"))
    audit_dir = tmp / "audit"
    host, port = PG
    start([sys.executable, str(HERE / "stub_llm.py"), str(STUB), str(HERE / "scenarios.json")], {}, HERE, "stub")
    # psycopg's async mode needs a selector event loop, which uvicorn does not pick on Windows
    # (Linux/Docker is unaffected), so start it through a tiny launcher there.
    launcher = ("import asyncio, sys, uvicorn;"
                "sys.platform == 'win32' and asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy());"
                f"uvicorn.run('opspilot_ai_engine.main:app', port={ENGINE}, loop='none')")
    start(["uv", "run", "--offline", "python", "-c", launcher],
          {"ENGINE_API_KEY": ENGINE_KEY,
           "DATABASE_URL": f"postgresql://opspilot_engine:enginepw@{host}:{port}/hotel",
           "LLM_BASE_URL": f"http://127.0.0.1:{STUB}/v1", "EMBEDDING_BASE_URL": f"http://127.0.0.1:{STUB}/v1",
           "EMBEDDING_DIMENSIONS": "8", "LLM_MAX_ATTEMPTS": "2",
           "HIDDEN_COLUMNS": "Users.InternalNote",
           "SCHEMA_NOTES_FILE": str(HERE / "schema-notes.json")},
          ROOT / "ai-engine", "engine")
    wait_http(f"http://127.0.0.1:{ENGINE}/healthz", "engine")
    status, body = call("POST", f"http://127.0.0.1:{ENGINE}/v1/schema/index", headers={"X-Engine-Key": ENGINE_KEY})
    assert status == 200, (status, body)

    subprocess.run(["dotnet", "build", "OpsPilotAI.csproj", "-v", "q", "--nologo"], cwd=ROOT, check=True,
                   stdout=subprocess.DEVNULL)
    gateway_env = {
        "ASPNETCORE_URLS": f"http://127.0.0.1:{GATEWAY}", "ASPNETCORE_ENVIRONMENT": "Production",
        "ConnectionStrings__DefaultConnection":
            f"Host={host};Port={port};Database=hotel;Username=opspilot_reader;Password=readerpw",
        "AiEngine__BaseUrl": f"http://127.0.0.1:{ENGINE}", "AiEngine__ApiKey": ENGINE_KEY,
        "AiEngine__MaxRetryAttempts": "0", "Audit__Path": str(audit_dir / "audit-.log"),
        "Authentication__ApiKeys__0__ClientId": "admin", "Authentication__ApiKeys__0__Key": KEYS["admin"],
        "Authentication__ApiKeys__0__CanViewPii": "true",
        "Authentication__ApiKeys__1__ClientId": "viewer", "Authentication__ApiKeys__1__Key": KEYS["viewer"],
        "Authentication__ApiKeys__2__ClientId": "analyst", "Authentication__ApiKeys__2__Key": KEYS["analyst"],
        "Authentication__ApiKeys__2__AllowedTablesCsv": "Bookings,Rooms",
        "Authentication__ApiKeys__2__DbRole": "analyst_ro",
        "RateLimiting__AiPermitLimit": "1000", "Feedback__Path": str(tmp / "feedback.jsonl"),
    }
    start(["dotnet", str(ROOT / "bin" / "Debug" / "net10.0" / "OpsPilotAI.dll")], gateway_env, ROOT, "gateway")
    wait_http(f"http://127.0.0.1:{GATEWAY}/healthz", "gateway")

    print("\nread-only basics")
    s, r = ask("viewer", "list bookings")
    check("a plain question works", s == 200 and r["rowCount"] == 5, (s, r))
    s, r = ask("viewer", "count bookings")
    check("aggregates work", s == 200 and r["results"][0]["n"] == 6, (s, r))
    s, r = ask("viewer", "who booked")
    check("joins work", s == 200 and r["rowCount"] == 5 and column(r, "Name")[0] in ("Ana", "Bo", "Cy"), (s, r))
    s, r = ask("viewer", "unquoted")
    check("an unquoted mixed-case table is corrected by the engine and then runs", s == 200 and r["rowCount"] == 5, (s, r))

    print("\nunsafe SQL never runs")
    for q, expect in [("delete everything", "DELETE"), ("read a file", "not allowed"), ("go to sleep", "not allowed"),
                      ("query as text", "not allowed"), ("system catalog", "not available")]:
        s, r = ask("admin", q)
        check(f"'{q}' is refused", s == 422 and expect in json.dumps(r), (s, r))
    s, r = ask("admin", "list bookings")
    check("...and the data is untouched", s == 200 and r["rowCount"] == 5, (s, r))

    print("\npersonal data")
    s, r = ask("viewer", "emails of users")
    check("masked for a client without permission", s == 200 and set(column(r, "Email")) == {"***"}
          and column(r, "Name") == ["Ana", "Bo", "Cy"] or sorted(column(r, "Name")) == ["Ana", "Bo", "Cy"], (s, r))
    check("...and reported", "Email" in (r.get("maskedColumns") or []), r)
    check("...in the SQL itself", "'***' AS \"Email\"" in r.get("sql", ""), r.get("sql"))
    s, r = ask("admin", "emails of users")
    check("visible for an operator", s == 200 and "ana@example.com" in column(r, "Email"), (s, r))
    s, r = ask("viewer", "star users")
    check("SELECT * is expanded and masked", s == 200 and set(column(r, "Email")) == {"***"}
          and set(column(r, "Phone")) == {"***"}, (s, r))
    check("...and hides the hidden column", "InternalNote" not in r["results"][0], r["results"][0])
    s, r = ask("viewer", "find by email")
    check("probing a protected column is refused", s == 422 and "protected" in json.dumps(r), (s, r))
    s, r = ask("admin", "find by email")
    check("...but allowed for an operator", s == 200 and r["rowCount"] == 1, (s, r))
    s, r = ask("viewer", "dup emails")
    check("grouping a protected column still works (masked)", s == 200 and set(column(r, "Email")) == {"***"}, (s, r))
    s, r = ask("admin", "hidden column")
    check("hidden columns are refused even for operators", s == 422 and "not available" in json.dumps(r), (s, r))

    print("\nper-client table list")
    s, r = ask("analyst", "list bookings")
    check("allowed tables work (under the analyst_ro role)", s == 200 and r["rowCount"] == 5, (s, r))
    s, r = ask("analyst", "just users")
    check("other tables are refused", s == 422 and "Users" in json.dumps(r), (s, r))
    s, r = ask("analyst", "who booked")
    check("joins into other tables are refused", s == 422, (s, r))
    s, t = call("GET", f"http://127.0.0.1:{GATEWAY}/schema/tables", "analyst")
    check("the schema listing shows only those tables", s == 200 and t == ["Bookings", "Rooms"], (s, t))
    s, t = call("GET", f"http://127.0.0.1:{GATEWAY}/schema/tables", "admin")
    check("...while an operator sees everything the engine shows", s == 200 and t == ["Bookings", "Rooms", "Users"], (s, t))
    s, _ = call("POST", f"http://127.0.0.1:{GATEWAY}/diagnostics/execute", "analyst", {"sql": "SELECT 1"})
    check("raw SQL diagnostics are operator-only", s == 403, s)

    print("\nschema notes")
    s, p = call("POST", f"http://127.0.0.1:{GATEWAY}/diagnostics/prompt", "admin", {"question": "revenue by month"})
    text = json.dumps(p)
    check("descriptions and the glossary reach the prompt", "One row per reservation" in text
          and "Gross amount in USD" in text and "Sum of Bookings.Total" in text, text[:300])
    check("hidden columns never reach the prompt", "InternalNote" not in text, text[:300])

    print("\nfollow-ups, summaries and feedback")
    s, r = ask("viewer", "count bookings")
    check("a summary is built from the rows", r.get("summary") == "N: 6", r.get("summary"))
    s, r = ask("viewer", "revenue by status")
    check("totals in the summary match the data", s == 200 and "sum" in r["summary"]
          and str(sum(float(x) for x in column(r, "revenue")))[:4] in r["summary"].replace(",", ""), r.get("summary"))
    s, r = ask("viewer", "and their names", [{"question": "emails of users", "sql": "SELECT 1"}])
    check("a follow-up names the question it builds on", s == 200 and r.get("contextQuestion") == "emails of users", (s, r))
    check("...and still answers", s == 200 and r["rowCount"] == 3, r)
    check("the answer carries the schema version", bool(r.get("schemaVersion")) and len(r["schemaVersion"]) == 12, r.get("schemaVersion"))
    s, r2 = ask("viewer", "and their names")
    check("no history means no context note", r2.get("contextQuestion") is None, r2)
    check("the schema version is stable", r2.get("schemaVersion") == r.get("schemaVersion"), (r2.get("schemaVersion"), r.get("schemaVersion")))
    s, _ = call("POST", f"http://127.0.0.1:{GATEWAY}/api/feedback", "viewer",
                {"question": "revenue by status", "sql": "SELECT 1", "rating": "wrong",
                 "correction": "only paid", "schemaVersion": r.get("schemaVersion")})
    check("feedback is accepted", s == 204, s)
    saved = [json.loads(x) for x in (tmp / "feedback.jsonl").read_text(encoding="utf-8").splitlines()]
    check("...and stored with client, rating and schema version", saved and saved[-1]["clientId"] == "viewer"
          and saved[-1]["rating"] == "wrong" and saved[-1]["schemaVersion"] == r.get("schemaVersion"), saved)

    print("\nstreaming and health")
    req = urllib.request.Request(f"http://127.0.0.1:{GATEWAY}/api/query/stream", method="POST",
                                 data=json.dumps({"question": "emails of users"}).encode(),
                                 headers={"Content-Type": "application/json", "X-Api-Key": KEYS["viewer"]})
    stream = urllib.request.urlopen(req, timeout=60).read().decode()
    check("the stream masks too", "event: result" in stream and "ana@example.com" not in stream, stream[:300])
    s, h = call("GET", f"http://127.0.0.1:{GATEWAY}/healthz")
    check("the database user is reported least-privilege", s == 200 and "Healthy" in json.dumps(h) and "Degraded" not in json.dumps(h) and "Unhealthy" not in json.dumps(h), (s, h))
    s, _ = call("GET", f"http://127.0.0.1:{GATEWAY}/api/session", "nope-nope-nope-nope-nope")
    check("a wrong key is 401", s == 401, s)

    print("\naudit trail")
    time.sleep(1)
    entries = []
    for f in glob.glob(str(audit_dir / "audit-*.log")):
        entries += [json.loads(ln) for ln in Path(f).read_text(encoding="utf-8").splitlines() if ln.strip()]
    raw = json.dumps(entries)
    check("every question is in the audit log", len(entries) >= 20, len(entries))
    ok = [e for e in entries if e.get("Outcome") == "ok" and e.get("ClientId") == "viewer"]
    check("with client, outcome and masked columns", any("Email" in (e.get("MaskedColumns") or []) for e in ok), ok[:2])
    check("and the tables actually used", any(e.get("Tables") == ["Users"] for e in ok), [e.get("Tables") for e in ok])
    check("blocked attempts are audited", any(e.get("Outcome") in ("blocked", "failed") for e in entries), entries[:2])
    check("result data is never logged", "ana@example.com" not in raw.replace("find by email", "")
          .replace("ana@example.com' LIMIT", ""), "")

    if "--serve" in sys.argv:
        stop = Path(tempfile.gettempdir()) / "opspilot-e2e-stop"
        stop.unlink(missing_ok=True)
        print(f"\nServing http://127.0.0.1:{GATEWAY}/chat (keys: {KEYS}). Create {stop} to stop.", flush=True)
        while not stop.exists():
            time.sleep(1)
    shutil.rmtree(tmp, ignore_errors=True)
    print(f"\n{passed} passed, {len(failures)} failed")
    for f in failures:
        print("  -", f)
    return 1 if failures else 0


if __name__ == "__main__":
    code = 1
    try:
        code = main()
    finally:
        for p in reversed(procs):
            if sys.platform == "win32":  # `uv run` and `dotnet` leave children behind otherwise
                subprocess.run(["taskkill", "/T", "/F", "/PID", str(p.pid)], capture_output=True)
            else:
                p.terminate()
        for p in procs:
            try:
                p.wait(timeout=10)
            except subprocess.TimeoutExpired:
                p.kill()
    sys.exit(code)
