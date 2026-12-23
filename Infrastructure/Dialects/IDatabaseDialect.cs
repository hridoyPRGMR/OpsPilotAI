namespace OpsPilotAI.Infrastructure.Dialects;

/// <summary>
/// Everything that depends on which database the user has: the connection, the SQL check, read-only execution, the
/// privilege probe and the setup assistant's words. The rest of the gateway talks to the small interfaces a dialect
/// registers (<c>ISqlValidatorService</c>, <c>IQueryExecutionService</c>, <c>IPrivilegeProbe</c>,
/// <c>IDatabaseInspector</c>, <c>ISetupGuide</c>) and never to a database driver; <c>ArchitectureTests</c> enforces it.
///
/// A new dialect is a folder under <c>Infrastructure/Dialects/</c>, a class implementing this, and a line in
/// <see cref="DatabaseDialects.Create"/>. It ships only when it passes the same validator tests and end-to-end
/// scenarios as the first one.
/// </summary>
public interface IDatabaseDialect
{
    /// <summary>The value of <c>Database:Dialect</c>, e.g. <c>postgresql</c>.</summary>
    string Name { get; }

    string DisplayName { get; }

    /// <summary>Registers the connection and every dialect-owned service.</summary>
    void AddServices(IServiceCollection services, string connectionString);

    /// <summary>The "can we reach the database" health check.</summary>
    IHealthChecksBuilder AddConnectionHealthCheck(IHealthChecksBuilder builder, string connectionString);
}

public static class DatabaseDialects
{
    public static readonly IReadOnlyList<string> Supported = ["postgresql", "mysql", "sqlserver", "sqlite"];

    public static IDatabaseDialect Create(string? name)
    {
        var key = (name ?? "postgresql").Trim().ToLowerInvariant();
        return key switch
        {
            "postgresql" or "postgres" => new Postgres.PostgresDialect(),
            "mysql" or "mariadb" => new MySql.MySqlDialect(),
            "sqlserver" or "mssql" or "sql_server" => new SqlServer.SqlServerDialect(),
            "sqlite" or "sqlite3" => new Sqlite.SqliteDialect(),
            _ => throw new InvalidOperationException(
                $"Unknown Database:Dialect '{name}'. Supported: {string.Join(", ", Supported)}.")
        };
    }
}
