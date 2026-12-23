using Dapper;
using MySqlConnector;
using OpsPilotAI.Features.Setup;

namespace OpsPilotAI.Infrastructure.Dialects.MySql;

public sealed class MySqlDatabaseInspector(MySqlDataSource configured, MySqlPrivilegeProbe probe, ISetupGuide guide) : IDatabaseInspector
{
    private static readonly TimeSpan Limit = TimeSpan.FromSeconds(5);

    public async Task<DatabaseInspection> InspectConfiguredAsync(CancellationToken cancellationToken)
    {
        var builder = new MySqlConnectionStringBuilder(configured.ConnectionString);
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
            return new DatabaseInspection(false, guide.Reason(ex, builder.Server, (int)builder.Port),
                builder.Database, builder.UserID, []);
        }
    }

    public async Task<DatabaseInspection> TestAsync(ConnectionParts parts, string schema, CancellationToken cancellationToken)
    {
        // Rebuilt from the six parts only: no other connection keyword from the pasted text ever reaches the driver.
        var builder = new MySqlConnectionStringBuilder
        {
            Server = parts.Host, Port = (uint)parts.Port, Database = parts.Database, UserID = parts.Username, Password = parts.Password,
            SslMode = parts.SslMode switch { "none" => MySqlSslMode.None, "required" => MySqlSslMode.Required, _ => MySqlSslMode.Preferred },
            ConnectionTimeout = (uint)Limit.TotalSeconds, DefaultCommandTimeout = (uint)Limit.TotalSeconds, Pooling = false,
            AllowPublicKeyRetrieval = true, AllowUserVariables = false, AllowLoadLocalInfile = false,
        };
        using var timeout = CancellationTokenSource.CreateLinkedTokenSource(cancellationToken);
        timeout.CancelAfter(Limit + TimeSpan.FromSeconds(3));
        try
        {
            await using var source = new MySqlDataSourceBuilder(builder.ConnectionString).Build();
            await using var connection = await source.OpenConnectionAsync(timeout.Token);
            var version = await connection.ExecuteScalarAsync<string>(new CommandDefinition("SELECT VERSION()", cancellationToken: timeout.Token));
            // In MySQL the schema is the database the connection names.
            var tables = await connection.ExecuteScalarAsync<int>(new CommandDefinition(
                "SELECT COUNT(*) FROM information_schema.TABLES WHERE TABLE_SCHEMA = @database AND TABLE_TYPE = 'BASE TABLE'",
                new { database = parts.Database }, cancellationToken: timeout.Token));
            var report = await new MySqlPrivilegeProbe(source).ReadAsync(timeout.Token);
            return new DatabaseInspection(true, null, parts.Database, report.UserName, report.Findings, tables, version);
        }
        catch (Exception ex) when (ex is not OperationCanceledException || !cancellationToken.IsCancellationRequested)
        {
            return new DatabaseInspection(false, guide.Reason(ex, parts.Host, parts.Port), parts.Database, parts.Username, []);
        }
    }
}
