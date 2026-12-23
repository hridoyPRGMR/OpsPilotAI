using Microsoft.Extensions.Diagnostics.HealthChecks;
using MySqlConnector;
using OpsPilotAI.Features.Query.Services;
using OpsPilotAI.Features.Setup;
using OpsPilotAI.Infrastructure.Security;

namespace OpsPilotAI.Infrastructure.Dialects.MySql;

/// <summary>MySQL. Every use of the MySqlConnector package in the gateway is in this folder.</summary>
public sealed class MySqlDialect : IDatabaseDialect
{
    public string Name => "mysql";
    public string DisplayName => "MySQL";

    public void AddServices(IServiceCollection services, string connectionString)
    {
        // Whatever the configuration says, user variables (@x) and LOAD DATA LOCAL INFILE stay off, and a connection
        // is reset when it returns to the pool so no session setting of one query reaches the next.
        var builder = new MySqlConnectionStringBuilder(connectionString)
        {
            AllowUserVariables = false,
            AllowLoadLocalInfile = false,
            ConnectionReset = true,
        };
        services.AddSingleton(_ => new MySqlDataSourceBuilder(builder.ConnectionString).Build());

        services.AddSingleton<ISqlValidatorService, MySqlSqlValidator>();
        // Scoped: execution needs a fresh connection per request.
        services.AddScoped<IQueryExecutionService, MySqlQueryExecutor>();

        // The login's privileges: a startup log line, an optional refusal to start, and a Degraded entry in /healthz.
        services.AddSingleton<MySqlPrivilegeProbe>();
        services.AddSingleton<IPrivilegeProbe>(sp => sp.GetRequiredService<MySqlPrivilegeProbe>());

        // The setup assistant's database-specific half.
        services.AddSingleton<ISetupGuide, MySqlSetupGuide>();
        services.AddSingleton<IDatabaseInspector, MySqlDatabaseInspector>();
    }

    public IHealthChecksBuilder AddConnectionHealthCheck(IHealthChecksBuilder builder, string connectionString) =>
        builder.Add(new HealthCheckRegistration("database",
            sp => new MySqlConnectionHealthCheck(sp.GetRequiredService<MySqlDataSource>()),
            HealthStatus.Unhealthy, ["db", "ready"]));
}

/// <summary>Opens a connection and runs SELECT 1. Only the kind of failure is reported, never the driver's text.</summary>
public sealed class MySqlConnectionHealthCheck(MySqlDataSource dataSource) : IHealthCheck
{
    public async Task<HealthCheckResult> CheckHealthAsync(HealthCheckContext context, CancellationToken cancellationToken = default)
    {
        try
        {
            await using var connection = await dataSource.OpenConnectionAsync(cancellationToken);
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
