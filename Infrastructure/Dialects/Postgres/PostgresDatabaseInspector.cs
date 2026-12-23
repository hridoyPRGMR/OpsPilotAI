using Dapper;
using Npgsql;
using OpsPilotAI.Features.Setup;
using OpsPilotAI.Infrastructure.Security;

namespace OpsPilotAI.Infrastructure.Dialects.Postgres;

public sealed class PostgresDatabaseInspector(NpgsqlDataSource configured, PostgresPrivilegeProbe probe, ISetupGuide guide) : IDatabaseInspector
{
    private static readonly TimeSpan Limit = TimeSpan.FromSeconds(5);

    public async Task<DatabaseInspection> InspectConfiguredAsync(CancellationToken cancellationToken)
    {
        var builder = new NpgsqlConnectionStringBuilder(configured.ConnectionString);
        using var timeout = CancellationTokenSource.CreateLinkedTokenSource(cancellationToken);
        timeout.CancelAfter(Limit);
        try
        {
            await using var connection = await configured.OpenConnectionAsync(timeout.Token);
            await connection.ExecuteScalarAsync<int>(new CommandDefinition("SELECT 1", cancellationToken: timeout.Token));
            var report = await probe.ReadAsync(timeout.Token);
            return new DatabaseInspection(true, null, builder.Database, report.UserName, report.Findings);
        }
        catch (Exception ex) when (ex is not OperationCanceledException || !cancellationToken.IsCancellationRequested)
        {
            return new DatabaseInspection(false, guide.Reason(ex, builder.Host ?? "the database host", builder.Port),
                builder.Database, builder.Username, []);
        }
    }

    public async Task<DatabaseInspection> TestAsync(ConnectionParts parts, string schema, CancellationToken cancellationToken)
    {
        // Rebuilt from the six parts only: no other connection keyword from the pasted text ever reaches Npgsql.
        var builder = new NpgsqlConnectionStringBuilder
        {
            Host = parts.Host, Port = parts.Port, Database = parts.Database, Username = parts.Username, Password = parts.Password,
            SslMode = Enum.Parse<SslMode>(parts.SslMode, ignoreCase: true),
            Timeout = (int)Limit.TotalSeconds, CommandTimeout = (int)Limit.TotalSeconds, Pooling = false,
        };
        using var timeout = CancellationTokenSource.CreateLinkedTokenSource(cancellationToken);
        timeout.CancelAfter(Limit + TimeSpan.FromSeconds(3));
        try
        {
            await using var source = NpgsqlDataSource.Create(builder.ConnectionString);
            await using var connection = await source.OpenConnectionAsync(timeout.Token);
            var version = await connection.ExecuteScalarAsync<string>(new CommandDefinition("SHOW server_version", cancellationToken: timeout.Token));
            var tables = await connection.ExecuteScalarAsync<int>(new CommandDefinition(
                "SELECT count(*)::int FROM information_schema.tables WHERE table_schema = @schema AND table_type = 'BASE TABLE'",
                new { schema }, cancellationToken: timeout.Token));
            var report = await new PostgresPrivilegeProbe(source).ReadAsync(timeout.Token);
            return new DatabaseInspection(true, null, parts.Database, report.UserName, report.Findings, tables, version);
        }
        catch (Exception ex) when (ex is not OperationCanceledException || !cancellationToken.IsCancellationRequested)
        {
            return new DatabaseInspection(false, guide.Reason(ex, parts.Host, parts.Port), parts.Database, parts.Username, []);
        }
    }
}
