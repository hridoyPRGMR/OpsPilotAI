using System.Net.Sockets;
using Microsoft.Data.SqlClient;
using Microsoft.Extensions.DependencyInjection;
using Microsoft.Extensions.Diagnostics.HealthChecks;
using Microsoft.Extensions.Logging.Abstractions;
using Microsoft.Extensions.Options;
using OpsPilotAI.Common.Exceptions;
using OpsPilotAI.Features.Query.Models;
using OpsPilotAI.Features.Query.Services;
using OpsPilotAI.Features.Setup;
using OpsPilotAI.Infrastructure.Dialects;
using OpsPilotAI.Infrastructure.Dialects.SqlServer;
using OpsPilotAI.Infrastructure.Security;
using Xunit;

namespace OpsPilotAI.Tests;

/// <summary>The gateway's second reader of T-SQL text. It must agree with the engine's guard (ai-engine/tests/test_mssql_dialect.py).</summary>
public class SqlServerValidatorTests
{
    private static readonly SqlServerSqlValidator Validator = new();

    [Theory]
    [InlineData("SELECT [Name] FROM [dbo].[Users]")]
    [InlineData("SELECT count(*) FROM bookings;")]
    [InlineData("SELECT TOP (5) Name FROM Users ORDER BY Name")]
    [InlineData("WITH big AS (SELECT * FROM bookings WHERE total > 100) SELECT count(*) FROM big")]
    [InlineData("(SELECT name FROM users) UNION (SELECT number FROM rooms)")]
    [InlineData("SELECT name FROM users WHERE name = 'delete' OR name = N'drop table'")]
    [InlineData("SELECT 'a;b', 'x -- y', '/* z */', '@w' FROM users")]
    [InlineData("SELECT FORMAT(CheckIn, 'yyyy-MM'), ISNULL(Total, 0), GETDATE() FROM Bookings")]
    [InlineData("SELECT REPLACE(name, 'a', 'b'), SUBSTRING(name, 1, 2), LEN(name) FROM users")]
    [InlineData("SELECT [update], [table], [into], [exec] FROM [set]")]
    [InlineData("SELECT \"update\" FROM \"set\"")]
    [InlineData("SELECT name FROM users -- the names\n")]
    [InlineData("SELECT name FROM users /* plain comment */ WHERE id = 1")]
    [InlineData("SELECT name FROM users u WITH (NOLOCK) WHERE u.id = 1")]
    [InlineData("SELECT * FROM users ORDER BY id OFFSET 10 ROWS FETCH NEXT 5 ROWS ONLY")]
    [InlineData("SELECT JSON_VALUE(j, '$.a'), value FROM t CROSS APPLY OPENJSON(t.j)")]
    [InlineData("SELECT value FROM STRING_SPLIT('a,b', ',')")]
    [InlineData("SELECT id, name FROM users FOR JSON PATH")]
    [InlineData("SELECT Total FROM Bookings WHERE CheckIn > DATEADD(day, -30, GETDATE())")]
    public void Ordinary_reads_pass(string sql) => Assert.True(Validator.Validate(sql).IsValid, sql);

    [Theory]
    [InlineData("")]
    [InlineData("   ")]
    [InlineData(";")]
    [InlineData("DELETE FROM users")]
    [InlineData("INSERT INTO users (id) VALUES (1)")]
    [InlineData("UPDATE users SET name = 'x'")]
    [InlineData("MERGE users USING x ON 1=1 WHEN MATCHED THEN DELETE;")]
    [InlineData("DROP TABLE users")]
    [InlineData("TRUNCATE TABLE users")]
    [InlineData("SELECT 1; DROP TABLE users")]
    [InlineData("SELECT 1; SELECT 2")]
    [InlineData("EXEC sp_who")]
    [InlineData("EXECUTE ('select 1')")]
    [InlineData("EXEC xp_cmdshell 'dir'")]
    [InlineData("DECLARE @a int = 1")]
    [InlineData("SET NOCOUNT OFF")]
    [InlineData("USE master")]
    [InlineData("WAITFOR DELAY '00:00:30'")]
    [InlineData("BACKUP DATABASE hotel TO DISK = 'x'")]
    [InlineData("DBCC CHECKDB")]
    [InlineData("BEGIN TRANSACTION")]
    [InlineData("COMMIT")]
    [InlineData("PRINT 1")]
    [InlineData("SELECT * INTO copy FROM users")]
    [InlineData("SELECT name FROM users GRANT SELECT ON users TO public")]
    [InlineData("SELECT @@VERSION")]
    [InlineData("SELECT @@ROWCOUNT")]
    [InlineData("SELECT @x = 1")]
    [InlineData("SELECT * FROM #temp")]
    [InlineData("SELECT * FROM users WITH (UPDLOCK)")]
    [InlineData("SELECT * FROM users WITH (XLOCK, ROWLOCK)")]
    [InlineData("SELECT NEXT VALUE FOR dbo.Seq")]
    [InlineData("SHOW TABLES")]
    [InlineData("EXPLAIN SELECT 1")]
    public void Anything_that_is_not_one_plain_read_is_refused(string sql) => Assert.False(Validator.Validate(sql).IsValid, sql);

    [Theory]
    [InlineData("SELECT name FROM users DELETE FROM users")]
    [InlineData("SELECT 1 UPDATE users SET name = 'x'")]
    [InlineData("SELECT 1 INSERT INTO users (id) VALUES (1)")]
    [InlineData("SELECT 1 DROP TABLE users")]
    [InlineData("SELECT 1 EXEC sp_who")]
    [InlineData("SELECT 1 DECLARE a int")]
    public void A_second_statement_needs_no_separator_in_T_SQL_so_the_keywords_are_refused_anywhere(string sql)
    {
        var (valid, message) = Validator.Validate(sql);
        Assert.False(valid, sql);
        Assert.Contains("forbidden keyword", message);
    }

    [Fact]
    public void Nested_and_unclosed_comments_are_refused()
    {
        // T-SQL nests comments: a scanner that does not would think the code resumes after the first */.
        Assert.False(Validator.Validate("SELECT 1 /* a /* b */ ; DROP TABLE users */").IsValid);
        Assert.False(Validator.Validate("SELECT 1 /* a /* b */ c */").IsValid);
        Assert.False(Validator.Validate("SELECT 1 /* never closed").IsValid);
        Assert.True(Validator.Validate("SELECT 1 /* a -- b */ FROM users").IsValid);
    }

    [Fact]
    public void A_double_dash_is_always_a_comment_and_what_it_hides_stays_hidden()
    {
        Assert.True(Validator.Validate("SELECT 5 --; DROP TABLE users\n").IsValid);
        Assert.False(Validator.Validate("SELECT 5 --x\n; DROP TABLE users").IsValid);
    }

    [Fact]
    public void There_is_no_backslash_escape_so_a_backslash_before_a_quote_does_not_hide_it()
    {
        // In T-SQL '\' is a complete string: what follows is real code.
        Assert.False(Validator.Validate(@"SELECT '\'; DROP TABLE users; --'").IsValid);
        // doubled quotes escape
        Assert.True(Validator.Validate("SELECT 'it''s; DROP' FROM users").IsValid);
    }

    [Fact]
    public void Bracket_names_hide_their_content_but_not_a_function_call_through_them()
    {
        Assert.True(Validator.Validate("SELECT 1 AS [a;b], 2 AS [/*], 3 AS [--x], 4 AS [a]]b]").IsValid);
        Assert.False(Validator.Validate("SELECT [openrowset]('x', 'y', 'z')").IsValid);
        Assert.False(Validator.Validate("SELECT [dbo].[xp_cmdshell] ('dir')").IsValid);
    }

    [Theory]
    [InlineData("SELECT * FROM sys.sql_logins")]
    [InlineData("SELECT * FROM [sys].[objects]")]
    [InlineData("SELECT * FROM SYS.databases")]
    [InlineData("SELECT * FROM INFORMATION_SCHEMA.TABLES")]
    [InlineData("SELECT * FROM sysobjects")]
    [InlineData("SELECT * FROM syslogins")]
    [InlineData("SELECT * FROM master.dbo.sysdatabases")]
    [InlineData("SELECT * FROM master..sysdatabases")]
    [InlineData("SELECT * FROM msdb.dbo.backupset")]
    [InlineData("SELECT * FROM tempdb.dbo.t")]
    [InlineData("SELECT * FROM other.dbo.Users")]
    [InlineData("SELECT * FROM linked.hotel.dbo.Users")]
    [InlineData("SELECT * FROM hotel..Users")]
    public void The_system_catalog_other_databases_and_linked_servers_are_not_reachable(string sql) =>
        Assert.False(Validator.Validate(sql).IsValid, sql);

    [Theory]
    [InlineData("SELECT * FROM dbo.Users")]
    [InlineData("SELECT u.Name FROM dbo.Users u JOIN [dbo].[Bookings] b ON b.UserId = u.Id")]
    [InlineData("SELECT \"Users\".\"Name\" FROM \"dbo\".\"Users\"")]
    [InlineData("SELECT 'sys.objects', 'master.dbo.x' FROM Users")]
    public void Ordinary_two_part_names_and_text_that_merely_looks_like_one_pass(string sql) =>
        Assert.True(Validator.Validate(sql).IsValid, sql);

    [Theory]
    [InlineData("openrowset('SQLNCLI', 'x', 'select 1')")]
    [InlineData("OPENROWSET(BULK 'C:\\x.txt', SINGLE_CLOB)")]
    [InlineData("opendatasource('SQLNCLI', 'x')")]
    [InlineData("openquery(linked, 'select 1')")]
    [InlineData("openxml(1, '/a')")]
    [InlineData("suser_sname()")]
    [InlineData("SUSER_NAME()")]
    [InlineData("host_name()")]
    [InlineData("app_name ()")]
    [InlineData("db_name()")]
    [InlineData("user_name()")]
    [InlineData("original_login()")]
    [InlineData("serverproperty('MachineName')")]
    [InlineData("is_srvrolemember('sysadmin')")]
    [InlineData("has_perms_by_name(null, null, 'x')")]
    [InlineData("scope_identity()")]
    [InlineData("object_name(1)")]
    [InlineData("xact_state()")]
    [InlineData("error_message()")]
    [InlineData("newsequentialid()")]
    [InlineData("sys.fn_get_audit_file('x', null, null)")]
    [InlineData("fn_my_permissions(null, 'server')")]
    [InlineData("sys.dm_exec_sessions")]
    [InlineData("dbo.sp_helpdb()")]
    [InlineData("current_user")]
    [InlineData("system_user")]
    [InlineData("session_user")]
    [InlineData("user")]
    public void A_dangerous_function_is_refused_wherever_it_hides(string call)
    {
        Assert.False(Validator.Validate($"SELECT {call}").IsValid, call);
        Assert.False(Validator.Validate($"SELECT 1 FROM Users WHERE id = {call}").IsValid, call);
        Assert.False(Validator.Validate($"SELECT * FROM (SELECT {call} AS x) q").IsValid, call);
    }

    [Theory]
    [InlineData("SELECT Users.Name FROM Users")]
    [InlineData("SELECT UserName, Users FROM Accounts")]
    [InlineData("SELECT * FROM Users WHERE db_nameplate = 'x'")]
    public void Names_that_only_start_like_a_denied_one_pass(string sql) => Assert.True(Validator.Validate(sql).IsValid, sql);

    [Theory]
    [InlineData("SELECT Name FROM Users", "SELECT TOP (50) Name FROM Users;")]
    [InlineData("SELECT Name FROM Users;", "SELECT TOP (50) Name FROM Users;")]
    [InlineData("select name from users", "select TOP (50) name from users;")]
    [InlineData("SELECT DISTINCT Status FROM Bookings", "SELECT DISTINCT TOP (50) Status FROM Bookings;")]
    [InlineData("SELECT ALL Status FROM Bookings", "SELECT ALL TOP (50) Status FROM Bookings;")]
    [InlineData("WITH c AS (SELECT Id FROM Users) SELECT Id FROM c", "WITH c AS (SELECT Id FROM Users) SELECT TOP (50) Id FROM c;")]
    [InlineData("WITH c AS (SELECT TOP (3) Id FROM Users) SELECT Id FROM c", "WITH c AS (SELECT TOP (3) Id FROM Users) SELECT TOP (50) Id FROM c;")]
    [InlineData("SELECT TOP (5) Name FROM Users", "SELECT TOP (5) Name FROM Users;")]
    [InlineData("SELECT TOP 5 Name FROM Users", "SELECT TOP 5 Name FROM Users;")]
    [InlineData("SELECT Name FROM Users ORDER BY Name OFFSET 0 ROWS FETCH NEXT 5 ROWS ONLY", "SELECT Name FROM Users ORDER BY Name OFFSET 0 ROWS FETCH NEXT 5 ROWS ONLY;")]
    [InlineData("SELECT Id FROM Users UNION SELECT Id FROM Rooms", "SELECT Id FROM Users UNION SELECT Id FROM Rooms;")]
    [InlineData("SELECT 'TOP' AS t, Name FROM Users", "SELECT TOP (50) 'TOP' AS t, Name FROM Users;")]
    [InlineData("SELECT (SELECT TOP (1) Id FROM Rooms) AS r FROM Users", "SELECT TOP (50) (SELECT TOP (1) Id FROM Rooms) AS r FROM Users;")]
    public void A_row_cap_goes_after_the_main_SELECT_unless_the_query_has_a_limit_of_its_own(string sql, string expected) =>
        Assert.Equal(expected, Validator.EnsureLimit(sql, 50));

    [Fact]
    public void A_keyword_inside_a_comment_does_not_count_as_a_limit()
    {
        var capped = Validator.EnsureLimit("SELECT /* TOP */ Name FROM Users -- OFFSET", 50);
        Assert.StartsWith("SELECT TOP (50) /* TOP */ Name FROM Users", capped);
    }
}

public class SqlServerSetupGuideTests
{
    private static readonly SqlServerSetupGuide Guide = new();

    [Theory]
    [InlineData("mssql://ana:s3cret%21@db.example.com:1444/hotel", "db.example.com", 1444, "hotel", "ana", "s3cret!", "required")]
    [InlineData("sqlserver://ana@db.example.com/hotel", "db.example.com", 1433, "hotel", "ana", "", "required")]
    [InlineData("mssql://ana:pw@db.example.com/hotel?encrypt=false", "db.example.com", 1433, "hotel", "ana", "pw", "none")]
    [InlineData("mssql+pymssql://ana:pw@db.example.com/hotel?encrypt=true", "db.example.com", 1433, "hotel", "ana", "pw", "required")]
    [InlineData("Server=db.example.com,1444;Database=hotel;User Id=ana;Password=s3cret!;Encrypt=True", "db.example.com", 1444, "hotel", "ana", "s3cret!", "required")]
    [InlineData("Server=tcp:db.example.com,1444;Initial Catalog=hotel;UID=ana;PWD=pw;Encrypt=False", "db.example.com", 1444, "hotel", "ana", "pw", "none")]
    [InlineData("Data Source=db.example.com;Initial Catalog=hotel;User ID=ana;Password=pw;Encrypt=True;TrustServerCertificate=True", "db.example.com", 1433, "hotel", "ana", "pw", "trust")]
    [InlineData("host=db.example.com;port=1500;dbname=hotel;username=ana;password=pw", "db.example.com", 1500, "hotel", "ana", "pw", "required")]
    [InlineData("Server=db.example.com:1444;Database=hotel;User Id=ana;Password=pw", "db.example.com", 1444, "hotel", "ana", "pw", "required")]
    public void Every_usual_connection_string_shape_is_understood(string input, string host, int port, string db, string user, string password, string ssl)
    {
        Assert.True(Guide.TryParse(input, out var p, out var error), error);
        Assert.Equal(new ConnectionParts(host, port, db, user, password, ssl), p);
    }

    [Theory]
    [InlineData("")]
    [InlineData("hello")]
    [InlineData("Server=a;Database=b")]
    [InlineData("Server=a;Database=b;Integrated Security=True")]
    [InlineData("Server=a;User Id=u;Database=b;Port=99999")]
    [InlineData("Server=a,99999;User Id=u;Database=b")]
    [InlineData("Server=a\\SQLEXPRESS;User Id=u;Database=b")]
    [InlineData("Server=a;User Id=u;Database=b\nServer=evil")]
    public void Anything_else_is_refused_with_a_reason(string input)
    {
        Assert.False(Guide.TryParse(input, out _, out var error));
        Assert.NotEmpty(error);
    }

    [Fact]
    public void A_named_instance_is_refused_with_the_way_out()
    {
        Assert.False(Guide.TryParse("Server=a\\SQLEXPRESS;User Id=u;Database=b", out _, out var error));
        Assert.Contains("host,port", error);
    }

    [Fact]
    public void Only_six_things_are_taken_from_the_pasted_text()
    {
        Assert.True(Guide.TryParse(
            "Server=db,1433;Database=hotel;User Id=ana;Password=pw;AttachDbFilename=C:\\x.mdf;Failover Partner=evil;MultipleActiveResultSets=True;Connect Timeout=999;Initial File Name=x",
            out var p, out _));
        Assert.Equal(new ConnectionParts("db", 1433, "hotel", "ana", "pw", "required"), p);
    }

    [Fact]
    public void The_schema_is_dbo_and_the_reader_role_is_named()
    {
        Assert.Equal("dbo", Guide.DefaultSchema(null));
        Assert.Equal("dbo", Guide.DefaultSchema(new ConnectionParts("h", 1433, "hotel", "u", "p", "required")));
        Assert.Equal("opspilot_reader", Guide.ReaderRole);
        Assert.True(Guide.HasLogins);
    }

    [Fact]
    public void The_read_only_login_sql_names_the_database_and_never_contains_a_real_password()
    {
        var sql = Guide.ReadOnlyRoleSql("ho]tel", "dbo");
        Assert.Contains("CREATE LOGIN opspilot_reader", sql);
        Assert.Contains("USE [ho]]tel];", sql);
        Assert.Contains("db_datareader", sql);
        Assert.Contains("<choose a password>", sql);
        Assert.DoesNotContain("db_owner", sql);
    }

    [Fact]
    public void The_env_block_writes_both_connection_strings_and_never_the_password()
    {
        var block = Guide.EnvBlock(new ConnectionParts("localhost", 1433, "hotel", "ana", "s3cret!", "trust"), useReaderRole: true);
        Assert.Contains("DB_DIALECT=sqlserver", block);
        Assert.Contains("DATABASE_URL=mssql://opspilot_reader:<the password you chose for opspilot_reader>@host.docker.internal:1433/hotel?encrypt=true", block);
        Assert.Contains("GATEWAY_DB_CONNECTION=Server=host.docker.internal,1433;Database=hotel;User Id=opspilot_reader;", block);
        Assert.Contains("Encrypt=True;TrustServerCertificate=True", block);
        Assert.DoesNotContain("s3cret", block);

        var plain = Guide.EnvBlock(new ConnectionParts("db.example.com", 1433, "hotel", "ana", "pw", "none"), useReaderRole: false);
        Assert.Contains("mssql://ana:<your password>@db.example.com:1433/hotel", plain);
        Assert.Contains("Encrypt=False", plain);
    }

    [Fact]
    public void A_failure_is_described_by_its_kind_and_never_with_the_drivers_own_words()
    {
        Assert.Contains("did not answer", Guide.Reason(new OperationCanceledException(), "db", 1433));
        Assert.Contains("Nothing is listening on db:1433",
            Guide.Reason(new InvalidOperationException("x", new SocketException((int)SocketError.ConnectionRefused)), "db", 1433));
        Assert.Contains("could not be found",
            Guide.Reason(new InvalidOperationException("x", new SocketException((int)SocketError.HostNotFound)), "db", 1433));
        Assert.Contains("encryption", Guide.Reason(new InvalidOperationException("The certificate chain was issued by an authority that is not trusted."), "db", 1433));
        var other = Guide.Reason(new InvalidOperationException("login failed for user 'secret-user' on 10.1.2.3"), "db", 1433);
        Assert.DoesNotContain("secret-user", other);
        Assert.DoesNotContain("10.1.2.3", other);
    }
}

public class SqlServerPrivilegeRulesTests
{
    private static IReadOnlyList<string> Findings(string[]? serverRoles = null, string[]? databaseRoles = null, string[]? permissions = null) =>
        SqlServerPrivilegeRules.Findings(new SqlServerPrivilegeFacts(
            new HashSet<string>(serverRoles ?? []), new HashSet<string>(databaseRoles ?? []), new HashSet<string>(permissions ?? [])));

    [Fact]
    public void A_plain_reader_has_no_findings() => Assert.Empty(Findings(databaseRoles: []));

    [Fact]
    public void A_sysadmin_is_one_clear_line_not_a_list_of_everything_it_implies()
    {
        var findings = Findings(serverRoles: ["sysadmin"], databaseRoles: ["db_owner"], permissions: ["INSERT", "UPDATE", "DELETE", "CONTROL", "CONTROL SERVER"]);
        Assert.Single(findings.Where(f => f.Contains("sysadmin")));
        Assert.DoesNotContain(findings, f => f.Contains("CONTROL SERVER"));
        Assert.DoesNotContain(findings, f => f.Contains("change rows"));
    }

    [Fact]
    public void A_database_owner_is_flagged_once()
    {
        var findings = Findings(databaseRoles: ["db_owner"], permissions: ["INSERT", "UPDATE", "DELETE", "ALTER", "CONTROL"]);
        Assert.Equal(["owns the database (db_owner)"], findings);
    }

    [Fact]
    public void A_writer_is_flagged()
    {
        Assert.Contains("can write to every table (db_datawriter)", Findings(databaseRoles: ["db_datawriter"]));
        Assert.Contains("can change rows (INSERT, DELETE)", Findings(permissions: ["INSERT", "DELETE"]));
    }

    [Fact]
    public void Structure_security_and_backup_rights_are_flagged()
    {
        var text = string.Join(" | ", Findings(databaseRoles: ["db_ddladmin", "db_securityadmin", "db_accessadmin", "db_backupoperator"], permissions: ["EXECUTE"]));
        Assert.Contains("structure", text);
        Assert.Contains("db_securityadmin", text);
        Assert.Contains("db_accessadmin", text);
        Assert.Contains("back up", text);
        Assert.Contains("stored procedures", text);
    }

    [Fact]
    public void Server_level_rights_are_flagged_without_being_a_sysadmin()
    {
        var text = string.Join(" | ", Findings(serverRoles: ["bulkadmin", "dbcreator"], permissions: ["VIEW SERVER STATE", "ALTER ANY LOGIN"]));
        Assert.Contains("bulkadmin", text);
        Assert.Contains("dbcreator", text);
        Assert.Contains("VIEW SERVER STATE", text);
        Assert.Contains("ALTER ANY LOGIN", text);
    }

    [Fact]
    public void The_remedy_says_why_a_read_only_login_matters_here() =>
        Assert.Contains("no read-only transaction", SqlServerPrivilegeRules.RemedyText);
}

public class SqlServerExecutorTests
{
    private static SqlServerQueryExecutor Executor(string connectionString, int timeout = 5, int maxRows = 3) => new(
        new SqlServerConnections(connectionString),
        Options.Create(new QueryExecutionOptions { StatementTimeoutSeconds = timeout, MaxRows = maxRows }),
        NullLogger<SqlServerQueryExecutor>.Instance);

    [Fact]
    public async Task A_database_role_is_refused_not_silently_ignored()
    {
        var ex = await Assert.ThrowsAsync<PipelineException>(() =>
            Executor("Server=127.0.0.1,1;Database=x;User Id=u;Password=p").ExecuteAsync("SELECT 1", "analyst"));
        Assert.Contains("does not use database roles", ex.Message);
        Assert.False(ex.CorrectableByModel);
        Assert.Equal(PipelineStage.SqlExecution, ex.Stage);
    }

    [Theory]
    [InlineData(102)] [InlineData(105)] [InlineData(156)] [InlineData(174)] [InlineData(195)] [InlineData(207)] [InlineData(208)]
    [InlineData(209)] [InlineData(245)] [InlineData(241)] [InlineData(242)] [InlineData(4104)] [InlineData(8114)] [InlineData(8115)]
    [InlineData(8120)] [InlineData(8121)] [InlineData(8134)] [InlineData(1033)]
    public void A_mistake_the_model_can_fix_is_correctable_and_carries_the_databases_words(int number)
    {
        var kind = SqlServerQueryExecutor.Classify(number, "Invalid column name 'x'.", 30);
        Assert.NotNull(kind);
        Assert.True(kind!.Correctable);
        Assert.Contains("Invalid column name 'x'", kind.Message);
    }

    [Theory]
    [InlineData(-2, "time limit")]
    [InlineData(1222, "time limit")]
    [InlineData(229, "not allowed")]
    [InlineData(230, "not allowed")]
    [InlineData(262, "not allowed")]
    [InlineData(297, "not allowed")]
    [InlineData(300, "not allowed")]
    public void A_timeout_or_a_refused_privilege_is_a_final_answer(int number, string words)
    {
        var kind = SqlServerQueryExecutor.Classify(number, "whatever the server said", 30);
        Assert.NotNull(kind);
        Assert.False(kind!.Correctable);
        Assert.Contains(words, kind.Message);
        Assert.DoesNotContain("whatever the server said", kind.Message);
    }

    [Theory]
    [InlineData(18456)] [InlineData(53)] [InlineData(1205)] [InlineData(0)] [InlineData(4060)]
    public void Anything_else_is_a_real_failure_not_a_query_error(int number) =>
        Assert.Null(SqlServerQueryExecutor.Classify(number, "x", 30));

    [Fact]
    public void The_session_options_are_the_ones_the_engine_pins()
    {
        Assert.Contains("SET QUOTED_IDENTIFIER ON", SqlServerQueryExecutor.SessionSetup);
        Assert.Contains("SET LOCK_TIMEOUT 5000", SqlServerQueryExecutor.SessionSetup);
        Assert.Contains("SET LANGUAGE us_english", SqlServerQueryExecutor.SessionSetup);
    }
}

public class SqlServerDialectRegistrationTests
{
    [Theory]
    [InlineData("sqlserver")]
    [InlineData("SQLServer")]
    [InlineData("mssql")]
    [InlineData("sql_server")]
    public void SQL_Server_is_chosen_by_name(string name) => Assert.Equal("sqlserver", DatabaseDialects.Create(name).Name);

    [Fact]
    public void The_error_for_an_unknown_dialect_lists_SQL_Server()
    {
        var ex = Assert.Throws<InvalidOperationException>(() => DatabaseDialects.Create("oracle"));
        Assert.Contains("sqlserver", ex.Message);
    }

    [Fact]
    public void The_dialect_registers_every_service_the_gateway_needs_and_forces_the_safe_driver_settings()
    {
        var services = new ServiceCollection();
        new SqlServerDialect().AddServices(services,
            "Server=127.0.0.1,1;Database=x;User Id=u;Password=p;MultipleActiveResultSets=True;Enlist=True;Persist Security Info=True");
        using var provider = services.BuildServiceProvider();
        Assert.IsType<SqlServerSqlValidator>(provider.GetRequiredService<ISqlValidatorService>());
        Assert.IsType<SqlServerPrivilegeProbe>(provider.GetRequiredService<IPrivilegeProbe>());
        Assert.IsType<SqlServerSetupGuide>(provider.GetRequiredService<ISetupGuide>());
        Assert.IsType<SqlServerDatabaseInspector>(provider.GetRequiredService<IDatabaseInspector>());
        var builder = new SqlConnectionStringBuilder(provider.GetRequiredService<SqlServerConnections>().ConnectionString);
        Assert.False(builder.MultipleActiveResultSets);
        Assert.False(builder.Enlist);
        Assert.False(builder.PersistSecurityInfo);
    }
}

/// <summary>
/// Runs against a real SQL Server 2022 prepared with scripts/e2e/hotel_mssql.sql (database "hotel"). Set OPSPILOT_TEST_MSSQL to a
/// connection string for the db_datareader login and OPSPILOT_TEST_MSSQL_ADMIN for a login that can write (db_owner); without them
/// these tests are skipped. Never point them at a real database.
/// </summary>
public sealed class SqlServerFactAttribute : FactAttribute
{
    public SqlServerFactAttribute()
    {
        if (string.IsNullOrEmpty(Environment.GetEnvironmentVariable("OPSPILOT_TEST_MSSQL")) ||
            string.IsNullOrEmpty(Environment.GetEnvironmentVariable("OPSPILOT_TEST_MSSQL_ADMIN")))
            Skip = "Set OPSPILOT_TEST_MSSQL and OPSPILOT_TEST_MSSQL_ADMIN to run the SQL Server integration tests.";
    }
}

public class SqlServerIntegrationTests
{
    private static string Reader => Environment.GetEnvironmentVariable("OPSPILOT_TEST_MSSQL")!;
    private static string Admin => Environment.GetEnvironmentVariable("OPSPILOT_TEST_MSSQL_ADMIN")!;

    private static SqlServerQueryExecutor Executor(string connectionString, int timeout = 5) => new(
        new SqlServerConnections(connectionString),
        Options.Create(new QueryExecutionOptions { StatementTimeoutSeconds = timeout, MaxRows = 3 }),
        NullLogger<SqlServerQueryExecutor>.Instance);

    private static async Task<T?> ScalarAsync<T>(string connectionString, string sql)
    {
        await using var connection = new SqlConnection(connectionString);
        await connection.OpenAsync();
        await using var command = connection.CreateCommand();
        command.CommandText = sql;
        var value = await command.ExecuteScalarAsync();
        return value is null or DBNull ? default : (T)Convert.ChangeType(value, typeof(T));
    }

    private static async Task RunAsync(string connectionString, string sql)
    {
        await using var connection = new SqlConnection(connectionString);
        await connection.OpenAsync();
        await using var command = connection.CreateCommand();
        command.CommandText = sql;
        await command.ExecuteNonQueryAsync();
    }

    [SqlServerFact]
    public async Task The_reader_cannot_write_and_the_data_is_unchanged()
    {
        var ex = await Assert.ThrowsAsync<PipelineException>(() =>
            Executor(Reader).ExecuteAsync("DELETE FROM [dbo].[Rooms] WHERE [Number] = '__no_such_room__'"));
        Assert.Contains("not allowed", ex.Message);
        Assert.False(ex.CorrectableByModel);
        Assert.Equal(2, await ScalarAsync<int>(Admin, "SELECT COUNT(*) FROM [dbo].[Rooms]"));
    }

    [SqlServerFact]
    public async Task Whatever_a_write_does_is_rolled_back_even_for_a_login_that_may_write()
    {
        // SQL Server has no READ ONLY transaction: this is the safety net. The validators are bypassed on purpose, and the
        // table is a scratch one made here, so nothing real is at risk.
        await RunAsync(Admin, "IF OBJECT_ID('dbo.fork_scratch') IS NOT NULL DROP TABLE dbo.fork_scratch; CREATE TABLE dbo.fork_scratch (n int); INSERT INTO dbo.fork_scratch VALUES (1);");
        try
        {
            var result = await Executor(Admin).ExecuteAsync("INSERT INTO dbo.fork_scratch VALUES (2); UPDATE dbo.fork_scratch SET n = 99; SELECT n FROM dbo.fork_scratch");
            Assert.True(result.Success);
            Assert.Equal(1, await ScalarAsync<int>(Admin, "SELECT COUNT(*) FROM dbo.fork_scratch"));
            Assert.Equal(1, await ScalarAsync<int>(Admin, "SELECT n FROM dbo.fork_scratch"));
        }
        finally
        {
            await RunAsync(Admin, "IF OBJECT_ID('dbo.fork_scratch') IS NOT NULL DROP TABLE dbo.fork_scratch;");
        }
    }

    [SqlServerFact]
    public async Task Rows_are_capped_and_the_result_says_so()
    {
        var result = await Executor(Reader).ExecuteAsync("SELECT * FROM [dbo].[Bookings]");
        Assert.Equal(3, result.RowCount);
        Assert.True(result.Truncated);
        Assert.Contains("truncated", result.Message);
        Assert.All(result.Rows, row => Assert.IsAssignableFrom<IDictionary<string, object?>>(row));
    }

    [SqlServerFact]
    public async Task A_row_cap_from_EnsureLimit_returns_the_rows_and_values_keep_their_types()
    {
        var sql = new SqlServerSqlValidator().EnsureLimit("SELECT [Name], [Email], [Phone] FROM [dbo].[Users] ORDER BY [Name]", 2);
        var result = await Executor(Reader).ExecuteAsync(sql);
        Assert.Equal(2, result.RowCount);
        Assert.False(result.Truncated);
        var first = (IDictionary<string, object?>)result.Rows[0];
        Assert.Equal("Ana", first["Name"]);
        Assert.Equal(["Name", "Email", "Phone"], first.Keys);

        var typed = await Executor(Reader).ExecuteAsync("SELECT TOP (1) [Id], [CheckIn], [Total] FROM [dbo].[Bookings]");
        var row = (IDictionary<string, object?>)typed.Rows[0];
        Assert.IsType<Guid>(row["Id"]);
        Assert.IsType<DateTime>(row["CheckIn"]);
        Assert.IsType<decimal>(row["Total"]);
    }

    [SqlServerFact]
    public async Task A_column_without_a_name_or_with_a_repeated_one_still_gets_a_unique_key()
    {
        var result = await Executor(Reader).ExecuteAsync("SELECT COUNT(*), COUNT(*), 1 AS n, 2 AS n FROM [dbo].[Users]");
        var row = (IDictionary<string, object?>)result.Rows[0];
        Assert.Equal(4, row.Count);
        Assert.Equal(3, Convert.ToInt32(row["Column1"]));
    }

    [SqlServerFact]
    public async Task A_slow_query_hits_the_time_limit_and_the_message_is_final()
    {
        var ex = await Assert.ThrowsAsync<PipelineException>(() =>
            Executor(Reader, timeout: 1).ExecuteAsync("SELECT COUNT_BIG(*) FROM sys.all_objects a CROSS JOIN sys.all_objects b CROSS JOIN sys.all_objects c CROSS JOIN sys.all_objects d"));
        Assert.Contains("time limit", ex.Message);
        Assert.False(ex.CorrectableByModel);
    }

    [SqlServerFact]
    public async Task A_misspelt_column_is_correctable_and_carries_the_databases_message()
    {
        var ex = await Assert.ThrowsAsync<PipelineException>(() => Executor(Reader).ExecuteAsync("SELECT [Nope] FROM [dbo].[Bookings]"));
        Assert.True(ex.CorrectableByModel);
        Assert.Contains("Invalid column name", ex.DatabaseMessage);
    }

    [SqlServerFact]
    public async Task The_session_stays_usable_after_an_error_and_after_a_cancelled_read()
    {
        var executor = Executor(Reader);
        await Assert.ThrowsAsync<PipelineException>(() => executor.ExecuteAsync("SELECT [Nope] FROM [dbo].[Bookings]"));
        await executor.ExecuteAsync("SELECT * FROM [dbo].[Bookings]");   // truncated: the command is cancelled
        var result = await executor.ExecuteAsync("SELECT COUNT(*) AS n FROM [dbo].[Users]");
        Assert.Equal(1, result.RowCount);
    }

    [SqlServerFact]
    public async Task The_reader_has_no_findings_and_the_admin_is_flagged()
    {
        var reader = await SqlServerPrivilegeProbe.ReadAsync(new SqlServerConnections(Reader), default);
        Assert.Equal("opspilot_reader", reader.UserName);
        Assert.Empty(reader.Findings);

        var admin = await SqlServerPrivilegeProbe.ReadAsync(new SqlServerConnections(Admin), default);
        var text = string.Join(" | ", admin.Findings);
        Assert.Contains("db_owner", text);
    }

    [SqlServerFact]
    public async Task The_inspector_reads_the_configured_database_and_tests_a_pasted_one()
    {
        var guide = new SqlServerSetupGuide();
        var inspector = new SqlServerDatabaseInspector(new SqlServerConnections(Reader), guide);
        var configured = await inspector.InspectConfiguredAsync(default);
        Assert.True(configured.Reachable, configured.Error);
        Assert.Equal("hotel", configured.Database);
        Assert.Empty(configured.PrivilegeFindings);

        var builder = new SqlConnectionStringBuilder(Reader);
        Assert.True(guide.TryParse(Reader, out var parts, out var parseError), parseError);
        var tested = await inspector.TestAsync(parts, "dbo", default);
        Assert.True(tested.Reachable, tested.Error);
        Assert.Equal(3, tested.Tables);
        Assert.StartsWith("SQL Server 16.", tested.ServerVersion);
        Assert.Equal(builder.UserID, tested.User);

        var wrong = await inspector.TestAsync(parts with { Password = "nope" }, "dbo", default);
        Assert.False(wrong.Reachable);
        Assert.Contains("user name or password", wrong.Error);
        Assert.DoesNotContain("nope", wrong.Error);
    }

    [SqlServerFact]
    public async Task The_health_check_is_healthy_against_a_live_server_and_unhealthy_without_one()
    {
        var healthy = await new SqlServerConnectionHealthCheck(new SqlServerConnections(Reader))
            .CheckHealthAsync(new HealthCheckContext());
        Assert.Equal(HealthStatus.Healthy, healthy.Status);
        var down = await new SqlServerConnectionHealthCheck(
                new SqlServerConnections("Server=127.0.0.1,1;Database=x;User Id=u;Password=p;Connect Timeout=2;Encrypt=False"))
            .CheckHealthAsync(new HealthCheckContext());
        Assert.Equal(HealthStatus.Unhealthy, down.Status);
        Assert.DoesNotContain("127.0.0.1", down.Description);
    }
}
