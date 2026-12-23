using System.Text.RegularExpressions;
using Dapper;
using MySqlConnector;
using OpsPilotAI.Infrastructure.Security;

namespace OpsPilotAI.Infrastructure.Dialects.MySql;

/// <summary>
/// Reads what the gateway's MySQL login may do from its <c>SHOW GRANTS</c> lines and says what is more than reading.
/// A pure function over text, so it can be tested without a server. Roles granted to the login appear as
/// <c>GRANT `role`@`%` TO ...</c> lines; their own privileges are not expanded here.
/// </summary>
public static partial class MySqlPrivilegeRules
{
    [GeneratedRegex(@"^\s*GRANT\s+(?<privileges>.+?)\s+ON\s+(?<scope>.+?)\s+TO\s+(?<rest>.*)$", RegexOptions.IgnoreCase | RegexOptions.Singleline)]
    private static partial Regex GrantRegex();

    [GeneratedRegex(@"\([^)]*\)")]
    private static partial Regex ColumnListRegex();

    // Privileges that let the login change data or structure.
    private static readonly HashSet<string> Writes = new(StringComparer.OrdinalIgnoreCase)
    {
        "INSERT", "UPDATE", "DELETE", "DROP", "ALTER", "CREATE", "INDEX", "TRIGGER", "LOCK TABLES",
        "CREATE VIEW", "CREATE ROUTINE", "ALTER ROUTINE", "EVENT",
    };

    public static IReadOnlyList<string> Findings(IEnumerable<string> grants)
    {
        var findings = new List<string>();
        void Add(string text) { if (!findings.Contains(text)) findings.Add(text); }

        foreach (var grant in grants)
        {
            var match = GrantRegex().Match(grant);
            if (!match.Success) continue;   // a role grant (GRANT `role` TO ...) has no ON
            var scope = Describe(match.Groups["scope"].Value);
            var privileges = ColumnListRegex().Replace(match.Groups["privileges"].Value, "")
                .Split(',', StringSplitOptions.TrimEntries | StringSplitOptions.RemoveEmptyEntries)
                .Select(p => p.ToUpperInvariant()).ToList();

            if (privileges.Contains("ALL PRIVILEGES") || privileges.Contains("ALL"))
                Add($"has ALL PRIVILEGES on {scope}");
            else
            {
                var writes = privileges.Where(Writes.Contains).ToList();
                if (writes.Count > 0) Add($"has write privileges on {scope} ({string.Join(", ", writes)})");
            }
            if (privileges.Contains("FILE")) Add("can read and write files on the server (FILE)");
            if (privileges.Contains("SUPER")) Add("has the SUPER privilege (administrator)");
            if (privileges.Contains("PROCESS")) Add("can see every connection's queries (PROCESS)");
            if (privileges.Contains("SHUTDOWN")) Add("can shut the server down");
            if (privileges.Contains("CREATE USER")) Add("can create users");
            if (privileges.Contains("RELOAD")) Add("can flush the server's state (RELOAD)");
            if (match.Groups["rest"].Value.Contains("WITH GRANT OPTION", StringComparison.OrdinalIgnoreCase))
                Add("can grant its rights to others (GRANT OPTION)");
        }
        return findings;
    }

    /// <summary><c>*.*</c> → every database; <c>`hotel`.*</c> → database hotel; <c>`hotel`.`Users`</c> → table Users.</summary>
    private static string Describe(string scope)
    {
        var parts = scope.Trim().Split("`.`", StringSplitOptions.None).Select(p => p.Trim('`')).ToArray();
        if (scope.Trim() == "*.*") return "every database";
        if (scope.Trim().EndsWith(".*", StringComparison.Ordinal)) return $"database {scope.Trim()[..^2].Trim('`')}";
        return parts.Length > 1 ? $"table {parts[^1]}" : scope.Trim('`');
    }

    public const string RemedyText =
        "Create a read-only user and connect as it, e.g.:  CREATE USER 'opspilot_reader'@'%' IDENTIFIED BY '...';  " +
        "GRANT SELECT ON `yourdb`.* TO 'opspilot_reader'@'%';  " +
        "then set QUERY_DB_USER / QUERY_DB_PASSWORD and put the same login in DATABASE_URL and GATEWAY_DB_CONNECTION " +
        "(the gateway and the AI engine both use it: neither writes to your database). " +
        "The setup page of the chat (/chat, Setup) shows these statements for your database.";
}

public sealed class MySqlPrivilegeProbe(MySqlDataSource dataSource) : IPrivilegeProbe
{
    public string Remedy => MySqlPrivilegeRules.RemedyText;

    public async Task<PrivilegeReport> ReadAsync(CancellationToken cancellationToken)
    {
        await using var connection = await dataSource.OpenConnectionAsync(cancellationToken);
        var user = await connection.ExecuteScalarAsync<string>(new CommandDefinition(
            "SELECT SUBSTRING_INDEX(CURRENT_USER(), '@', 1)", cancellationToken: cancellationToken)) ?? "";
        var grants = new List<string>();
        await using (var command = connection.CreateCommand())
        {
            command.CommandText = "SHOW GRANTS FOR CURRENT_USER()";
            await using var reader = await command.ExecuteReaderAsync(cancellationToken);
            while (await reader.ReadAsync(cancellationToken))
                grants.Add(reader.GetString(0));
        }
        return new PrivilegeReport(user, MySqlPrivilegeRules.Findings(grants));
    }
}
