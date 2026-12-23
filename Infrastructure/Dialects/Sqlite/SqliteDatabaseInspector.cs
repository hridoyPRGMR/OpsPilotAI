using Dapper;
using Microsoft.Data.Sqlite;
using OpsPilotAI.Features.Setup;

namespace OpsPilotAI.Infrastructure.Dialects.Sqlite;

/// <summary>Looks at the data file the gateway is configured with. There is no server to test, only a file.</summary>
public sealed class SqliteDatabaseInspector(SqliteConnectionFactory connections, ISetupGuide guide) : IDatabaseInspector
{
    public Task<DatabaseInspection> InspectConfiguredAsync(CancellationToken cancellationToken) =>
        Task.Run(() =>
        {
            // Only the file's name is reported, never the folder it lives in.
            var name = Path.GetFileName(connections.DataSource);
            if (!File.Exists(connections.DataSource))
                return new DatabaseInspection(false, "There is no data file yet.", name, "read-only file", []);
            try
            {
                using var connection = connections.Open();
                var tables = connection.ExecuteScalar<int>(
                    "SELECT count(*) FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite\\_%' ESCAPE '\\' AND name NOT LIKE '\\_opspilot%' ESCAPE '\\'");
                var version = connection.ExecuteScalar<string>("SELECT sqlite_version()");
                return new DatabaseInspection(true, null, name, "read-only file", [], tables, $"SQLite {version}");
            }
            catch (Exception ex) when (ex is not OperationCanceledException)
            {
                return new DatabaseInspection(false, guide.Reason(ex, name, 0), name, "read-only file", []);
            }
        }, cancellationToken);

    public Task<DatabaseInspection> TestAsync(ConnectionParts parts, string schema, CancellationToken cancellationToken) =>
        // Unreachable in practice: the guide refuses to read a connection string, so there are never parts to test.
        Task.FromResult(new DatabaseInspection(false, "A data file is not tested over a connection.", null, null, []));
}
