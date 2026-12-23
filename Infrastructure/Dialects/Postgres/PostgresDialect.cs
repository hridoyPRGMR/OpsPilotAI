using OpsPilotAI.Features.Query.Services;
using OpsPilotAI.Features.Setup;
using OpsPilotAI.Infrastructure.Security;

namespace OpsPilotAI.Infrastructure.Dialects.Postgres;

/// <summary>PostgreSQL: the first dialect. Every use of Npgsql in the gateway is in this folder.</summary>
public sealed class PostgresDialect : IDatabaseDialect
{
    public string Name => "postgresql";
    public string DisplayName => "PostgreSQL";

    public void AddServices(IServiceCollection services, string connectionString)
    {
        services.AddNpgsqlDataSource(connectionString);

        // Singleton: stateless validation, no per-request allocation.
        services.AddSingleton<ISqlValidatorService, PostgresSqlValidator>();
        // Scoped: execution needs a fresh connection per request.
        services.AddScoped<IQueryExecutionService, PostgresQueryExecutor>();

        // The login's privileges: a startup log line, an optional refusal to start, and a Degraded entry in /healthz.
        services.AddSingleton<PostgresPrivilegeProbe>();
        services.AddSingleton<IPrivilegeProbe>(sp => sp.GetRequiredService<PostgresPrivilegeProbe>());

        // The setup assistant's database-specific half.
        services.AddSingleton<ISetupGuide, PostgresSetupGuide>();
        services.AddSingleton<IDatabaseInspector, PostgresDatabaseInspector>();
    }

    public IHealthChecksBuilder AddConnectionHealthCheck(IHealthChecksBuilder builder, string connectionString) =>
        builder.AddNpgSql(connectionString, name: "database", tags: ["db", "ready"]);
}
