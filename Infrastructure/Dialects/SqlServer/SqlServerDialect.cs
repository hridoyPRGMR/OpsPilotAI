using Microsoft.Data.SqlClient;
using Microsoft.Extensions.Diagnostics.HealthChecks;
using OpsPilotAI.Features.Query.Services;
using OpsPilotAI.Features.Setup;
using OpsPilotAI.Infrastructure.Security;

namespace OpsPilotAI.Infrastructure.Dialects.SqlServer;

/// <summary>Microsoft SQL Server. Every use of the Microsoft.Data.SqlClient package in the gateway is in this folder.</summary>
public sealed class SqlServerDialect : IDatabaseDialect
{
    public string Name => "sqlserver";
    public string DisplayName => "SQL Server";

    public void AddServices(IServiceCollection services, string connectionString)
    {
        services.AddSingleton(new SqlServerConnections(connectionString));

        services.AddSingleton<ISqlValidatorService, SqlServerSqlValidator>();
        // Scoped: execution needs a fresh connection per request.
        services.AddScoped<IQueryExecutionService, SqlServerQueryExecutor>();

        // The login's privileges: a startup log line, an optional refusal to start, and a Degraded entry in /healthz.
        services.AddSingleton<SqlServerPrivilegeProbe>();
        services.AddSingleton<IPrivilegeProbe>(sp => sp.GetRequiredService<SqlServerPrivilegeProbe>());

        // The setup assistant's database-specific half.
        services.AddSingleton<ISetupGuide, SqlServerSetupGuide>();
        services.AddSingleton<IDatabaseInspector, SqlServerDatabaseInspector>();
    }

    public IHealthChecksBuilder AddConnectionHealthCheck(IHealthChecksBuilder builder, string connectionString) =>
        builder.Add(new HealthCheckRegistration("database",
            sp => new SqlServerConnectionHealthCheck(sp.GetRequiredService<SqlServerConnections>()),
            HealthStatus.Unhealthy, ["db", "ready"]));
}

/// <summary>
/// Makes the connections. Whatever the configuration says, the connection string is rebuilt with MARS off (one result
/// stream per connection), no distributed-transaction enlistment, and the password not kept after opening. The driver
/// pools connections and resets every session setting when one returns to the pool, so no SET of one query reaches the next.
/// </summary>
public sealed class SqlServerConnections
{
    public string ConnectionString { get; }

    public SqlServerConnections(string connectionString)
    {
        var builder = new SqlConnectionStringBuilder(connectionString)
        {
            MultipleActiveResultSets = false,
            Enlist = false,
            PersistSecurityInfo = false,
        };
        ConnectionString = builder.ConnectionString;
    }

    public SqlConnection Create() => new(ConnectionString);

    public string Server => new SqlConnectionStringBuilder(ConnectionString).DataSource;
    public string Database => new SqlConnectionStringBuilder(ConnectionString).InitialCatalog;
    public string UserName => new SqlConnectionStringBuilder(ConnectionString).UserID;
}

/// <summary>Opens a connection and runs SELECT 1. Only the kind of failure is reported, never the driver's text.</summary>
public sealed class SqlServerConnectionHealthCheck(SqlServerConnections connections) : IHealthCheck
{
    public async Task<HealthCheckResult> CheckHealthAsync(HealthCheckContext context, CancellationToken cancellationToken = default)
    {
        try
        {
            await using var connection = connections.Create();
            await connection.OpenAsync(cancellationToken);
            await using var command = connection.CreateCommand();
            command.CommandText = "SELECT 1";
            await command.ExecuteScalarAsync(cancellationToken);
            return HealthCheckResult.Healthy("The database answers.");
        }
        catch (Exception ex) when (ex is not OperationCanceledException)
        {
            return HealthCheckResult.Unhealthy($"The database cannot be reached ({ex.GetType().Name}).");
        }
    }
}
