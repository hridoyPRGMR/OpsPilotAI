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
           "DATABASE_URL": f"postgresql://opspilot_engine:enginepw@{host}:{port}/hotel",   # read-only: it creates nothing
           "STATE_PATH": str(tmp / "engine-state.sqlite"),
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
        "RateLimiting__AiPermitLimit": "1000", "Feedback__Path": str(tmp / "feedback.jsonl"), "Library__Path": str(tmp / "library.json"),
        "Authentication__ApiKeys__0__CanCurate": "true",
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
    # The conversation that went wrong in real use: an unrelated earlier question must not leak into a standalone one,
    # and a report "by year" comes back with the model's presentation hint, ready to be drawn as a chart.
    s, r3 = ask("viewer", "show me the booking report by year",
                [{"question": "like an user searching for hotels for booking", "sql": "SELECT 1"}])
    check("a standalone question ignores unrelated history", s == 200 and r3.get("contextQuestion") is None, r3.get("contextQuestion"))
    check("a report carries the model's presentation hint", r3.get("presentation") == "comparison", r3.get("presentation"))
    check("...and the year is data, ready to chart", [list(x)[0] for x in r3["results"][:1]] == ["BookingYear"], r3["results"][:1])
    # "analyze the database" is not a data question: it runs the engine's own health analysis, no SQL and no model output
    s, h1 = ask("admin", "please analyze the database")
    names = [t["table"] for t in h1.get("results", [])]
    check("a database question runs the health analysis", s == 200 and h1.get("success") and h1.get("summary", "").startswith("Checked"), (s, h1.get("summary")))
    check("...with findings and the tables it looked at", isinstance(h1.get("findings", []), list) and "Bookings" in names, names)
    check("...without writing any SQL", not h1.get("sql"), h1.get("sql"))
    check("...and the engine's own tables stay out of it", not any(n in ("schema_embeddings", "verified_examples", "learned_glossary") for n in names), names)
    # "is this search optimized?" reads the plan of the latest query in the conversation (planned, never executed)
    last = [{"question": "who booked", "sql": 'SELECT b."Id", u."Name" FROM "Bookings" b JOIN "Users" u ON u."Id" = b."UserId" LIMIT 10'}]
    s, pl = ask("admin", "is this search optimized", last)
    check("a performance question reads the query plan", s == 200 and pl.get("success") and pl.get("summary", "").startswith("This query"), (s, pl.get("summary")))
    check("...listing the steps of the plan", any("Scan on" in str(r.get("step")) for r in pl.get("results", [])), pl.get("results"))
    s, pn = ask("admin", "is this search optimized")
    check("without an earlier query it asks you to run one first", s == 200 and pn.get("clarificationNeeded"), pn)
    # A search that was only described (nothing run yet) is planned from the SQL the model drafted for it.
    s, dp = ask("admin", "if i search bookings by room is it optimized")
    check("a described search is planned without being run first", s == 200 and dp.get("success") and "Bookings" in str(dp.get("sql")) and dp.get("summary", "").startswith("This query"), (s, dp.get("summary"), dp.get("sql")))
    # A search the user describes is checked as described, even when earlier queries exist; only a bare reference uses the latest.
    s, dh = ask("admin", "if i search bookings by room is it optimized", last)
    check("a described search wins over the latest query of the conversation", s == 200 and dh.get("success") and "Paid" in str(dh.get("sql")) and "Users" not in str(dh.get("sql")), (s, dh.get("sql")))
    # A result cut by the row cap says so, counts what really exists and states no sum of the part.
    s, cut = ask("admin", "every booking line")
    check("a capped result is flagged, with the true total", s == 200 and cut.get("truncated") is True and cut.get("rowCount") == 100 and cut.get("totalRows") == 300, (s, cut.get("truncated"), cut.get("rowCount"), cut.get("totalRows")))
    check("...and its summary states no figure about the part", cut.get("summary") == "Showing the first 100 of 300 rows.", cut.get("summary"))
    s, rf = ask("admin", "remove all bookings")
    check("a refusal is its own outcome, not a clarification", s == 200 and rf.get("refusal") == "I can only read data, not delete it." and not rf.get("clarificationNeeded") and not rf.get("sql"), rf)
    s, asm = ask("admin", "cancelled bookings count")
    check("what the model had to assume is shown with the answer", s == 200 and asm.get("success") and asm.get("assumptions") == ["\"cancelled\" taken as Status = 'Cancelled'"], (s, asm.get("assumptions")))
    # The database rejects a misspelt column: the model is shown its SQL and the message once and corrects it.
    s, fx = ask("admin", "bookings with a misspelt column")
    check("a query the database rejects is corrected once", s == 200 and fx.get("success") and "CheckIn" in str(fx.get("sql")), (s, fx.get("error"), fx.get("sql")))
    s, gr = ask("admin", "ready for ten times more bookings")
    check("a growth question projects the sizes", s == 200 and gr.get("success") and gr.get("summary", "").startswith("At 10x the data") and any("rows_at_10x" in r for r in gr.get("results", [])), (s, gr.get("summary")))
    # The model declares what each column means: that, not the column's name, decides what the summary may add up.
    s, tot = ask("admin", "points earned per tier")
    check("a column the model calls a total is summed even though its name sounds like a rating", s == 200 and tot.get("success") and "sum 40" in str(tot.get("summary")), (s, tot.get("summary")))
    check("the declared column meanings reach the UI", [c["role"] for c in tot.get("columns", [])] == ["label", "total"], tot.get("columns"))
    s, avg = ask("admin", "points average per tier")
    check("a column the model calls a rate is never summed, and an invented column name is dropped", s == 200 and avg.get("success") and "average 20" in str(avg.get("summary")) and "sum" not in str(avg.get("summary")) and [c["name"] for c in avg.get("columns", [])] == ["Tier", "Points"], (s, avg.get("summary"), avg.get("columns")))
    s, iv = ask("admin", "length of stay per status")
    check("an interval comes back as a number of days, not 00:00:00 text", s == 200 and iv.get("success") and all(isinstance(r.get("Stay"), (int, float)) for r in iv.get("results", [])) and iv.get("results"), (s, iv.get("results")))
    s, hv = ask("viewer", "please analyze the database")
    s2, vis = call("GET", f"http://127.0.0.1:{GATEWAY}/schema/tables", "viewer")
    check("a restricted client only sees its own tables in it", s == 200 and set(t["table"] for t in hv.get("results", [])) <= set(vis), (hv.get("results"), vis))
    s, _ = call("POST", f"http://127.0.0.1:{GATEWAY}/api/feedback", "viewer",
                {"question": "revenue by status", "sql": "SELECT 1", "rating": "wrong",
                 "correction": "only paid", "schemaVersion": r.get("schemaVersion")})
    check("feedback is accepted", s == 204, s)
    saved = [json.loads(x) for x in (tmp / "feedback.jsonl").read_text(encoding="utf-8").splitlines()]
    check("...and stored with client, rating and schema version", saved and saved[-1]["clientId"] == "viewer"
          and saved[-1]["rating"] == "wrong" and saved[-1]["schemaVersion"] == r.get("schemaVersion"), saved)

    print("\nsaved questions, boards and learning")
    base = f"http://127.0.0.1:{GATEWAY}"
    sql = 'SELECT "Id", "Total" FROM "Bookings" WHERE "Total" > 100 ORDER BY "Total" LIMIT 50'
    s, lits = call("POST", f"{base}/api/saved/literals", "admin", {"sql": sql})
    check("constants are offered as parameters", s == 200 and [x["value"] for x in lits] == ["100"], (s, lits))
    s, saved = call("POST", f"{base}/api/saved", "admin", {"title": "Big bookings", "question": "bookings over 100", "sql": sql,
                    "parameters": [{"name": "min_total", "literalIndex": 0, "type": "number"}]})
    check("a question can be saved", s == 201 and saved["parameters"][0]["default"] == "100", (s, saved))
    sid = saved["id"]
    s, r = call("POST", f"{base}/api/saved/{sid}/run", "admin", {})
    check("it re-runs with its defaults, without a model", s == 200 and r["rowCount"] == 6 and r["model"] == "saved", (s, r))
    s, r = call("POST", f"{base}/api/saved/{sid}/run", "admin", {"values": {"min_total": "200"}})
    check("a parameter changes the result", s == 200 and sorted(column(r, "Total")) == [225, 250], (s, r))
    s, r = call("POST", f"{base}/api/saved/{sid}/run", "admin", {"values": {"min_total": "1; DROP TABLE \"Bookings\""}})
    check("a hostile value is rejected", s == 400, (s, r))
    s, r = ask("admin", "list bookings")
    check("...and the data is untouched", s == 200 and r["rowCount"] == 5, (s, r))
    s, r = call("POST", f"{base}/api/saved/{sid}/run", "viewer", {})
    check("another client cannot run it", s == 404, s)

    s, pii = call("POST", f"{base}/api/saved", "viewer", {"title": "Emails", "question": "emails", "sql": 'SELECT "Name", "Email" FROM "Users" LIMIT 10'})
    check("a client saves SQL it may run", s == 201, (s, pii))
    s, r = call("POST", f"{base}/api/saved/{pii['id']}/run", "viewer", {})
    check("saved SQL is re-guarded: personal data stays masked", s == 200 and set(column(r, "Email")) == {"***"}, (s, r))
    s, r = call("POST", f"{base}/api/saved", "analyst", {"title": "Users", "question": "users", "sql": 'SELECT "Name" FROM "Users" LIMIT 5'})
    check("a client cannot save SQL outside its tables", s == 422, (s, r))
    s, r = call("POST", f"{base}/api/saved", "admin", {"title": "Bad", "question": "bad", "sql": 'SELECT pg_read_file(\'/etc/passwd\')'})
    check("dangerous SQL cannot be saved", s == 422, (s, r))

    s, other = call("POST", f"{base}/api/saved", "admin", {"title": "Count", "question": "how many", "sql": 'SELECT count(*) AS n FROM "Bookings"'})
    s, board = call("POST", f"{base}/api/boards", "admin", {"title": "Weekly", "items": [{"savedId": sid}, {"savedId": other["id"]}]})
    check("a board can be created", s == 201, (s, board))
    s, run = call("GET", f"{base}/api/boards/{board['id']}/run", "admin")
    check("it runs every item", s == 200 and [i["ok"] for i in run["items"]] == [True, True]
          and run["items"][1]["result"]["results"][0]["n"] == 6, (s, run))
    call("DELETE", f"{base}/api/saved/{other['id']}", "admin")
    s, run = call("GET", f"{base}/api/boards/{board['id']}/run", "admin")
    check("a missing item shows an error and the rest still works", run["items"][0]["ok"] and not run["items"][1]["ok"], run)

    eng = f"http://127.0.0.1:{ENGINE}/v1"
    eh = {"X-Engine-Key": ENGINE_KEY}
    for ex in call("GET", f"{eng}/examples", headers=eh)[1]:
        call("DELETE", f"{eng}/examples/{ex['id']}", headers=eh)
    call("DELETE", f"{eng}/glossary/revenue", headers=eh)
    rate = {"question": "revenue by status", "rating": "correct", "schemaVersion": "e2e",
            "sql": 'SELECT "Status", sum("Total") AS revenue FROM "Bookings" GROUP BY "Status" LIMIT 10'}
    call("POST", f"{base}/api/feedback", "viewer", rate)
    check("a thumbs-up from a normal client teaches nothing", call("GET", f"{eng}/examples", headers=eh)[1] == [], "")
    call("POST", f"{base}/api/feedback", "admin", rate)
    examples = call("GET", f"{eng}/examples", headers=eh)[1]
    check("a thumbs-up from a curator becomes a verified example", len(examples) == 1 and examples[0]["question"] == "revenue by status", examples)
    s, p = call("POST", f"{base}/diagnostics/prompt", "admin", {"question": "revenue by status"})
    check("it is shown to the model for the same question", "VERIFIED EXAMPLES" in json.dumps(p) and "sum(" in json.dumps(p), json.dumps(p)[:200])
    s, p = call("POST", f"{base}/diagnostics/prompt", "admin", {"question": "how many rooms are there"})
    check("...but not for an unrelated one", "VERIFIED EXAMPLES" not in json.dumps(p), json.dumps(p)[:200])
    s, _ = call("POST", f"{base}/api/feedback", "admin", {"question": "wipe it", "rating": "wrong", "sql": "SELECT 1", "correction": 'DELETE FROM "Bookings"'})
    check("a correction that is not a safe SELECT is not learned", s == 204 and len(call("GET", f"{eng}/examples", headers=eh)[1]) == 1, s)
    s, g = call("POST", f"{base}/api/glossary", "viewer", {"term": "revenue", "definition": "Paid bookings only"})
    check("a normal client cannot change definitions", s == 403, (s, g))
    s, g = call("POST", f"{base}/api/glossary", "admin", {"term": "revenue", "definition": "Paid bookings only, refunds excluded"})
    check("a curator can", s == 204, (s, g))
    s, p = call("POST", f"{base}/diagnostics/prompt", "admin", {"question": "revenue by status"})
    check("the definition reaches the prompt when the term is used", "refunds excluded" in json.dumps(p), json.dumps(p)[:200])
    s, p = call("POST", f"{base}/diagnostics/prompt", "admin", {"question": "list bookings"})
    check("...and only then", "refunds excluded" not in json.dumps(p), "")
    call("DELETE", f"{eng}/glossary/revenue", headers=eh)
    for ex in call("GET", f"{eng}/examples", headers=eh)[1]:
        call("DELETE", f"{eng}/examples/{ex['id']}", headers=eh)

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

    s, sug = call("GET", f"http://127.0.0.1:{GATEWAY}/api/suggestions", KEYS["viewer"])
    check("starter questions come from the model, not a template", s == 200 and "Which hotels earn the most?" in json.dumps(sug), (s, sug))

    # The engine keeps its own memory in a local file: your database is only read, nothing is created in it.
    probe = subprocess.run(
        ["uv", "run", "--offline", "python", "-c",
         "import json,sys,psycopg;"
         "c=psycopg.connect(sys.argv[1]);"
         "t=[r[0] for r in c.execute(\"select tablename from pg_tables where schemaname='public' order by 1\")];"
         "e=[r[0] for r in c.execute('select extname from pg_extension order by 1')];"
         "print(json.dumps({'tables':t,'extensions':e}))",
         f"postgresql://opspilot_reader:readerpw@{host}:{port}/hotel"],
        cwd=ROOT / "ai-engine", capture_output=True, text=True)
    objects = json.loads(probe.stdout.strip().splitlines()[-1]) if probe.returncode == 0 else {}
    check("the engine created no table in your database", objects.get("tables") == ["Bookings", "Rooms", "Users"], objects or probe.stderr[-300:])
    check("and needed no extension (no pgvector)", objects.get("extensions") == ["plpgsql"], objects)
    check("its own memory is a local file", (tmp / "engine-state.sqlite").stat().st_size > 0 if (tmp / "engine-state.sqlite").exists() else False)

    print("\nsetup assistant")
    s, rep = call("GET", f"http://127.0.0.1:{GATEWAY}/api/setup", "admin")
    states = {c["id"]: c["state"] for c in rep.get("checks", [])} if s == 200 else {}
    check("an operator gets the checklist and it is ready", s == 200 and rep.get("ready") is True, (s, rep))
    check("the database, the engine and the tables all check out", all(states.get(k) == "ok" for k in ("database", "privileges", "engine", "engine-database", "tables")), states)
    check("the schema index is built", states.get("index") == "ok", states)
    s, _ = call("GET", f"http://127.0.0.1:{GATEWAY}/api/setup", "analyst")
    check("a restricted client cannot open setup", s == 403, s)
    pg = f"postgresql://postgres:testpw@{host}:{port}/hotel"
    s, t = call("POST", f"http://127.0.0.1:{GATEWAY}/api/setup/test-connection", "admin", {"connection": pg})
    check("a pasted connection is tested for real", s == 200 and t.get("reachable") is True and t.get("tables") == 3 and t.get("user") == "postgres", (s, t))
    check("a superuser is told to use a read-only login, with ready-made SQL", any("SUPERUSER" in f for f in t.get("privilegeFindings", [])) and "CREATE ROLE opspilot_reader" in str(t.get("roleSql")) and "TARGET_DB_USER=opspilot_reader" in str(t.get("envBlock")), t)
    check("the password is never echoed back", "testpw" not in json.dumps(t), "")
    s, bad = call("POST", f"http://127.0.0.1:{GATEWAY}/api/setup/test-connection", "admin", {"connection": f"Host={host};Port={port};Database=hotel;Username=postgres;Password=wrong-password"})
    check("a wrong password is explained in words", s == 200 and bad.get("reachable") is False and "user name or password" in str(bad.get("error")) and "wrong-password" not in json.dumps(bad), (s, bad))
    s, bad = call("POST", f"http://127.0.0.1:{GATEWAY}/api/setup/test-connection", "admin", {"connection": f"Host={host};Port=1;Database=hotel;Username=u;Password=p"})
    check("a closed port is explained in words", s == 200 and bad.get("reachable") is False and "Nothing is listening" in str(bad.get("error")), (s, bad))
    s, bad = call("POST", f"http://127.0.0.1:{GATEWAY}/api/setup/test-connection", "admin", {"connection": "not a connection"})
    check("something that is not a connection string is refused", s == 400, (s, bad))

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
