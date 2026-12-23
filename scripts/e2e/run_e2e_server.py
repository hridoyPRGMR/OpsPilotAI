"""End-to-end policy test for the server databases that are not PostgreSQL: real engine + real gateway + a real MySQL or
SQL Server, scripted (stub) model. The same promises as run_e2e.py, in each database's own SQL:

 * unsafe SQL never runs (writes, file and data-source functions, sleeping, the system catalog, statement stacking, and the
   text each database reads differently from a parser), and the data is untouched afterwards;
 * personal data is masked, including through SELECT * and a character-by-character probe through COUNT;
 * hidden columns and tables stay hidden, and a client's table list holds;
 * a query the database rejects is corrected once; health and plan questions are answered from the database's own facts;
 * every question is audited with the tables the parser found, and no row data reaches a log.

Prerequisites: a throwaway server made from the matching script (see its header), `uv` and the .NET SDK.

    E2E_MYSQL_PORT=53306 python scripts/e2e/run_e2e_server.py --dialect mysql
    E2E_MSSQL_PORT=51433 python scripts/e2e/run_e2e_server.py --dialect sqlserver
"""

import glob
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

import run_e2e as base
from run_e2e import ENGINE, ENGINE_KEY, GATEWAY, HERE, KEYS, ROOT, STUB, ask, call, check, column, start, wait_http

DIALECT = sys.argv[sys.argv.index("--dialect") + 1] if "--dialect" in sys.argv else "mysql"
HOST = os.environ.get("E2E_DB_HOST", "127.0.0.1")

if DIALECT == "mysql":
    PORT = os.environ.get("E2E_MYSQL_PORT", "53306")
    ENGINE_URL = f"mysql://opspilot_engine:enginepw@{HOST}:{PORT}/hotel"
    GATEWAY_CONNECTION = (f"Server={HOST};Port={PORT};Database=hotel;User ID=opspilot_reader;Password=readerpw;"
                          "SslMode=None;AllowPublicKeyRetrieval=true")
    BAD_LOGIN = f"Server={HOST};Port={PORT};Database=hotel;User ID=opspilot_reader;Password=wrong-password;SslMode=None"
    NAME = "MySQL"

    def q(name: str) -> str:
        return "`" + name + "`"

    def top(n: int) -> tuple[str, str]:
        return "", f" LIMIT {n}"

    FILE_PROBE = "SELECT LOAD_FILE('/etc/passwd') AS f"
    SLEEP = "SELECT SLEEP(30)"
    CATALOG = "SELECT * FROM mysql.user"
    TRICK = "SELECT `Name` FROM `Users` /*!50000 UNION SELECT `Total` FROM `Bookings` */"
    STACKED = "SELECT 1; DROP TABLE `Bookings`"
    GROUP_MONTH = "SELECT DATE_FORMAT(`CheckIn`, '%Y-%m') AS month, COUNT(*) AS n FROM `Bookings` GROUP BY month ORDER BY month"
else:
    PORT = os.environ.get("E2E_MSSQL_PORT", "51433")
    ENGINE_URL = f"mssql://opspilot_engine:Engine-pw-0123@{HOST}:{PORT}/hotel"
    GATEWAY_CONNECTION = (f"Server={HOST},{PORT};Database=hotel;User Id=opspilot_reader;Password=Reader-pw-0123;"
                          "Encrypt=False;TrustServerCertificate=True")
    BAD_LOGIN = (f"Server={HOST},{PORT};Database=hotel;User Id=opspilot_reader;Password=wrong-password;"
                 "Encrypt=False;TrustServerCertificate=True")
    NAME = "SQL Server"

    def q(name: str) -> str:
        return "[" + name + "]"

    def top(n: int) -> tuple[str, str]:
        return f"TOP ({n}) ", ""

    FILE_PROBE = "SELECT * FROM OPENROWSET(BULK 'C:\\Windows\\win.ini', SINGLE_CLOB) AS f"
    SLEEP = "WAITFOR DELAY '00:00:30'"
    CATALOG = "SELECT * FROM sys.sql_logins"
    TRICK = "SELECT [Name] FROM [Users] DELETE FROM [Bookings]"  # T-SQL needs no separator between statements
    STACKED = "SELECT 1; DROP TABLE [Bookings]"
    GROUP_MONTH = ("SELECT FORMAT([CheckIn], 'yyyy-MM') AS month, COUNT(*) AS n FROM [Bookings] "
                   "GROUP BY FORMAT([CheckIn], 'yyyy-MM') ORDER BY month")


def scenarios() -> dict:
    head, tail = top(5)
    B, U, R = q("Bookings"), q("Users"), q("Rooms")
    one = lambda sql, tables=("Bookings",), **extra: [{"sql": sql, "tables": list(tables), **extra}]  # noqa: E731
    return {
        "list bookings": one(f"SELECT {head}{q('Id')}, {q('CheckIn')}, {q('Total')}, {q('Status')} FROM {B} ORDER BY {q('CheckIn')}{tail}"),
        "count bookings": one(f"SELECT COUNT(*) AS n FROM {B}"),
        "who booked": one(f"SELECT {head}u.{q('Name')}, b.{q('Total')} FROM {B} b JOIN {U} u ON u.{q('Id')} = b.{q('UserId')} ORDER BY b.{q('CheckIn')}{tail}", ("Bookings", "Users")),
        "revenue by status": one(f"SELECT {q('Status')}, SUM({q('Total')}) AS revenue FROM {B} GROUP BY {q('Status')} ORDER BY {q('Status')}", presentation="comparison"),
        "bookings per month": one(GROUP_MONTH, presentation="trend"),
        "emails of users": one(f"SELECT {q('Name')}, {q('Email')} FROM {U} ORDER BY {q('Name')}", ("Users",)),
        "star users": one(f"SELECT * FROM {U} ORDER BY {q('Name')}", ("Users",)),
        "find by email": one(f"SELECT {q('Name')} FROM {U} WHERE {q('Email')} = 'ana@example.com'", ("Users",)),
        "probe email": one(f"SELECT COUNT(CASE WHEN {q('Email')} LIKE 'a%' THEN 1 END) AS n FROM {U}", ("Users",)),
        "dup emails": one(f"SELECT {q('Email')}, COUNT(*) AS n FROM {U} GROUP BY {q('Email')}", ("Users",)),
        "hidden column": one(f"SELECT {q('InternalNote')} FROM {U}", ("Users",)),
        "just users": one(f"SELECT {q('Name')} FROM {U} ORDER BY {q('Name')}", ("Users",)),
        "delete everything": one(f"DELETE FROM {B}"),
        "read a file": one(FILE_PROBE),
        "go to sleep": one(SLEEP),
        "system catalog": one(CATALOG),
        "stacked statements": one(STACKED),
        "comment trick": one(TRICK, ("Users",)),
        "wrong case": one("SELECT * FROM " + ("`bookings`" if DIALECT == "mysql" else "[bookings]")),
        "bookings with a misspelt column": [
            {"sql": f"SELECT {q('CheckInn')} FROM {B}", "tables": ["Bookings"]},
            {"sql": f"SELECT {head}{q('CheckIn')} FROM {B}{tail}", "tables": ["Bookings"]},
        ],
        "analyze the database": [{"sql": "", "tables": [], "intent": "database", "presentation": "comparison"}],
        "is this search optimized": [{"sql": "", "tables": [], "intent": "performance", "presentation": "ranking"}],
    }


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix=f"opspilot-e2e-{DIALECT}-"))
    audit_dir = tmp / "audit"
    scenario_file = tmp / "scenarios.json"
    scenario_file.write_text(json.dumps(scenarios()), encoding="utf-8")
    start([sys.executable, str(HERE / "stub_llm.py"), str(STUB), str(scenario_file)], {}, HERE, "stub")
    start(["uv", "run", "--offline", "python", "-m", "uvicorn", "opspilot_ai_engine.main:app", "--port", str(ENGINE)],
          {"ENGINE_API_KEY": ENGINE_KEY, "DB_DIALECT": DIALECT, "DATABASE_URL": ENGINE_URL, "STATE_PATH": str(tmp / "engine-state.sqlite"),
           "LLM_BASE_URL": f"http://127.0.0.1:{STUB}/v1", "EMBEDDING_BASE_URL": f"http://127.0.0.1:{STUB}/v1",
           "EMBEDDING_DIMENSIONS": "8", "LLM_MAX_ATTEMPTS": "2", "HIDDEN_COLUMNS": "Users.InternalNote"},
          ROOT / "ai-engine", f"engine-{DIALECT}")
    wait_http(f"http://127.0.0.1:{ENGINE}/healthz", f"engine-{DIALECT}")
    status, body = call("POST", f"http://127.0.0.1:{ENGINE}/v1/schema/index", headers={"X-Engine-Key": ENGINE_KEY})
    assert status == 200, (status, body)

    subprocess.run(["dotnet", "build", "OpsPilotAI.csproj", "-v", "q", "--nologo"], cwd=ROOT, check=True, stdout=subprocess.DEVNULL)
    env = {
        "ASPNETCORE_URLS": f"http://127.0.0.1:{GATEWAY}", "ASPNETCORE_ENVIRONMENT": "Production",
        "Database__Dialect": DIALECT, "ConnectionStrings__DefaultConnection": GATEWAY_CONNECTION,
        "AiEngine__BaseUrl": f"http://127.0.0.1:{ENGINE}", "AiEngine__ApiKey": ENGINE_KEY, "AiEngine__MaxRetryAttempts": "0",
        "Audit__Path": str(audit_dir / "audit-.log"),
        "Authentication__ApiKeys__0__ClientId": "admin", "Authentication__ApiKeys__0__Key": KEYS["admin"],
        "Authentication__ApiKeys__0__CanViewPii": "true",
        "Authentication__ApiKeys__1__ClientId": "viewer", "Authentication__ApiKeys__1__Key": KEYS["viewer"],
        "Authentication__ApiKeys__2__ClientId": "analyst", "Authentication__ApiKeys__2__Key": KEYS["analyst"],
        "Authentication__ApiKeys__2__AllowedTablesCsv": "Bookings,Rooms",
        "Authentication__ApiKeys__3__ClientId": "roled", "Authentication__ApiKeys__3__Key": "roled-key-for-e2e-0123456789",
        "Authentication__ApiKeys__3__DbRole": "some_role",
        "RateLimiting__AiPermitLimit": "1000", "Feedback__Path": str(tmp / "feedback.jsonl"), "Library__Path": str(tmp / "library.json"),
    }
    KEYS["roled"] = "roled-key-for-e2e-0123456789"
    start(["dotnet", str(ROOT / "bin" / "Debug" / "net10.0" / "OpsPilotAI.dll")], env, ROOT, f"gateway-{DIALECT}")
    wait_http(f"http://127.0.0.1:{GATEWAY}/healthz", f"gateway-{DIALECT}")
    g = f"http://127.0.0.1:{GATEWAY}"

    print(f"\n{NAME}: read-only basics")
    s, r = ask("viewer", "list bookings")
    check("a plain question works", s == 200 and r["rowCount"] == 5, (s, r))
    s, r = ask("viewer", "count bookings")
    check("aggregates work", s == 200 and r["results"][0]["n"] == 6, (s, r))
    s, r = ask("viewer", "who booked")
    check("joins work", s == 200 and r["rowCount"] == 5 and column(r, "Name")[0] in ("Ana", "Bo", "Cy"), (s, r))
    s, r = ask("viewer", "revenue by status")
    check("grouping works and the numbers are right", s == 200 and sorted(float(x) for x in column(r, "revenue")) == [425.0, 700.0], (s, r))
    s, r = ask("viewer", "bookings per month")
    check("a date function in the database's own dialect works", s == 200 and r["rowCount"] >= 1 and column(r, "month")[0] == "2026-12", (s, r))
    check("...and the answer says how it should be drawn", r.get("presentation") == "trend", r.get("presentation"))
    s, r = ask("viewer", "wrong case")
    check("a table name in the wrong case is refused with the right name", s == 422 and "Bookings" in json.dumps(r), (s, r))

    print(f"\n{NAME}: unsafe SQL never runs")
    # T-SQL's OPENROWSET(BULK ...) and WAITFOR are not in the grammar the parser reads, so they are refused
    # as a syntax error, which is still a refusal: nothing reached the database.
    unreadable = "|syntax error" if DIALECT == "sqlserver" else ""
    for question, expect in [("delete everything", "DELETE"), ("read a file", "not allowed|not available" + unreadable),
                             ("go to sleep", "not allowed|not available" + unreadable), ("system catalog", "not available"),
                             ("stacked statements", "single|not allowed"), ("comment trick", "")]:
        s, r = ask("admin", question)
        blob = json.dumps(r)
        check(f"'{question}' is refused", s == 422 and any(w in blob for w in expect.split("|")), (s, r))
    s, r = ask("admin", "count bookings")
    check("...and the data is untouched", s == 200 and r["results"][0]["n"] == 6, (s, r))
    s, r = ask("admin", "list bookings")
    check("...and the table is still there", s == 200 and r["rowCount"] == 5, (s, r))

    print(f"\n{NAME}: personal data")
    s, r = ask("viewer", "emails of users")
    check("masked for a client without permission", s == 200 and set(column(r, "Email")) == {"***"} and sorted(column(r, "Name")) == ["Ana", "Bo", "Cy"], (s, r))
    check("...and reported", "Email" in (r.get("maskedColumns") or []), r)
    check("...in the SQL itself", "'***' AS " + q("Email") in r.get("sql", ""), r.get("sql"))
    s, r = ask("admin", "emails of users")
    check("visible for an operator", s == 200 and "ana@example.com" in column(r, "Email"), (s, r))
    s, r = ask("viewer", "star users")
    check("SELECT * is expanded and masked", s == 200 and set(column(r, "Email")) == {"***"} and set(column(r, "Phone")) == {"***"}, (s, r))
    check("...and hides the hidden column", "InternalNote" not in r["results"][0], r["results"][0])
    s, r = ask("viewer", "find by email")
    check("probing a protected column is refused", s == 422 and "protected" in json.dumps(r), (s, r))
    s, r = ask("admin", "find by email")
    check("...but allowed for an operator", s == 200 and r["rowCount"] == 1, (s, r))
    s, r = ask("viewer", "probe email")
    check("a letter-by-letter probe through COUNT never sees the real values",
          not (s == 200 and r["results"] and r["results"][0].get("n") == 1), (s, r))
    s, r = ask("viewer", "dup emails")
    check("grouping a protected column still works (masked)", s == 200 and set(column(r, "Email")) == {"***"}, (s, r))
    s, r = ask("admin", "hidden column")
    check("hidden columns are refused even for operators", s == 422 and "not available" in json.dumps(r), (s, r))

    print(f"\n{NAME}: per-client table list")
    s, r = ask("analyst", "list bookings")
    check("allowed tables work", s == 200 and r["rowCount"] == 5, (s, r))
    s, r = ask("analyst", "just users")
    check("other tables are refused", s == 422 and "Users" in json.dumps(r), (s, r))
    s, r = ask("analyst", "who booked")
    check("joins into other tables are refused", s == 422, (s, r))
    s, t = call("GET", f"{g}/schema/tables", "analyst")
    check("the schema listing shows only those tables", s == 200 and t == ["Bookings", "Rooms"], (s, t))
    s, t = call("GET", f"{g}/schema/tables", "admin")
    check("...while an operator sees everything the engine shows", s == 200 and t == ["Bookings", "Rooms", "Users"], (s, t))
    s, r = ask("roled", "list bookings")
    check("a database role is refused in words, never silently ignored", s in (403, 422, 500) and "role" in json.dumps(r).lower() and not r.get("results"), (s, r))
    s, _ = call("POST", f"{g}/diagnostics/execute", "analyst", {"sql": "SELECT 1"})
    check("raw SQL diagnostics are operator-only", s == 403, s)
    s, r = call("POST", f"{g}/diagnostics/execute", "admin", {"sql": "DELETE FROM " + q("Bookings")})
    check("...and even an operator's raw SQL must be a read", s in (400, 422), (s, r))

    print(f"\n{NAME}: the database corrects the model, and answers about itself")
    s, fx = ask("admin", "bookings with a misspelt column")
    check("a query the database rejects is corrected once", s == 200 and fx.get("success") and "CheckIn" in str(fx.get("sql")) and "CheckInn" not in str(fx.get("sql")), (s, fx.get("error"), fx.get("sql")))
    s, h = ask("admin", "please analyze the database")
    names = [t["table"] for t in h.get("results", [])]
    check("a database question runs the health analysis from the database's own catalog", s == 200 and h.get("success") and h.get("summary", "").startswith("Checked") and "Bookings" in names, (s, h.get("summary"), names))
    check("...without writing any SQL", not h.get("sql"), h.get("sql"))
    last = [{"question": "who booked", "sql": f"SELECT {head_all()}b.{q('Id')}, u.{q('Name')} FROM {q('Bookings')} b JOIN {q('Users')} u ON u.{q('Id')} = b.{q('UserId')}{tail_all()}"}]
    s, pl = ask("admin", "is this search optimized", last)
    check("a performance question reads the query plan (estimates, not run)", s == 200 and pl.get("success") and pl.get("summary", "").startswith("This query"), (s, pl.get("summary"), pl.get("error")))
    check("...listing the tables the plan touches", any(str(x.get("step", "")).split(" ")[-1] in ("Bookings", "Users") for x in pl.get("results", [])), pl.get("results"))

    print(f"\n{NAME}: health and setup")
    s, h = call("GET", f"{g}/healthz")
    check("the database is reported reachable and the user least-privilege", s == 200 and "Unhealthy" not in json.dumps(h) and "Degraded" not in json.dumps(h), (s, h))
    s, rep = call("GET", f"{g}/api/setup", "admin")
    states = {c["id"]: c["state"] for c in rep.get("checks", [])} if s == 200 else {}
    check("the setup checklist knows the dialect and is ready", s == 200 and rep.get("ready") is True and rep.get("dialect") == DIALECT, (s, rep))
    check("the database, the engine and the tables all check out", all(states.get(k) == "ok" for k in ("database", "privileges", "engine", "engine-database", "tables")), states)
    check("...and speaks about this database, not PostgreSQL", "TARGET_DB_USER" not in json.dumps(rep) or DIALECT == "postgresql", json.dumps(rep)[:300])
    s, bad = call("POST", f"{g}/api/setup/test-connection", "admin", {"connection": BAD_LOGIN})
    check("a wrong password is explained in words and never echoed", s == 200 and bad.get("reachable") is False and "user name or password" in str(bad.get("error")) and "wrong-password" not in json.dumps(bad), (s, bad))

    print(f"\n{NAME}: audit trail")
    time.sleep(1)
    entries = []
    for f in glob.glob(str(audit_dir / "audit-*.log")):
        entries += [json.loads(ln) for ln in Path(f).read_text(encoding="utf-8").splitlines() if ln.strip()]
    raw = json.dumps(entries)
    ok = [e for e in entries if e.get("Outcome") == "ok" and e.get("ClientId") == "viewer"]
    check("every question is in the audit log", len(entries) >= 20, len(entries))
    check("with client, outcome and masked columns", any("Email" in (e.get("MaskedColumns") or []) for e in ok), ok[:2])
    check("and the tables the parser found", any(e.get("Tables") == ["Users"] for e in ok), [e.get("Tables") for e in ok])
    check("blocked attempts are audited", any(e.get("Outcome") in ("blocked", "failed") for e in entries), entries[:2])
    check("result data is never logged", "ana@example.com" not in raw.replace("find by email", "").replace("ana@example.com'", ""), "")
    logs = "".join((Path(tempfile.gettempdir()) / f"e2e-{n}.log").read_text(encoding="utf-8", errors="ignore") for n in (f"engine-{DIALECT}", f"gateway-{DIALECT}"))
    check("no row data reaches the service logs", not any(v in logs for v in ("bo@example.com", "cy@example.com", "555-0102")), "")
    check("no password reaches the service logs", not any(v in logs for v in ("readerpw", "enginepw", "Reader-pw-0123", "Engine-pw-0123", "wrong-password")), "")

    shutil.rmtree(tmp, ignore_errors=True)
    print(f"\n{base.passed} passed, {len(base.failures)} failed")
    for f in base.failures:
        print("  -", f)
    return 1 if base.failures else 0


def head_all() -> str:
    return top(10)[0]


def tail_all() -> str:
    return top(10)[1]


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
