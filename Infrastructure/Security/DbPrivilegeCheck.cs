using Dapper;
using Microsoft.Extensions.Diagnostics.HealthChecks;
using Microsoft.Extensions.Options;
using Npgsql;

namespace OpsPilotAI.Infrastructure.Security;

/// <summary>What the gateway's database user can do, as read from the catalog.</summary>
public sealed record DbPrivilegeFacts(
    string UserName,
    bool IsSuperuser,
    bool CanCreateRoles,
    bool CanCreateDatabases,
    bool BypassesRowSecurity,
    bool CanReadServerFiles,
    bool CanWriteServerFiles,
    bool CanRunServerPrograms,
    int WritableTables);

/// <summary>
/// The gateway's own barriers (validators, READ ONLY transaction) are good, but the strongest
/// one is a database user that simply cannot do harm. This check reports when it can.
/// </summary>
public static class DbPrivilegeRules
{
    public static IReadOnlyList<string> Findings(DbPrivilegeFacts f)
    {
        var findings = new List<string>();
        if (f.IsSuperuser)
            findings.Add("is a SUPERUSER (can read and write everything, including server files)");
        if (f.CanReadServerFiles)
            findings.Add("can read server files (pg_read_server_files)");
        if (f.CanWriteServerFiles)
            findings.Add("can write server files (pg_write_server_files)");
        if (f.CanRunServerPrograms)
            findings.Add("can run programs on the server (pg_execute_server_program)");
        if (f.CanCreateRoles)
            findings.Add("can create roles");
        if (f.CanCreateDatabases)
            findings.Add("can create databases");
        if (f.BypassesRowSecurity)
            findings.Add("bypasses row-level security");
        if (f.WritableTables > 0)
            findings.Add($"has write privileges on {f.WritableTables} table(s)");
        return findings;
    }

    public const string Remedy =
        "Create a read-only role and connect as it, e.g.:  CREATE ROLE opspilot_reader LOGIN PASSWORD '...';  " +
        "GRANT USAGE ON SCHEMA public TO opspilot_reader;  GRANT SELECT ON ALL TABLES IN SCHEMA public TO opspilot_reader;  " +
        "ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT SELECT ON TABLES TO opspilot_reader;  " +
        "then set QUERY_DB_USER / QUERY_DB_PASSWORD. (The AI engine keeps its own user: it needs CREATE to build its index table.)";
}

public sealed class DbPrivilegeProbe(NpgsqlDataSource dataSource)
{
    private const string Sql = """
        SELECT
            current_user::text                                        AS UserName,
            r.rolsuper                                                AS IsSuperuser,
            r.rolcreaterole                                           AS CanCreateRoles,
            r.rolcreatedb                                             AS CanCreateDatabases,
            r.rolbypassrls                                            AS BypassesRowSecurity,
            pg_has_role(current_user, 'pg_read_server_files', 'member')      AS CanReadServerFiles,
            pg_has_role(current_user, 'pg_write_server_files', 'member')     AS CanWriteServerFiles,
            pg_has_role(current_user, 'pg_execute_server_program', 'member') AS CanRunServerPrograms,
            (SELECT count(*)::int FROM pg_class c
               JOIN pg_namespace n ON n.oid = c.relnamespace
              WHERE c.relkind IN ('r', 'p')
                AND n.nspname NOT IN ('pg_catalog', 'information_schema')
                AND n.nspname NOT LIKE 'pg_toast%'
                AND has_table_privilege(current_user, c.oid, 'INSERT,UPDATE,DELETE,TRUNCATE')
            )                                                         AS WritableTables
        FROM pg_roles r
        WHERE r.rolname = current_user
        """;

    public async Task<DbPrivilegeFacts> ReadAsync(CancellationToken cancellationToken)
    {
        await using var connection = await dataSource.OpenConnectionAsync(cancellationToken);
        return await connection.QuerySingleAsync<DbPrivilegeFacts>(
            new CommandDefinition(Sql, cancellationToken: cancellationToken));
    }
}

/// <summary>Reports an over-privileged database user as Degraded in /healthz.</summary>
public sealed class DbPrivilegeHealthCheck(DbPrivilegeProbe probe) : IHealthCheck
{
    public async Task<HealthCheckResult> CheckHealthAsync(
        HealthCheckContext context, CancellationToken cancellationToken = default)
    {
        try
        {
            var facts = await probe.ReadAsync(cancellationToken);
            var findings = DbPrivilegeRules.Findings(facts);
            return findings.Count == 0
                ? HealthCheckResult.Healthy($"Database user '{facts.UserName}' is least-privilege.")
                : HealthCheckResult.Degraded(
                    $"Database user '{facts.UserName}' {string.Join("; ", findings)}.");
        }
        catch (Exception ex) when (ex is not OperationCanceledException)
        {
            // The database being down is reported by the postgresql check, not here.
            return HealthCheckResult.Healthy("Not checked: database unavailable.");
        }
    }
}

/// <summary>
/// Logs the same findings at startup and, when Security:RequireLeastPrivilegeDbUser is on, refuses
/// to start. A database that is not reachable yet never blocks startup.
/// </summary>
public sealed class DbPrivilegeStartupCheck(
    DbPrivilegeProbe probe,
    IOptions<SecurityOptions> options,
    ILogger<DbPrivilegeStartupCheck> logger) : IHostedService
{
    public async Task StartAsync(CancellationToken cancellationToken)
    {
        DbPrivilegeFacts facts;
        try
        {
            facts = await probe.ReadAsync(cancellationToken);
        }
        catch (Exception ex) when (ex is not OperationCanceledException)
        {
            logger.LogWarning("Could not check the database user's privileges (database unavailable?): {Message}", ex.Message);
            return;
        }

        var findings = DbPrivilegeRules.Findings(facts);
        if (findings.Count == 0)
        {
            logger.LogInformation("Database user '{User}' is least-privilege.", facts.UserName);
            return;
        }

        var summary = $"Database user '{facts.UserName}' {string.Join("; ", findings)}.";
        if (options.Value.RequireLeastPrivilegeDbUser)
            throw new InvalidOperationException(
                $"{summary} Security:RequireLeastPrivilegeDbUser is on. {DbPrivilegeRules.Remedy}");

        logger.LogWarning("{Summary} Generated SQL is still limited to a READ ONLY transaction and validated, " +
                          "but a least-privilege user is the strongest protection. {Remedy}",
            summary, DbPrivilegeRules.Remedy);
    }

    public Task StopAsync(CancellationToken cancellationToken) => Task.CompletedTask;
}
