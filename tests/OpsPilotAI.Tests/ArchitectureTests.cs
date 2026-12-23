using System.Text.RegularExpressions;
using OpsPilotAI.Infrastructure.Dialects;
using Xunit;

namespace OpsPilotAI.Tests;

/// <summary>
/// The line between the gateway and any one database is enforced, not just documented. Everything that depends on the
/// database (its driver, its SQL rules, its catalogs) lives in <c>Infrastructure/Dialects/&lt;name&gt;/</c>.
/// </summary>
public class ArchitectureTests
{
    private static readonly string Root = FindRoot();

    private static string FindRoot()
    {
        var dir = new DirectoryInfo(AppContext.BaseDirectory);
        while (dir is not null && !File.Exists(Path.Combine(dir.FullName, "OpsPilotAI.csproj"))) dir = dir.Parent;
        return dir?.FullName ?? throw new InvalidOperationException("OpsPilotAI.csproj not found above the test binaries.");
    }

    /// <summary>Every production source file that is not part of a dialect.</summary>
    private static IEnumerable<string> SharedCode() =>
        Directory.EnumerateFiles(Root, "*.cs", SearchOption.AllDirectories)
            .Where(f =>
            {
                var rel = Path.GetRelativePath(Root, f).Replace('\\', '/');
                return !rel.StartsWith("tests/") && !rel.StartsWith("obj/") && !rel.StartsWith("bin/")
                       && !rel.StartsWith("Infrastructure/Dialects/Postgres/")
                       && !rel.StartsWith("Infrastructure/Dialects/MySql/")
                       && !rel.StartsWith("Infrastructure/Dialects/SqlServer/")
                       && !rel.StartsWith("Infrastructure/Dialects/Sqlite/");
            });

    [Fact]
    public void The_scan_sees_the_code_so_it_cannot_pass_by_scanning_nothing()
    {
        var files = SharedCode().Select(Path.GetFileName).ToHashSet();
        Assert.Contains("Program.cs", files);
        Assert.Contains("QueryOrchestrationService.cs", files);
        Assert.Contains("SetupService.cs", files);
        Assert.Contains("IDatabaseDialect.cs", files);
    }

    [Fact]
    public void No_database_driver_is_used_outside_a_dialect()
    {
        var offenders = SharedCode()
            .Where(f => Regex.IsMatch(File.ReadAllText(f), @"\bNpgsql\b|\bMySql(Connection|Command|DataSource|Exception|DataReader)\w*\b|MySqlConnector|Microsoft\.Data\.SqlClient|\bSql(Connection|Command|DataReader|Exception|Transaction|Parameter)\w*\b|Microsoft\.Data\.Sqlite|\bOracle\.ManagedDataAccess\b|AspNetCore\.HealthChecks\.(NpgSql|MySql|SqlServer|Sqlite)"))
            .Select(f => Path.GetRelativePath(Root, f)).ToList();
        Assert.True(offenders.Count == 0, $"Put these behind IDatabaseDialect: {string.Join(", ", offenders)}");
    }

    [Fact]
    public void No_catalog_query_or_concrete_dialect_is_named_outside_a_dialect()
    {
        var catalog = new Regex(@"information_schema|pg_catalog|pg_class|pg_roles|pg_stat_|pg_namespace");
        var concrete = new Regex(@"Dialects\.(Postgres|MySql|SqlServer|Sqlite)|\b(Postgres|MySql|SqlServer|Sqlite)[A-Z]\w+");
        var offenders = SharedCode()
            .Where(f => !f.EndsWith("IDatabaseDialect.cs"))   // the one place that chooses a dialect by name
            .Where(f => catalog.IsMatch(File.ReadAllText(f)) || concrete.IsMatch(File.ReadAllText(f)))
            .Select(f => Path.GetRelativePath(Root, f)).ToList();
        Assert.True(offenders.Count == 0, $"These name a database detail: {string.Join(", ", offenders)}");
    }

    [Theory]
    [InlineData("postgresql")]
    [InlineData("PostgreSQL")]
    [InlineData("postgres")]
    [InlineData(null)]
    public void PostgreSQL_is_the_dialect_by_name_and_by_default(string? name) =>
        Assert.Equal("postgresql", DatabaseDialects.Create(name).Name);

    [Fact]
    public void An_unknown_dialect_is_refused_by_name_with_the_supported_ones()
    {
        var ex = Assert.Throws<InvalidOperationException>(() => DatabaseDialects.Create("oracle"));
        Assert.Contains("'oracle'", ex.Message);
        Assert.Contains("postgresql", ex.Message);
    }
}
