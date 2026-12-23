using Microsoft.Extensions.Diagnostics.HealthChecks;
using OpsPilotAI.Features.Query.Services;
using OpsPilotAI.Features.Setup;
using OpsPilotAI.Infrastructure.Security;

namespace OpsPilotAI.Infrastructure.Dialects.Sqlite;

/// <summary>
/// SQLite: a data file, either one the user brings or the one OpsPilot builds from uploaded CSV / Excel files.
/// Every use of Microsoft.Data.Sqlite in the gateway is in this folder. The gateway only ever reads the file (the AI
/// engine is the one that writes an uploaded file into it), so it is opened read-only and can be mounted read-only.
/// </summary>
public sealed class SqliteDialect : IDatabaseDialect
{
    public string Name => "sqlite";
    public string DisplayName => "SQLite (data file)";

    public void AddServices(IServiceCollection services, string connectionString)
    {
        services.AddSingleton(new SqliteConnectionFactory(connectionString));
        services.AddSingleton<ISqlValidatorService, SqliteSqlValidator>();
        services.AddScoped<IQueryExecutionService, SqliteQueryExecutor>();
        services.AddSingleton<IPrivilegeProbe, SqlitePrivilegeProbe>();
        services.AddSingleton<ISetupGuide, SqliteSetupGuide>();
        services.AddSingleton<IDatabaseInspector, SqliteDatabaseInspector>();
    }

    public IHealthChecksBuilder AddConnectionHealthCheck(IHealthChecksBuilder builder, string connectionString) =>
        builder.Add(new HealthCheckRegistration("database",
            sp => new SqliteFileHealthCheck(sp.GetRequiredService<SqliteConnectionFactory>()),
            HealthStatus.Degraded, ["db", "ready"]));
}

/// <summary>
/// A missing file is Degraded, not Unhealthy: with uploads the file does not exist until the first one, and the app
/// is working as designed while it waits for it.
/// </summary>
public sealed class SqliteFileHealthCheck(SqliteConnectionFactory connections) : IHealthCheck
{
    public Task<HealthCheckResult> CheckHealthAsync(HealthCheckContext context, CancellationToken cancellationToken = default)
    {
        if (!File.Exists(connections.DataSource))
            return Task.FromResult(HealthCheckResult.Degraded("No data file yet. Add a CSV or Excel file on the Setup page."));
        try
        {
            using var connection = connections.Open();
            return Task.FromResult(HealthCheckResult.Healthy("The data file opens."));
        }
        catch (Exception ex) when (ex is not OperationCanceledException)
        {
            return Task.FromResult(HealthCheckResult.Unhealthy($"The data file cannot be opened ({ex.GetType().Name})."));
        }
    }
}
