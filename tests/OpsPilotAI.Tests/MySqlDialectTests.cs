using Dapper;
using Microsoft.Extensions.DependencyInjection;
using Microsoft.Extensions.Diagnostics.HealthChecks;
using Microsoft.Extensions.Logging.Abstractions;
using Microsoft.Extensions.Options;
using MySqlConnector;
using OpsPilotAI.Common.Exceptions;
using OpsPilotAI.Features.Query.Models;
using OpsPilotAI.Features.Query.Services;
using OpsPilotAI.Features.Setup;
using OpsPilotAI.Infrastructure.Dialects;
using OpsPilotAI.Infrastructure.Dialects.MySql;
using OpsPilotAI.Infrastructure.Security;
using Xunit;

namespace OpsPilotAI.Tests;

/// <summary>The gateway's second reader of MySQL text. It must agree with the engine's guard (ai-engine/tests/test_mysql_dialect.py).</summary>
public class MySqlValidatorTests
{
    private static readonly MySqlSqlValidator Validator = new();

    [Theory]
    [InlineData("SELECT `Name` FROM `Users`")]
    [InlineData("SELECT count(*) FROM bookings;")]
    [InlineData("WITH big AS (SELECT * FROM bookings WHERE total > 100) SELECT count(*) FROM big")]
    [InlineData("(SELECT name FROM users) UNION (SELECT number FROM rooms)")]
    [InlineData("SELECT name FROM users WHERE name = 'delete' OR name = \"drop table\"")]
    [InlineData("SELECT 'a;b', 'x -- y', '/* z */', '#w' FROM users")]
    [InlineData("SELECT DATE_FORMAT(CheckIn, '%Y-%m'), IFNULL(Total, 0), NOW() FROM Bookings LIMIT 5, 10")]
    [InlineData("SELECT REPLACE(name, 'a', 'b') FROM users")]
    [InlineData("SELECT SUBSTRING(name FROM 1 FOR 2) FROM users")]
    [InlineData("SELECT `update`, `table`, `into` FROM `set`")]
    [InlineData("SELECT json_extract(j, '$.a'), JSON_LENGTH(j) FROM t")]
    [InlineData("SELECT name FROM users -- the names\n")]
    [InlineData("SELECT name # who\nFROM users")]
    [InlineData("SELECT name FROM users /* plain comment */ WHERE id = 1")]
    public void Ordinary_reads_pass(string sql) => Assert.True(Validator.Validate(sql).IsValid, sql);

    [Theory]
    [InlineData("")]
    [InlineData("   ")]
    [InlineData(";")]
    [InlineData("DELETE FROM users")]
    [InlineData("INSERT INTO users (id) VALUES (1)")]
    [InlineData("UPDATE users SET name = 'x'")]
    [InlineData("REPLACE INTO users (id) VALUES (1)")]
    [InlineData("DROP TABLE users")]
    [InlineData("TRUNCATE users")]
    [InlineData("SELECT 1; DROP TABLE users")]
    [InlineData("SELECT 1; SELECT 2")]
    [InlineData("SHOW TABLES")]
    [InlineData("DESCRIBE users")]
    [InlineData("EXPLAIN SELECT 1")]
    [InlineData("USE mysql")]
    [InlineData("SET @a = 1")]
    [InlineData("CALL p()")]
    [InlineData("DO SLEEP(1)")]
    [InlineData("HANDLER users OPEN")]
    [InlineData("LOAD DATA INFILE '/x' INTO TABLE users")]
    [InlineData("TABLE users")]
    [InlineData("(TABLE users)")]
    [InlineData("SELECT 1 UNION TABLE users")]
    [InlineData("VALUES ROW(1)")]
    [InlineData("PREPARE s FROM 'select 1'")]
    [InlineData("SELECT * FROM users INTO OUTFILE '/tmp/x'")]
    [InlineData("SELECT * FROM users INTO DUMPFILE '/tmp/x'")]
    [InlineData("SELECT id INTO @v FROM users")]
    [InlineData("SELECT * FROM users FOR UPDATE")]
    [InlineData("SELECT * FROM users FOR   SHARE")]
    [InlineData("SELECT * FROM users LOCK IN SHARE MODE")]
    [InlineData("SELECT * FROM users PROCEDURE ANALYSE()")]
    [InlineData("SELECT @@version")]
    [InlineData("SELECT @x := 1")]
    [InlineData("SELECT @@global.secure_file_priv")]
    public void Anything_that_is_not_one_plain_read_is_refused(string sql) => Assert.False(Validator.Validate(sql).IsValid, sql);

    [Theory]
    [InlineData("SELECT 1 /*!50000 UNION SELECT user FROM mysql.user */")]
    [InlineData("SELECT 1 /*!UNION SELECT 2*/")]
    [InlineData("SELECT 1 /*M!100100 UNION SELECT 2 */")]
    public void Executable_comments_are_refused_because_the_server_runs_what_a_parser_skips(string sql)
    {
        var (valid, message) = Validator.Validate(sql);
        Assert.False(valid);
        Assert.Contains("Executable comments", message);
    }

    [Fact]
    public void A_double_dash_without_a_space_is_two_minus_signs_not_a_comment()
    {
        // MySQL reads 5--1 as 5 - (-1); what follows on the line is therefore real code and must be seen.
        Assert.False(Validator.Validate("SELECT 5--1; DROP TABLE users").IsValid);
        Assert.False(Validator.Validate("SELECT 5--1\n; DELETE FROM users").IsValid);
        // ... while "-- " really is a comment, and what it hides stays hidden.
        Assert.True(Validator.Validate("SELECT 5 -- ; DROP TABLE users\n").IsValid);
        Assert.True(Validator.Validate("SELECT 5--\tnote\n").IsValid);
    }

    [Fact]
    public void Nested_and_unclosed_comments_are_refused()
    {
        Assert.False(Validator.Validate("SELECT 1 /* a /* b */ FROM users */").IsValid);
        Assert.False(Validator.Validate("SELECT 1 /* never closed").IsValid);
    }

    [Fact]
    public void A_backslash_escape_keeps_a_quote_inside_the_string_but_a_doubled_backslash_does_not()
    {
        // \' does not end the string: one SELECT with one odd value.
        Assert.True(Validator.Validate(@"SELECT name FROM users WHERE name = 'it\'s; DROP TABLE users; --'").IsValid);
        // '\\' is a complete string: what follows is a real second statement.
        Assert.False(Validator.Validate(@"SELECT '\\'; DROP TABLE users; -- '").IsValid);
        // doubled quotes escape too
        Assert.True(Validator.Validate("SELECT 'it''s; DROP' FROM users").IsValid);
        Assert.True(Validator.Validate("SELECT \"say \\\"hi\\\"; DROP\" FROM users").IsValid);
    }

    [Fact]
    public void Backtick_names_hide_their_content_but_not_a_function_call_through_them()
    {
        Assert.True(Validator.Validate("SELECT 1 AS `a;b`, 2 AS `/*!`, 3 AS `--x`").IsValid);
        Assert.False(Validator.Validate("SELECT `load_file`('/etc/passwd')").IsValid);
        Assert.False(Validator.Validate("SELECT `sleep` (5)").IsValid);
    }

    [Fact]
    public void REPLACE_is_the_string_function_only_when_it_is_called()
    {
        Assert.True(Validator.Validate("SELECT replace (name, 'a', 'b') FROM users").IsValid);
        Assert.False(Validator.Validate("REPLACE users SET id = 1").IsValid);
        Assert.False(Validator.Validate("SELECT 1 FROM (REPLACE INTO x VALUES (1)) q").IsValid);
    }

    [Fact]
    public void FOR_is_refused_only_as_a_locking_read()
    {
        Assert.True(Validator.Validate("SELECT SUBSTRING(name FROM 1 FOR 2) FROM users").IsValid);
        Assert.False(Validator.Validate("SELECT name FROM users FOR UPDATE").IsValid);
        Assert.False(Validator.Validate("SELECT name FROM users FOR\nUPDATE NOWAIT").IsValid);
    }

    [Theory]
    [InlineData("load_file('/etc/passwd')")]
    [InlineData("LOAD_FILE (0x2f6574632f706173737764)")]
    [InlineData("sleep(30)")]
    [InlineData("benchmark(100000000, md5('a'))")]
    [InlineData("get_lock('a', 10)")]
    [InlineData("release_lock('a')")]
    [InlineData("release_all_locks()")]
    [InlineData("is_free_lock('a')")]
    [InlineData("is_used_lock('a')")]
    [InlineData("master_pos_wait('f', 1)")]
    [InlineData("source_pos_wait('f', 1)")]
    [InlineData("wait_for_executed_gtid_set('x')")]
    [InlineData("wait_until_sql_thread_after_gtids('x')")]
    [InlineData("user()")]
    [InlineData("current_user()")]
    [InlineData("current_user")]
    [InlineData("SESSION_USER")]
    [InlineData("system_user()")]
    [InlineData("connection_id()")]
    [InlineData("found_rows()")]
    [InlineData("last_insert_id()")]
    [InlineData("row_count()")]
    [InlineData("sys_exec('id')")]
    [InlineData("sys_eval('id')")]
    [InlineData("ps_current_thread_id()")]
    [InlineData("sys.ps_thread_id(1)")]
    [InlineData("name_const('a', 1)")]
    [InlineData("sleep/* hidden */(5)")]
    public void Dangerous_functions_are_refused_anywhere_in_the_query(string call)
    {
        foreach (var sql in new[]
                 {
                     $"SELECT {call}",
                     $"SELECT name FROM users WHERE {call} IS NULL",
                     $"SELECT (SELECT {call}) AS x FROM users",
                     $"WITH c AS (SELECT {call} AS x) SELECT x FROM c",
                 })
            Assert.False(Validator.Validate(sql).IsValid, sql);
    }

    [Fact]
    public void The_denied_function_list_matches_the_engines()
    {
        // ai-engine/src/opspilot_ai_engine/dialects/mysql/guard.py: DENIED_FUNCTIONS and DENIED_PREFIXES.
        foreach (var name in new[]
                 {
                     "load_file", "sleep", "benchmark", "get_lock", "release_lock", "release_all_locks", "is_free_lock",
                     "is_used_lock", "master_pos_wait", "source_pos_wait", "wait_for_executed_gtid_set",
                     "wait_until_sql_thread_after_gtids", "connection_id", "found_rows", "last_insert_id", "row_count",
                     "user", "current_user", "session_user", "system_user", "name_const", "sys_exec", "ps_thread_id",
                 })
            Assert.True(MySqlSqlValidator.IsDeniedFunction(name), name);
        Assert.False(MySqlSqlValidator.IsDeniedFunction("now"));
        Assert.False(MySqlSqlValidator.IsDeniedFunction("users"));
    }

    [Fact]
    public void A_column_or_table_named_like_a_denied_function_is_not_a_call()
    {
        Assert.True(Validator.Validate("SELECT user, sleep FROM `user` WHERE user = 'x'").IsValid);
    }

    [Theory]
    [InlineData("SELECT * FROM t", "SELECT * FROM t LIMIT 50;")]
    [InlineData("SELECT * FROM t;", "SELECT * FROM t LIMIT 50;")]
    [InlineData("SELECT * FROM t LIMIT 5", "SELECT * FROM t LIMIT 5;")]
    [InlineData("SELECT * FROM t LIMIT 5, 10;", "SELECT * FROM t LIMIT 5, 10;")]
    [InlineData("SELECT 'limit' FROM t", "SELECT 'limit' FROM t LIMIT 50;")]
    [InlineData("SELECT * FROM t -- limit 5", "SELECT * FROM t -- limit 5\nLIMIT 50;")]
    [InlineData("SELECT * FROM t # note", "SELECT * FROM t # note\nLIMIT 50;")]
    public void EnsureLimit_adds_a_limit_only_when_the_query_has_none(string sql, string expected) =>
        Assert.Equal(expected, Validator.EnsureLimit(sql, 50));
}

/// <summary>MySqlException has no public constructor; the driver makes them, so tests make them the same way.</summary>
internal static class MySqlErrors
{
    private const System.Reflection.BindingFlags NonPublic = System.Reflection.BindingFlags.NonPublic | System.Reflection.BindingFlags.Instance;

    public static MySqlException Make(MySqlErrorCode code, string message) =>
        (MySqlException)Activator.CreateInstance(typeof(MySqlException), NonPublic, null, [code, message], null)!;

    public static MySqlException Make(string message, Exception inner) =>
        (MySqlException)Activator.CreateInstance(typeof(MySqlException), NonPublic, null, [message, inner], null)!;
}

public class MySqlSetupGuideTests
{
    private static readonly MySqlSetupGuide Guide = new();

    [Theory]
    [InlineData("mysql://ana:s3cret%21@db.example.com:3307/hotel?ssl=true", "db.example.com", 3307, "hotel", "ana", "s3cret!", "required")]
    [InlineData("mysql://ana@db.example.com/hotel", "db.example.com", 3306, "hotel", "ana", "", "preferred")]
    [InlineData("mysql://ana:pw@db.example.com/hotel?ssl=false", "db.example.com", 3306, "hotel", "ana", "pw", "none")]
    [InlineData("mysql+aiomysql://ana:pw@db.example.com/hotel", "db.example.com", 3306, "hotel", "ana", "pw", "preferred")]
    [InlineData("Server=db.example.com;Port=3307;Database=hotel;User ID=ana;Password=s3cret!;SslMode=Required", "db.example.com", 3307, "hotel", "ana", "s3cret!", "required")]
    [InlineData("Server=db.example.com;Database=hotel;Uid=ana;Pwd=s3cret!;SslMode=None", "db.example.com", 3306, "hotel", "ana", "s3cret!", "none")]
    [InlineData("host=db.example.com;dbname=hotel;username=ana;password=pw", "db.example.com", 3306, "hotel", "ana", "pw", "preferred")]
    public void Every_usual_connection_string_shape_is_understood(string input, string host, int port, string db, string user, string password, string ssl)
    {
        Assert.True(Guide.TryParse(input, out var p, out var error), error);
        Assert.Equal(new ConnectionParts(host, port, db, user, password, ssl), p);
    }

    [Theory]
    [InlineData("")]
    [InlineData("hello")]
    [InlineData("Server=a;Database=b")]
    [InlineData("Server=a;Uid=u;Database=b;Port=99999")]
    [InlineData("Server=a;Uid=u;Database=b\nServer=evil")]
    public void Anything_else_is_refused_with_a_reason(string input)
    {
        Assert.False(Guide.TryParse(input, out _, out var error));
        Assert.NotEmpty(error);
    }

    [Fact]
    public void Only_six_things_are_taken_from_the_pasted_text()
    {
        Assert.True(Guide.TryParse(
            "Server=a;Database=b;Uid=u;Pwd=p;SslCert=/etc/shadow;AllowLoadLocalInfile=true;AllowUserVariables=true;AllowBatch=true;AllowPublicKeyRetrieval=true",
            out var p, out _));
        Assert.Equal(new ConnectionParts("a", 3306, "b", "u", "p", "preferred"), p);
    }

    [Fact]
    public void The_schema_is_the_database()
    {
        Assert.Equal("hotel", Guide.DefaultSchema(new ConnectionParts("h", 3306, "hotel", "u", "p", "none")));
        Assert.Equal("", Guide.DefaultSchema(null));
    }

    [Fact]
    public void The_read_only_login_can_only_select_and_the_name_is_quoted()
    {
        var sql = Guide.ReadOnlyRoleSql("my`db", "ignored");
        Assert.Contains("CREATE USER 'opspilot_reader'@'%'", sql);
        Assert.Contains("GRANT SELECT ON `my``db`.* TO 'opspilot_reader'@'%'", sql);
        Assert.DoesNotContain("ALL", sql);
    }

    [Fact]
    public void The_env_block_names_the_dialect_both_connection_strings_and_never_the_password()
    {
        var parts = new ConnectionParts("localhost", 3306, "hotel", "root", "hunter2", "required");
        var own = Guide.EnvBlock(parts, useReaderRole: false);
        Assert.Contains("DB_DIALECT=mysql", own);
        Assert.Contains("DATABASE_URL=mysql://root:<your password>@host.docker.internal:3306/hotel?ssl=true", own);
        Assert.Contains("GATEWAY_DB_CONNECTION=Server=host.docker.internal;Port=3306;Database=hotel;User ID=root;Password=<your password>;SslMode=Required", own);
        Assert.DoesNotContain("hunter2", own);
        var reader = Guide.EnvBlock(parts with { Host = "db.example.com", SslMode = "none" }, useReaderRole: true);
        Assert.Contains("mysql://opspilot_reader:<the password you chose for opspilot_reader>@db.example.com:3306/hotel", reader);
        Assert.Contains("SslMode=None", reader);
    }

    [Fact]
    public void Failures_are_described_by_kind_without_the_host_or_user()
    {
        var denied = Guide.Reason(MySqlErrors.Make(MySqlErrorCode.AccessDenied, "Access denied for user 'x'@'10.0.0.5'"), "h", 3306);
        Assert.Contains("user name or password", denied);
        Assert.DoesNotContain("10.0.0.5", denied);
        Assert.Contains("no database with that name", Guide.Reason(MySqlErrors.Make(MySqlErrorCode.UnknownDatabase, "Unknown database 'nope'"), "h", 3306));
        Assert.Contains("not allowed", Guide.Reason(MySqlErrors.Make(MySqlErrorCode.DatabaseAccessDenied, "denied"), "h", 3306));
        Assert.Contains("did not answer", Guide.Reason(new TimeoutException(), "db", 3306));
        var refused = MySqlErrors.Make("Unable to connect to any of the specified MySQL hosts.",
            new System.Net.Sockets.SocketException((int)System.Net.Sockets.SocketError.ConnectionRefused));
        Assert.Contains("Nothing is listening on db:3306", Guide.Reason(refused, "db", 3306));
        var unknown = MySqlErrors.Make("x", new System.Net.Sockets.SocketException((int)System.Net.Sockets.SocketError.HostNotFound));
        Assert.Contains("\"db\" could not be found", Guide.Reason(unknown, "db", 3306));
    }

    [Fact]
    public void The_fixes_point_at_the_mysql_settings_not_at_TARGET_DB()
    {
        Assert.Contains("DATABASE_URL", Guide.ConnectFix);
        Assert.Contains("GATEWAY_DB_CONNECTION", Guide.ConnectFix);
        Assert.Contains("DATABASE_URL", Guide.EngineConnectFix);
        Assert.Contains("database", Guide.NoTablesFix("hotel"));
    }
}

public class MySqlPrivilegeRuleTests
{
    [Fact]
    public void A_login_that_can_only_select_has_no_findings()
    {
        Assert.Empty(MySqlPrivilegeRules.Findings(
        [
            "GRANT USAGE ON *.* TO `reader`@`%`",
            "GRANT SELECT ON `hotel`.* TO `reader`@`%`",
            "GRANT SELECT (`Id`, `Name`), REFERENCES ON `hotel`.`Users` TO `reader`@`%`",
            "GRANT `analyst_ro`@`%` TO `reader`@`%`",
        ]));
    }

    [Fact]
    public void Everything_beyond_reading_is_named_in_plain_words()
    {
        var findings = MySqlPrivilegeRules.Findings(
        [
            "GRANT FILE, PROCESS, SHUTDOWN, CREATE USER, RELOAD, SUPER ON *.* TO `a`@`%` WITH GRANT OPTION",
            "GRANT ALL PRIVILEGES ON `hotel`.* TO `a`@`%`",
            "GRANT INSERT, UPDATE, DELETE, SELECT ON `other`.`Orders` TO `a`@`%`",
        ]);
        var text = string.Join(" | ", findings);
        Assert.Contains("FILE", text);
        Assert.Contains("PROCESS", text);
        Assert.Contains("shut the server down", text);
        Assert.Contains("create users", text);
        Assert.Contains("RELOAD", text);
        Assert.Contains("SUPER", text);
        Assert.Contains("GRANT OPTION", text);
        Assert.Contains("ALL PRIVILEGES on database hotel", text);
        Assert.Contains("write privileges on table Orders (INSERT, UPDATE, DELETE)", text);
    }

    [Fact]
    public void CREATE_USER_is_not_mistaken_for_CREATE_and_a_column_list_for_several_privileges()
    {
        Assert.Empty(MySqlPrivilegeRules.Findings(["GRANT SELECT (a, b, c) ON `d`.`t` TO `u`@`%`"]));
        var findings = MySqlPrivilegeRules.Findings(["GRANT CREATE USER ON *.* TO `u`@`%`"]);
        Assert.Single(findings);
        Assert.Contains("create users", findings[0]);
    }

    [Fact]
    public void A_write_on_every_database_says_so()
    {
        var findings = MySqlPrivilegeRules.Findings(["GRANT UPDATE, DROP ON *.* TO `u`@`%`"]);
        Assert.Equal("has write privileges on every database (UPDATE, DROP)", Assert.Single(findings));
    }
}

public class MySqlExecutorTests
{
    private static MySqlQueryExecutor Executor(string connectionString, int timeout = 5, int maxRows = 3) => new(
        new MySqlDataSourceBuilder(connectionString).Build(),
        Options.Create(new QueryExecutionOptions { StatementTimeoutSeconds = timeout, MaxRows = maxRows }),
        NullLogger<MySqlQueryExecutor>.Instance);

    [Fact]
    public async Task A_database_role_is_refused_not_silently_ignored()
    {
        var ex = await Assert.ThrowsAsync<PipelineException>(() =>
            Executor("Server=127.0.0.1;Port=1;Database=x;User ID=u;Password=p").ExecuteAsync("SELECT 1", "analyst"));
        Assert.Contains("does not use database roles", ex.Message);
        Assert.False(ex.CorrectableByModel);
        Assert.Equal(PipelineStage.SqlExecution, ex.Stage);
    }

    [Theory]
    [InlineData(1064)] [InlineData(1054)] [InlineData(1146)] [InlineData(1052)] [InlineData(1055)] [InlineData(1066)]
    [InlineData(1111)] [InlineData(1140)] [InlineData(1241)] [InlineData(1242)] [InlineData(1248)] [InlineData(1305)]
    [InlineData(1582)] [InlineData(1584)] [InlineData(1267)] [InlineData(1270)] [InlineData(1271)] [InlineData(1366)]
    [InlineData(1292)] [InlineData(1525)] [InlineData(1690)] [InlineData(3105)]
    public void A_mistake_the_model_can_fix_is_correctable_and_carries_the_databases_words(int number)
    {
        var kind = MySqlQueryExecutor.Classify(number, "Unknown column 'x' in 'field list'", 30);
        Assert.NotNull(kind);
        Assert.True(kind!.Correctable);
        Assert.Contains("Unknown column 'x'", kind.Message);
    }

    [Theory]
    [InlineData(3024, "time limit")]
    [InlineData(1969, "time limit")]
    [InlineData(1792, "read-only")]
    [InlineData(1142, "not allowed")]
    [InlineData(1143, "not allowed")]
    [InlineData(1044, "not allowed")]
    [InlineData(1370, "not allowed")]
    public void A_timeout_a_write_or_a_refused_privilege_is_a_final_answer(int number, string words)
    {
        var kind = MySqlQueryExecutor.Classify(number, "whatever the server said", 30);
        Assert.NotNull(kind);
        Assert.False(kind!.Correctable);
        Assert.Contains(words, kind.Message);
        Assert.DoesNotContain("whatever the server said", kind.Message);
    }

    [Theory]
    [InlineData(1045)] [InlineData(2003)] [InlineData(1040)] [InlineData(0)] [InlineData(1213)]
    public void Anything_else_is_a_real_failure_not_a_query_error(int number) =>
        Assert.Null(MySqlQueryExecutor.Classify(number, "x", 30));
}

public class MySqlDialectRegistrationTests
{
    [Theory]
    [InlineData("mysql")]
    [InlineData("MySQL")]
    [InlineData("mariadb")]
    public void MySQL_is_chosen_by_name(string name) => Assert.Equal("mysql", DatabaseDialects.Create(name).Name);

    [Fact]
    public void The_supported_list_names_all_three_and_the_error_for_an_unknown_one_lists_them()
    {
        Assert.Equal(["postgresql", "mysql", "sqlserver", "sqlite"], DatabaseDialects.Supported);
        var ex = Assert.Throws<InvalidOperationException>(() => DatabaseDialects.Create("oracle"));
        Assert.Contains("mysql", ex.Message);
    }

    [Fact]
    public void The_dialect_registers_every_service_the_gateway_needs_and_forces_the_safe_driver_settings()
    {
        var services = new ServiceCollection();
        new MySqlDialect().AddServices(services,
            "Server=127.0.0.1;Port=1;Database=x;User ID=u;Password=p;AllowUserVariables=true;AllowLoadLocalInfile=true;ConnectionReset=false");
        using var provider = services.BuildServiceProvider();
        Assert.IsType<MySqlSqlValidator>(provider.GetRequiredService<ISqlValidatorService>());
        Assert.IsType<MySqlPrivilegeProbe>(provider.GetRequiredService<IPrivilegeProbe>());
        Assert.IsType<MySqlSetupGuide>(provider.GetRequiredService<ISetupGuide>());
        Assert.IsType<MySqlDatabaseInspector>(provider.GetRequiredService<IDatabaseInspector>());
        var builder = new MySqlConnectionStringBuilder(provider.GetRequiredService<MySqlDataSource>().ConnectionString);
        Assert.False(builder.AllowUserVariables);
        Assert.False(builder.AllowLoadLocalInfile);
        Assert.True(builder.ConnectionReset);
    }
}

/// <summary>
/// Runs against a real MySQL 8 prepared with scripts/e2e/hotel_mysql.sql (database "hotel"). Set OPSPILOT_TEST_MYSQL to a
/// connection string for the SELECT-only reader and OPSPILOT_TEST_MYSQL_ADMIN for a login that can write; without them
/// these tests are skipped. Never point them at a real database.
/// </summary>
public sealed class MySqlFactAttribute : FactAttribute
{
    public MySqlFactAttribute()
    {
        if (string.IsNullOrEmpty(Environment.GetEnvironmentVariable("OPSPILOT_TEST_MYSQL")) ||
            string.IsNullOrEmpty(Environment.GetEnvironmentVariable("OPSPILOT_TEST_MYSQL_ADMIN")))
            Skip = "Set OPSPILOT_TEST_MYSQL and OPSPILOT_TEST_MYSQL_ADMIN to run the MySQL integration tests.";
    }
}

public class MySqlIntegrationTests
{
    private static string Reader => Environment.GetEnvironmentVariable("OPSPILOT_TEST_MYSQL")!;
    private static string Admin => Environment.GetEnvironmentVariable("OPSPILOT_TEST_MYSQL_ADMIN")!;

    private static MySqlQueryExecutor Executor(string connectionString, int timeout = 5) => new(
        new MySqlDataSourceBuilder(connectionString).Build(),
        Options.Create(new QueryExecutionOptions { StatementTimeoutSeconds = timeout, MaxRows = 3 }),
        NullLogger<MySqlQueryExecutor>.Instance);

    [MySqlFact]
    public async Task Writes_fail_even_for_a_login_that_may_write_because_the_transaction_is_read_only()
    {
        // The validator is bypassed on purpose. The statement matches no row, so even a broken guard changes nothing.
        var ex = await Assert.ThrowsAsync<PipelineException>(() =>
            Executor(Admin).ExecuteAsync("UPDATE `Rooms` SET `Type` = 'zz' WHERE `Number` = '__no_such_room__'"));
        Assert.Contains("read-only", ex.Message, StringComparison.OrdinalIgnoreCase);
        Assert.False(ex.CorrectableByModel);

        await using var connection = new MySqlConnection(Admin);
        Assert.Equal(0, await connection.ExecuteScalarAsync<int>("SELECT COUNT(*) FROM `Rooms` WHERE `Type` = 'zz'"));
        Assert.Equal(2, await connection.ExecuteScalarAsync<int>("SELECT COUNT(*) FROM `Rooms`"));
    }

    [MySqlFact]
    public async Task The_reader_cannot_write_either_and_the_data_is_unchanged()
    {
        await Assert.ThrowsAsync<PipelineException>(() =>
            Executor(Reader).ExecuteAsync("DELETE FROM `Rooms` WHERE `Number` = '__no_such_room__'"));
        await using var connection = new MySqlConnection(Admin);
        Assert.Equal(2, await connection.ExecuteScalarAsync<int>("SELECT COUNT(*) FROM `Rooms`"));
    }

    [MySqlFact]
    public async Task Rows_are_capped_and_the_result_says_so()
    {
        var result = await Executor(Reader).ExecuteAsync("SELECT * FROM `Bookings`");
        Assert.Equal(3, result.RowCount);
        Assert.True(result.Truncated);
        Assert.Contains("truncated", result.Message);
    }

    [MySqlFact]
    public async Task A_user_variable_does_not_run_even_if_the_validator_were_skipped()
    {
        // The driver is configured with AllowUserVariables=false only by the dialect; a bare data source in this test
        // is the default, so this proves the SQL is at least not silently accepted as text.
        var configured = new MySqlConnectionStringBuilder(Reader) { AllowUserVariables = false };
        await Assert.ThrowsAnyAsync<Exception>(() => Executor(configured.ConnectionString).ExecuteAsync("SELECT @x := 1"));
    }

    [MySqlFact]
    public async Task A_slow_query_hits_the_time_limit_and_the_message_is_final()
    {
        // (a plain cross join is counted without being walked; hashing every combination really is slow)
        var joined = string.Join(", ", Enumerable.Range(0, 12).Select(i => $"`Bookings` b{i}"));
        var slow = $"SELECT COUNT(*) FROM {joined} WHERE MD5(CONCAT(b0.`Id`, b1.`Id`, b2.`Id`, b3.`Id`, b4.`Id`, b11.`Id`)) LIKE 'zz%'";
        var ex = await Assert.ThrowsAsync<PipelineException>(() => Executor(Reader, timeout: 1).ExecuteAsync(slow));
        Assert.Contains("time limit", ex.Message);
        Assert.False(ex.CorrectableByModel);
    }

    [MySqlFact]
    public async Task A_misspelt_column_is_correctable_and_carries_the_databases_message()
    {
        var ex = await Assert.ThrowsAsync<PipelineException>(() => Executor(Reader).ExecuteAsync("SELECT `Nope` FROM `Bookings`"));
        Assert.True(ex.CorrectableByModel);
        Assert.Contains("Unknown column", ex.DatabaseMessage);
    }

    [MySqlFact]
    public async Task The_session_stays_usable_after_an_error()
    {
        var executor = Executor(Reader);
        await Assert.ThrowsAsync<PipelineException>(() => executor.ExecuteAsync("SELECT `Nope` FROM `Bookings`"));
        var result = await executor.ExecuteAsync("SELECT COUNT(*) AS n FROM `Users`");
        Assert.Equal(1, result.RowCount);
    }

    [MySqlFact]
    public async Task The_reader_has_no_findings_and_the_admin_is_flagged()
    {
        var reader = await new MySqlPrivilegeProbe(new MySqlDataSourceBuilder(Reader).Build()).ReadAsync(default);
        Assert.Equal("opspilot_reader", reader.UserName);
        Assert.Empty(reader.Findings);

        var admin = await new MySqlPrivilegeProbe(new MySqlDataSourceBuilder(Admin).Build()).ReadAsync(default);
        var text = string.Join(" | ", admin.Findings);
        Assert.Contains("ALL PRIVILEGES", text);
        Assert.Contains("FILE", text);
    }

    [MySqlFact]
    public async Task The_inspector_reads_the_configured_database_and_tests_a_pasted_one()
    {
        var guide = new MySqlSetupGuide();
        var source = new MySqlDataSourceBuilder(Reader).Build();
        var inspector = new MySqlDatabaseInspector(source, new MySqlPrivilegeProbe(source), guide);
        var configured = await inspector.InspectConfiguredAsync(default);
        Assert.True(configured.Reachable, configured.Error);
        Assert.Equal("hotel", configured.Database);
        Assert.Empty(configured.PrivilegeFindings);

        var builder = new MySqlConnectionStringBuilder(Reader);
        var parts = new ConnectionParts(builder.Server, (int)builder.Port, builder.Database, builder.UserID, builder.Password, "none");
        var tested = await inspector.TestAsync(parts, "hotel", default);
        Assert.True(tested.Reachable, tested.Error);
        Assert.Equal(3, tested.Tables);
        Assert.StartsWith("8.", tested.ServerVersion);

        var wrong = await inspector.TestAsync(parts with { Password = "nope" }, "hotel", default);
        Assert.False(wrong.Reachable);
        Assert.Contains("user name or password", wrong.Error);
        Assert.DoesNotContain("nope", wrong.Error);
    }

    [MySqlFact]
    public async Task The_health_check_is_healthy_against_a_live_server_and_unhealthy_without_one()
    {
        var healthy = await new MySqlConnectionHealthCheck(new MySqlDataSourceBuilder(Reader).Build())
            .CheckHealthAsync(new HealthCheckContext());
        Assert.Equal(HealthStatus.Healthy, healthy.Status);
        var down = await new MySqlConnectionHealthCheck(
                new MySqlDataSourceBuilder("Server=127.0.0.1;Port=1;Database=x;User ID=u;Password=p;ConnectionTimeout=2").Build())
            .CheckHealthAsync(new HealthCheckContext());
        Assert.Equal(HealthStatus.Unhealthy, down.Status);
        Assert.DoesNotContain("127.0.0.1", down.Description);
    }
}
