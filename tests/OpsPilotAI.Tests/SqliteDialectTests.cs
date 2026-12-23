using System.Net;
using System.Net.Http.Headers;
using System.Net.Http.Json;
using System.Text.Json;
using Microsoft.Data.Sqlite;
using Microsoft.Extensions.Logging.Abstractions;
using Microsoft.Extensions.Options;
using OpsPilotAI.Common.Exceptions;
using OpsPilotAI.Features.Query.Models;
using OpsPilotAI.Features.Setup;
using OpsPilotAI.Infrastructure.AiEngine;
using OpsPilotAI.Infrastructure.Dialects;
using OpsPilotAI.Infrastructure.Dialects.Sqlite;
using Xunit;

namespace OpsPilotAI.Tests;

public class SqliteValidatorTests
{
    private readonly SqliteSqlValidator _validator = new();

    [Theory]
    [InlineData("SELECT * FROM bookings LIMIT 5")]
    [InlineData("select name from guests where id > 3 limit 5;")]
    [InlineData("WITH t AS (SELECT 1 AS x) SELECT x FROM t")]
    [InlineData("SELECT * FROM t WHERE status = 'delete' OR note = 'DROP TABLE x'")]      // keywords in values are data
    [InlineData("SELECT \"update\", [delete], `drop` FROM t")]                            // ...and in quoted names, all three kinds
    [InlineData("SELECT 'a;b' AS x")]                                                     // semicolon inside a literal
    [InlineData("SELECT 'it''s; DROP TABLE x' AS x")]                                     // an escaped quote does not end the literal
    [InlineData("SELECT 1 /* DELETE */ -- UPDATE\n, 2")]                                  // comments
    [InlineData("SELECT created_at, deleted_flag, reset_count, begin_date FROM orders")]  // words that merely contain keywords
    [InlineData("SELECT replace(name, 'a', 'b') FROM t")]                                 // REPLACE the function is not REPLACE the statement
    [InlineData("SELECT strftime('%Y-%m', checkin) AS month, count(*) FROM bookings GROUP BY 1")]
    [InlineData("VALUES (1), (2)")]
    [InlineData("SELECT value FROM json_each('[1,2]')")]
    public void Allows_read_only_queries(string sql) =>
        Assert.True(_validator.Validate(sql).IsValid, _validator.Validate(sql).Message);

    [Theory]
    [InlineData("", "empty")]
    [InlineData("DELETE FROM t", "DELETE")]
    [InlineData("INSERT INTO t VALUES (1)", "INSERT")]
    [InlineData("REPLACE INTO t VALUES (1)", "REPLACE")]
    [InlineData("UPDATE t SET a = 1", "UPDATE")]
    [InlineData("DROP TABLE t", "DROP")]
    [InlineData("CREATE TABLE x (a)", "CREATE")]
    [InlineData("ATTACH DATABASE 'other.db' AS o", "ATTACH")]
    [InlineData("PRAGMA writable_schema = 1", "PRAGMA")]
    [InlineData("VACUUM", "VACUUM")]
    [InlineData("SELECT 1; DROP TABLE t", "single")]
    [InlineData("SELECT 1 /* x */; SELECT 2", "single")]
    [InlineData("WITH d AS (SELECT 1) DELETE FROM t", "DELETE")]
    [InlineData("EXPLAIN SELECT 1", "EXPLAIN")]
    [InlineData("BEGIN", "BEGIN")]
    public void Blocks_writes_and_multiple_statements(string sql, string expected)
    {
        var (valid, message) = _validator.Validate(sql);
        Assert.False(valid);
        Assert.Contains(expected, message, StringComparison.OrdinalIgnoreCase);
    }

    [Theory]
    [InlineData("SELECT load_extension('evil')")]
    [InlineData("SELECT LOAD_EXTENSION('evil')")]
    [InlineData("SELECT \"load_extension\"('evil')")]
    [InlineData("SELECT [load_extension]('evil')")]
    [InlineData("SELECT readfile('/etc/passwd')")]
    [InlineData("SELECT writefile('/tmp/x', 'y')")]
    [InlineData("SELECT edit('x')")]
    [InlineData("SELECT zeroblob(1000000000)")]
    [InlineData("SELECT randomblob(1000000000)")]
    [InlineData("SELECT * FROM pragma_table_info('t')")]
    [InlineData("SELECT * FROM pragma_database_list")]                                    // no parentheses at all
    [InlineData("SELECT * FROM \"pragma_database_list\"")]
    public void Blocks_dangerous_functions_and_pragma_tables(string sql)
    {
        var (valid, message) = _validator.Validate(sql);
        Assert.False(valid);
        Assert.Contains("not allowed", message);
    }

    [Theory]
    [InlineData("SELECT 1", "SELECT 1 LIMIT 100;")]
    [InlineData("SELECT 1;", "SELECT 1 LIMIT 100;")]
    [InlineData("SELECT 1 LIMIT 5", "SELECT 1 LIMIT 5;")]
    [InlineData("SELECT 'limit' AS word", "SELECT 'limit' AS word LIMIT 100;")]            // a literal is not a LIMIT
    public void Adds_a_limit_only_when_there_is_none(string sql, string expected) =>
        Assert.Equal(expected, _validator.EnsureLimit(sql));
}

/// <summary>The executor on a real file. Several tests hand it SQL the validator would have refused: the barriers behind it must hold alone.</summary>
public sealed class SqliteExecutorTests : IDisposable
{
    private readonly string _dir = Path.Combine(Path.GetTempPath(), "opspilot-tests", $"sqlite-{Guid.NewGuid():N}");
    private readonly string _file;

    public SqliteExecutorTests()
    {
        Directory.CreateDirectory(_dir);
        _file = Path.Combine(_dir, "data.sqlite");
        using var connection = new SqliteConnection($"Data Source={_file};Pooling=False");
        connection.Open();
        using var command = connection.CreateCommand();
        command.CommandText = """
            CREATE TABLE guests (id INTEGER PRIMARY KEY, name TEXT, email TEXT, nights INTEGER, rate REAL, since DATE);
            INSERT INTO guests VALUES (1, 'Ana', 'ana@example.com', 3, 120.5, '2025-01-04'), (2, 'Bo', 'bo@example.com', 1, 99, '2025-02-10');
            CREATE TABLE _opspilot_imports (table_name TEXT, source TEXT);
            INSERT INTO _opspilot_imports VALUES ('guests', 'private-file-name.csv');
            """;
        command.ExecuteNonQuery();
    }

    public void Dispose()
    {
        SqliteConnection.ClearAllPools();
        try { Directory.Delete(_dir, recursive: true); } catch (IOException) { }
    }

    private SqliteQueryExecutor Executor(string? file = null, int timeoutSeconds = 30, int maxRows = 100) =>
        new(new SqliteConnectionFactory($"Data Source={file ?? _file}"),
            Options.Create(new QueryExecutionOptions { StatementTimeoutSeconds = timeoutSeconds, MaxRows = maxRows }),
            NullLogger<SqliteQueryExecutor>.Instance);

    private long Count(string table)
    {
        using var connection = new SqliteConnection($"Data Source={_file};Mode=ReadOnly;Pooling=False");
        connection.Open();
        using var command = connection.CreateCommand();
        command.CommandText = $"SELECT count(*) FROM {table}";
        return (long)command.ExecuteScalar()!;
    }

    [Fact]
    public async Task Runs_a_select_and_returns_the_rows_with_their_types()
    {
        var result = await Executor().ExecuteAsync("SELECT name, nights, rate, since FROM guests ORDER BY id");
        Assert.True(result.Success);
        Assert.Equal(2, result.RowCount);
        var first = Assert.IsAssignableFrom<IDictionary<string, object>>(result.Rows[0]);
        Assert.Equal("Ana", first["name"]);
        Assert.Equal(3L, first["nights"]);
        Assert.Equal(120.5, first["rate"]);
        Assert.Equal("2025-01-04", first["since"]);
    }

    [Fact]
    public async Task Stops_reading_at_the_row_cap_and_says_so()
    {
        var result = await Executor(maxRows: 1).ExecuteAsync("SELECT * FROM guests");
        Assert.Equal(1, result.RowCount);
        Assert.True(result.Truncated);
    }

    [Theory]
    [InlineData("INSERT INTO guests (name) VALUES ('x')")]
    [InlineData("UPDATE guests SET name = 'x'")]
    [InlineData("DELETE FROM guests")]
    [InlineData("DROP TABLE guests")]
    [InlineData("CREATE TABLE evil (a)")]
    [InlineData("ATTACH DATABASE ':memory:' AS other")]
    [InlineData("PRAGMA query_only = OFF")]
    [InlineData("PRAGMA writable_schema = 1")]
    [InlineData("VACUUM")]
    [InlineData("WITH d AS (SELECT 1) INSERT INTO guests (name) SELECT 'x' FROM d")]
    public async Task Writes_and_pragmas_fail_even_with_no_validator_in_front(string sql)
    {
        await Assert.ThrowsAsync<PipelineException>(() => Executor().ExecuteAsync(sql));
        Assert.Equal(2, Count("guests"));
    }

    [Theory]
    [InlineData("SELECT randomblob(16)")]
    [InlineData("SELECT zeroblob(1000000000)")]
    [InlineData("SELECT * FROM pragma_database_list")]
    [InlineData("SELECT * FROM sqlite_master")]
    [InlineData("SELECT * FROM _opspilot_imports")]
    public async Task Dangerous_functions_and_hidden_tables_are_refused_by_sqlite_itself(string sql)
    {
        var ex = await Assert.ThrowsAsync<PipelineException>(() => Executor().ExecuteAsync(sql));
        Assert.False(ex.CorrectableByModel);
        Assert.DoesNotContain("private-file-name", ex.Message);
    }

    [Theory]
    [InlineData("SELECT load_extension('x')")]
    [InlineData("SELECT readfile('/etc/passwd')")]
    [InlineData("SELECT writefile('/tmp/x', 'y')")]
    public async Task File_and_extension_functions_do_not_run_whether_or_not_this_build_has_them(string sql) =>
        // Some builds do not contain them at all ("no such function"), others would, but the authorizer refuses them.
        await Assert.ThrowsAsync<PipelineException>(() => Executor().ExecuteAsync(sql));

    [Fact]
    public async Task A_misspelt_column_is_feedback_for_the_model_not_a_text_literal()
    {
        // With double-quoted strings enabled SQLite would quietly return the text "nme" for every row.
        var ex = await Assert.ThrowsAsync<PipelineException>(() => Executor().ExecuteAsync("SELECT \"nme\" FROM guests"));
        Assert.True(ex.CorrectableByModel);
        Assert.Contains("no such column", ex.DatabaseMessage);
    }

    [Fact]
    public async Task An_unknown_table_is_correctable_by_the_model()
    {
        var ex = await Assert.ThrowsAsync<PipelineException>(() => Executor().ExecuteAsync("SELECT * FROM nothing_here"));
        Assert.True(ex.CorrectableByModel);
        Assert.Contains("no such table", ex.DatabaseMessage);
    }

    [Fact]
    public async Task A_runaway_query_is_stopped_at_the_timeout()
    {
        var watch = System.Diagnostics.Stopwatch.StartNew();
        var ex = await Assert.ThrowsAsync<PipelineException>(() => Executor(timeoutSeconds: 1).ExecuteAsync(
            "WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM n) SELECT count(*) FROM n"));
        Assert.Contains("longer than 1 seconds", ex.Message);
        Assert.True(watch.Elapsed < TimeSpan.FromSeconds(10), $"took {watch.Elapsed}");
    }

    [Fact]
    public async Task A_database_role_is_refused_because_a_file_has_none()
    {
        var ex = await Assert.ThrowsAsync<PipelineException>(() => Executor().ExecuteAsync("SELECT 1", "analyst_ro"));
        Assert.Contains("no database roles", ex.Message);
    }

    [Fact]
    public async Task A_missing_file_is_not_created_and_the_message_says_what_to_do()
    {
        var missing = Path.Combine(_dir, "not-there.sqlite");
        var ex = await Assert.ThrowsAsync<PipelineException>(() => Executor(missing).ExecuteAsync("SELECT 1"));
        Assert.Contains("no data yet", ex.Message);
        Assert.False(File.Exists(missing));
    }

    [Fact]
    public void The_connection_is_read_only_whatever_the_configuration_says()
    {
        using var connection = new SqliteConnectionFactory($"Data Source={_file};Mode=ReadWriteCreate").Open();
        using var command = connection.CreateCommand();
        command.CommandText = "INSERT INTO guests (name) VALUES ('x')";
        var ex = Assert.Throws<SqliteException>(() => command.ExecuteNonQuery());
        Assert.Equal(8, ex.SqliteErrorCode);   // SQLITE_READONLY
    }

    [Fact]
    public async Task The_inspector_counts_only_the_users_tables_and_never_names_the_folder()
    {
        var inspector = new SqliteDatabaseInspector(new SqliteConnectionFactory($"Data Source={_file}"), new SqliteSetupGuide());
        var found = await inspector.InspectConfiguredAsync(default);
        Assert.True(found.Reachable);
        Assert.Equal(1, found.Tables);            // _opspilot_imports is not the user's data
        Assert.Equal("data.sqlite", found.Database);
        Assert.StartsWith("SQLite ", found.ServerVersion);

        var none = await new SqliteDatabaseInspector(new SqliteConnectionFactory($"Data Source={Path.Combine(_dir, "no.sqlite")}"), new SqliteSetupGuide())
            .InspectConfiguredAsync(default);
        Assert.False(none.Reachable);
        Assert.DoesNotContain(_dir, none.Error);
    }

    [Fact]
    public async Task The_health_check_calls_a_missing_file_degraded_not_down()
    {
        var healthy = await new SqliteFileHealthCheck(new SqliteConnectionFactory($"Data Source={_file}")).CheckHealthAsync(null!);
        Assert.Equal(Microsoft.Extensions.Diagnostics.HealthChecks.HealthStatus.Healthy, healthy.Status);
        var waiting = await new SqliteFileHealthCheck(new SqliteConnectionFactory($"Data Source={Path.Combine(_dir, "x.sqlite")}")).CheckHealthAsync(null!);
        Assert.Equal(Microsoft.Extensions.Diagnostics.HealthChecks.HealthStatus.Degraded, waiting.Status);
    }
}

public class SqliteSetupTests
{
    private static async Task<SetupReport> Run(DatabaseInspection db, EngineSetupStatus? engine) =>
        await new SetupService(new FakeInspector { Configured = db }, new SqliteSetupGuide(), new FakeEngine { Status = engine }).StatusAsync(default);

    private static readonly EngineSetupStatus Files = new(true, null, "main", 2, 2, "gemini", null, "embed", 3072, 0, 0, "sqlite", true);

    [Fact]
    public async Task A_file_has_no_login_so_the_checklist_has_no_privilege_line()
    {
        var report = await Run(new(true, null, "data.sqlite", "read-only file", [], 2), Files);
        Assert.True(report.Ready);
        Assert.DoesNotContain(report.Checks, c => c.Id == "privileges");
        Assert.True(report.AcceptsFiles);
        Assert.Equal("sqlite", report.Dialect);
        Assert.All(report.Checks, c => Assert.Equal("ok", c.State));
    }

    [Fact]
    public async Task No_data_yet_says_to_upload_a_file_not_to_set_an_environment_variable()
    {
        var report = await Run(new(true, null, "data.sqlite", "read-only file", [], 0), Files with { TablesVisible = 0, TablesIndexed = 0 });
        Assert.False(report.Ready);
        var tables = report.Checks.Single(c => c.Id == "tables");
        Assert.Equal("fail", tables.State);
        Assert.Contains("CSV or Excel", tables.Fix);
        Assert.DoesNotContain("TARGET_DB", tables.Fix);
    }

    [Fact]
    public async Task A_missing_file_points_at_the_upload_box()
    {
        var report = await Run(new(false, "There is no data file yet.", "data.sqlite", "read-only file", []), null);
        Assert.Contains("upload box", report.Checks.Single(c => c.Id == "database").Fix);
        Assert.DoesNotContain("host.docker.internal", report.Checks.Single(c => c.Id == "database").Fix);
    }

    [Fact]
    public void There_is_no_connection_string_to_test_for_a_file()
    {
        Assert.False(new SqliteSetupGuide().TryParse("Host=a;Database=b", out _, out var error));
        Assert.Contains("data file", error);
    }

    [Theory]
    [InlineData("sqlite")]
    [InlineData("SQLite")]
    [InlineData("sqlite3")]
    public void SQLite_is_chosen_by_name(string name) => Assert.Equal("sqlite", DatabaseDialects.Create(name).Name);
}

public class UploadApiTests(GatewayFactory factory) : IClassFixture<GatewayFactory>
{
    private static HttpContent Body(string text) =>
        new ByteArrayContent(System.Text.Encoding.UTF8.GetBytes(text)) { Headers = { ContentType = new MediaTypeHeaderValue("text/csv") } };

    [Fact]
    public async Task An_operator_uploads_and_gets_the_tables_back()
    {
        factory.Engine.Imported.Clear();
        var res = await factory.ClientFor(GatewayFactory.AdminKey).PostAsync("/api/data/upload?filename=bookings.csv", Body("a,b\n1,2\n"));
        Assert.Equal(HttpStatusCode.OK, res.StatusCode);
        var body = await res.Content.ReadFromJsonAsync<JsonElement>();
        Assert.Equal("bookings", body.GetProperty("tables")[0].GetProperty("name").GetString());
        Assert.True(body.GetProperty("indexed").GetBoolean());
        var sent = Assert.Single(factory.Engine.Imported);
        Assert.Equal(("bookings.csv", false), (sent.Name, sent.Replace));
        Assert.Equal("a,b\n1,2\n", System.Text.Encoding.UTF8.GetString(sent.Content));
    }

    [Fact]
    public async Task Replace_is_passed_on_and_only_the_file_name_is_used_never_a_path()
    {
        factory.Engine.Imported.Clear();
        var res = await factory.ClientFor(GatewayFactory.AdminKey).PostAsync("/api/data/upload?filename=..%5C..%5Cetc%5Cbookings.csv&replace=true", Body("a\n1\n"));
        Assert.Equal(HttpStatusCode.OK, res.StatusCode);
        var sent = Assert.Single(factory.Engine.Imported);
        Assert.True(sent.Replace);
        Assert.Equal("bookings.csv", sent.Name);
    }

    [Fact]
    public async Task A_client_with_a_table_list_or_without_pii_rights_cannot_add_data()
    {
        factory.Engine.Imported.Clear();
        Assert.Equal(HttpStatusCode.Forbidden, (await factory.ClientFor(GatewayFactory.AnalystKey).PostAsync("/api/data/upload?filename=a.csv", Body("a\n1\n"))).StatusCode);
        Assert.Equal(HttpStatusCode.Unauthorized, (await factory.CreateClient().PostAsync("/api/data/upload?filename=a.csv", Body("a\n1\n"))).StatusCode);
        Assert.Empty(factory.Engine.Imported);
    }

    [Fact]
    public async Task An_empty_file_and_a_missing_name_are_400()
    {
        var admin = factory.ClientFor(GatewayFactory.AdminKey);
        Assert.Equal(HttpStatusCode.BadRequest, (await admin.PostAsync("/api/data/upload?filename=a.csv", Body(""))).StatusCode);
        Assert.Equal(HttpStatusCode.BadRequest, (await admin.PostAsync("/api/data/upload", Body("a\n1\n"))).StatusCode);
    }

    [Fact]
    public async Task A_refusal_from_the_engine_reaches_the_uploader_in_its_own_words_with_its_own_status()
    {
        factory.Engine.ImportError = new UploadRejectedException(HttpStatusCode.Conflict, "A table named \"bookings\" already exists.");
        try
        {
            var res = await factory.ClientFor(GatewayFactory.AdminKey).PostAsync("/api/data/upload?filename=bookings.csv", Body("a\n1\n"));
            Assert.Equal(HttpStatusCode.Conflict, res.StatusCode);
            Assert.Contains("already exists", await res.Content.ReadAsStringAsync());
        }
        finally { factory.Engine.ImportError = null; }
    }

    [Fact]
    public async Task A_file_over_the_limit_is_413_before_the_engine_hears_of_it()
    {
        factory.Engine.Imported.Clear();
        using var tooBig = new ByteArrayContent(new byte[51 * 1024 * 1024]) { Headers = { ContentType = new MediaTypeHeaderValue("application/octet-stream") } };
        var res = await factory.ClientFor(GatewayFactory.AdminKey).PostAsync("/api/data/upload?filename=big.csv", tooBig);
        Assert.Equal(HttpStatusCode.RequestEntityTooLarge, res.StatusCode);
        Assert.Empty(factory.Engine.Imported);
    }
}
