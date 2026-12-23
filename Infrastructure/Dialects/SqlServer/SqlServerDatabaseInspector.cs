using Microsoft.Data.SqlClient;
using OpsPilotAI.Features.Setup;

namespace OpsPilotAI.Infrastructure.Dialects.SqlServer;

public sealed class SqlServerDatabaseInspector(SqlServerConnections configured, ISetupGuide guide) : IDatabaseInspector
{
    private static readonly TimeSpan Limit = TimeSpan.FromSeconds(5);

    public async Task<DatabaseInspection> InspectConfiguredAsync(CancellationToken cancellationToken)
    {
        using var timeout = CancellationTokenSource.CreateLinkedTokenSource(cancellationToken);
        timeout.CancelAfter(Limit);
        var builder = new SqlConnectionStringBuilder(configured.ConnectionString);
        try
        {
            await using var connection = configured.Create();
            await connection.OpenAsync(timeout.Token);
            var report = await SqlServerPrivilegeProbe.ReadAsync(connection, timeout.Token);
            return new DatabaseInspection(true, null, builder.InitialCatalog, report.UserName, report.Findings);
        }
        catch (Exception ex) when (ex is not OperationCanceledException || !cancellationToken.IsCancellationRequested)
        {
            var (host, port) = HostAndPort(builder.DataSource);
            return new DatabaseInspection(false, guide.Reason(ex, host, port), builder.InitialCatalog, builder.UserID, []);
        }
    }

    public async Task<DatabaseInspection> TestAsync(ConnectionParts parts, string schema, CancellationToken cancellationToken)
    {
        // Rebuilt from the six parts only: no other connection keyword from the pasted text ever reaches the driver.
        var builder = new SqlConnectionStringBuilder
        {
            DataSource = $"{parts.Host},{parts.Port}",
            InitialCatalog = parts.Database,
            UserID = parts.Username,
            Password = parts.Password,
            Encrypt = parts.SslMode != "none",
            TrustServerCertificate = parts.SslMode == "trust",
            ConnectTimeout = (int)Limit.TotalSeconds,
            Pooling = false,
            MultipleActiveResultSets = false,
            Enlist = false,
        };
        using var timeout = CancellationTokenSource.CreateLinkedTokenSource(cancellationToken);
        timeout.CancelAfter(Limit + TimeSpan.FromSeconds(3));
        try
        {
            await using var connection = new SqlConnection(builder.ConnectionString);
            await connection.OpenAsync(timeout.Token);
            string? version;
            int tables;
            await using (var command = connection.CreateCommand())
            {
                command.CommandTimeout = (int)Limit.TotalSeconds;
                command.CommandText = "SELECT CAST(SERVERPROPERTY('ProductVersion') AS nvarchar(50))";
                version = await command.ExecuteScalarAsync(timeout.Token) as string;
            }
            await using (var command = connection.CreateCommand())
            {
                command.CommandTimeout = (int)Limit.TotalSeconds;
                command.CommandText =
                    "SELECT COUNT(*) FROM INFORMATION_SCHEMA.TABLES WHERE TABLE_TYPE = 'BASE TABLE' AND TABLE_SCHEMA = @schema";
                command.Parameters.AddWithValue("@schema", string.IsNullOrEmpty(schema) ? "dbo" : schema);
                tables = Convert.ToInt32(await command.ExecuteScalarAsync(timeout.Token));
            }
            var report = await SqlServerPrivilegeProbe.ReadAsync(connection, timeout.Token);
            return new DatabaseInspection(true, null, parts.Database, report.UserName, report.Findings, tables,
                version is null ? null : $"SQL Server {version}");
        }
        catch (Exception ex) when (ex is not OperationCanceledException || !cancellationToken.IsCancellationRequested)
        {
            return new DatabaseInspection(false, guide.Reason(ex, parts.Host, parts.Port), parts.Database, parts.Username, []);
        }
    }

    /// <summary><c>tcp:host,1433</c> → (host, 1433).</summary>
    internal static (string Host, int Port) HostAndPort(string dataSource)
    {
        var text = dataSource.StartsWith("tcp:", StringComparison.OrdinalIgnoreCase) ? dataSource[4..] : dataSource;
        var comma = text.IndexOf(',');
        if (comma < 0) return (text, 1433);
        return (text[..comma], int.TryParse(text[(comma + 1)..], out var port) ? port : 1433);
    }
}
