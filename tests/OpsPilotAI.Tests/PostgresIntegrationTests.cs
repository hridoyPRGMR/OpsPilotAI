using Dapper;
using Microsoft.Extensions.Logging.Abstractions;
using Microsoft.Extensions.Options;
using Npgsql;
using OpsPilotAI.Common.Exceptions;
using OpsPilotAI.Features.Query.Models;
using OpsPilotAI.Features.Query.Services;
using OpsPilotAI.Infrastructure.Dialects.Postgres;
using OpsPilotAI.Infrastructure.Security;
using Xunit;

namespace OpsPilotAI.Tests;

/// <summary>
/// Runs against a real PostgreSQL prepared with scripts/e2e/hotel.sql (database "hotel"). Set
/// OPSPILOT_TEST_PG to a connection string for the least-privilege reader and OPSPILOT_TEST_PG_ADMIN
/// for a superuser; without them these tests are skipped.
/// </summary>
public sealed class PgFactAttribute : FactAttribute
{
    public PgFactAttribute()
    {
        if (string.IsNullOrEmpty(Environment.GetEnvironmentVariable("OPSPILOT_TEST_PG")) ||
            string.IsNullOrEmpty(Environment.GetEnvironmentVariable("OPSPILOT_TEST_PG_ADMIN")))
            Skip = "Set OPSPILOT_TEST_PG and OPSPILOT_TEST_PG_ADMIN to run the PostgreSQL integration tests.";
    }
}

public class PostgresIntegrationTests
{
    private static string Reader => Environment.GetEnvironmentVariable("OPSPILOT_TEST_PG")!;
    private static string Admin => Environment.GetEnvironmentVariable("OPSPILOT_TEST_PG_ADMIN")!;

    private static PostgresQueryExecutor Executor(string connectionString) => new(
        NpgsqlDataSource.Create(connectionString),
        Options.Create(new QueryExecutionOptions { StatementTimeoutSeconds = 5, MaxRows = 3 }),
        NullLogger<PostgresQueryExecutor>.Instance);

    [PgFact]
    public async Task Writes_fail_even_for_a_superuser_because_the_transaction_is_read_only()
    {
        var ex = await Assert.ThrowsAsync<PipelineException>(() =>
            Executor(Admin).ExecuteAsync("INSERT INTO \"Rooms\" (\"Number\", \"Type\") VALUES ('999', 'x')"));
        Assert.Contains("read-only", ex.Message, StringComparison.OrdinalIgnoreCase);

        await using var connection = new NpgsqlConnection(Admin);
        Assert.Equal(0, await connection.ExecuteScalarAsync<int>("SELECT count(*)::int FROM \"Rooms\" WHERE \"Number\" = '999'"));
    }

    [PgFact]
    public async Task Rows_are_capped_and_the_result_says_so()
    {
        var result = await Executor(Reader).ExecuteAsync("SELECT * FROM \"Bookings\"");
        Assert.Equal(3, result.RowCount);
        Assert.Contains("truncated", result.Message);
    }

    [PgFact]
    public async Task A_slow_query_hits_the_statement_timeout()
    {
        var ex = await Assert.ThrowsAsync<PipelineException>(() =>
            Executor(Admin).ExecuteAsync("SELECT pg_sleep(30)"));   // bypasses the validators on purpose
        Assert.Equal(PipelineStage.SqlExecution, ex.Stage);
    }

    [PgFact]
    public async Task A_db_role_limits_what_the_query_can_read()
    {
        var executor = Executor(Reader);

        var allowed = await executor.ExecuteAsync("SELECT * FROM \"Bookings\"", "analyst_ro");
        Assert.True(allowed.RowCount > 0);

        var ex = await Assert.ThrowsAsync<PipelineException>(() =>
            executor.ExecuteAsync("SELECT * FROM \"Users\"", "analyst_ro"));
        Assert.Contains("permission denied", ex.Message, StringComparison.OrdinalIgnoreCase);

        // Without the role the same connection can read it (that is the point of the role).
        Assert.True((await executor.ExecuteAsync("SELECT * FROM \"Users\"")).RowCount > 0);
    }

    [PgFact]
    public async Task A_role_the_connection_user_cannot_assume_is_refused()
    {
        await Assert.ThrowsAnyAsync<Exception>(() =>
            Executor(Reader).ExecuteAsync("SELECT 1", "postgres"));
    }

    [PgFact]
    public async Task The_role_name_cannot_inject_sql()
    {
        await Assert.ThrowsAsync<InvalidOperationException>(() =>
            Executor(Reader).ExecuteAsync("SELECT 1", "x\"; DROP TABLE \"Users\"; --"));
    }

    [PgFact]
    public async Task The_privilege_probe_tells_a_superuser_from_a_reader()
    {
        var superuser = await new PostgresPrivilegeProbe(NpgsqlDataSource.Create(Admin)).ReadFactsAsync(default);
        Assert.True(superuser.IsSuperuser);
        Assert.Contains(DbPrivilegeRules.Findings(superuser), f => f.Contains("SUPERUSER"));

        var reader = await new PostgresPrivilegeProbe(NpgsqlDataSource.Create(Reader)).ReadAsync(default);
        Assert.Equal("opspilot_reader", reader.UserName);
        Assert.Empty(reader.Findings);
    }

    [PgFact]
    public async Task Startup_refuses_a_privileged_user_only_when_asked_to()
    {
        var probe = new PostgresPrivilegeProbe(NpgsqlDataSource.Create(Admin));

        await new DbPrivilegeStartupCheck(probe, Options.Create(new SecurityOptions()),
            NullLogger<DbPrivilegeStartupCheck>.Instance).StartAsync(default);   // warns, does not throw

        var strict = new DbPrivilegeStartupCheck(probe,
            Options.Create(new SecurityOptions { RequireLeastPrivilegeDbUser = true }),
            NullLogger<DbPrivilegeStartupCheck>.Instance);
        var ex = await Assert.ThrowsAsync<InvalidOperationException>(() => strict.StartAsync(default));
        Assert.Contains("SUPERUSER", ex.Message);
        Assert.Contains("CREATE ROLE", ex.Message);
    }

    [PgFact]
    public async Task The_health_check_reports_a_privileged_user_as_degraded()
    {
        var check = new DbPrivilegeHealthCheck(new PostgresPrivilegeProbe(NpgsqlDataSource.Create(Admin)));
        var result = await check.CheckHealthAsync(new(), default);
        Assert.Equal(Microsoft.Extensions.Diagnostics.HealthChecks.HealthStatus.Degraded, result.Status);

        var healthy = await new DbPrivilegeHealthCheck(new PostgresPrivilegeProbe(NpgsqlDataSource.Create(Reader)))
            .CheckHealthAsync(new(), default);
        Assert.Equal(Microsoft.Extensions.Diagnostics.HealthChecks.HealthStatus.Healthy, healthy.Status);
    }
}
