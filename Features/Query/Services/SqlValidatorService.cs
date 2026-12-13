using System.Text.RegularExpressions;

namespace OpsPilotAI.Features.Query.Services;

/// <summary>
/// Validates that SQL is a single, read-only SELECT/WITH query.
///
/// The AI engine applies the same rules before returning SQL; this is the gateway's own
/// check so the backend never trusts an upstream service blindly. The keyword list mirrors
/// opspilot-ai-engine's sql_safety.py — keep them in sync. Execution additionally runs in a
/// READ ONLY transaction (see QueryExecutionService).
/// </summary>
public sealed partial class SqlValidatorService : ISqlValidatorService
{
    [GeneratedRegex(@"\bLIMIT\b", RegexOptions.IgnoreCase)]
    private static partial Regex LimitRegex();

    [GeneratedRegex(
        @"\b(INSERT|INTO|UPDATE|DELETE|MERGE|UPSERT|DROP|ALTER|TRUNCATE|CREATE|GRANT|REVOKE|" +
        @"COPY|VACUUM|ANALYZE|REINDEX|CLUSTER|LOCK|CALL|DO|EXEC|EXECUTE|PREPARE|" +
        @"LISTEN|NOTIFY|SET|RESET|SECURITY|REFRESH|PRAGMA)\b",
        RegexOptions.IgnoreCase)]
    private static partial Regex ForbiddenRegex();

    public (bool IsValid, string Message) Validate(string sql)
    {
        if (string.IsNullOrWhiteSpace(sql))
            return (false, "SQL query is empty.");

        var query = sql.Trim().TrimEnd(';').Trim();

        if (query.Contains(';'))
            return (false, "Only a single SQL statement is permitted.");

        if (ForbiddenRegex().Match(query) is { Success: true } match)
            return (false, $"Query contains a forbidden keyword: {match.Value.ToUpperInvariant()}.");

        if (!query.StartsWith("SELECT", StringComparison.OrdinalIgnoreCase) &&
            !query.StartsWith("WITH", StringComparison.OrdinalIgnoreCase))
            return (false, "Only SELECT queries are permitted.");

        return (true, "Valid");
    }

    public string EnsureLimit(string sql, int limit = 100)
    {
        var query = sql.Trim().TrimEnd(';').TrimEnd();

        return LimitRegex().IsMatch(query) ? $"{query};" : $"{query} LIMIT {limit};";
    }
}
