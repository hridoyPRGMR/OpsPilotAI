using System.Text.RegularExpressions;

using OpsPilotAI.Features.Query.Services;

namespace OpsPilotAI.Infrastructure.Dialects.Postgres;

/// <summary>
/// PostgreSQL's check that SQL is a single, read-only SELECT/WITH query that calls no dangerous function.
///
/// The AI engine applies a stricter, parser-based check (see sql_safety.py) before returning
/// SQL; this is the gateway's own scan so the backend never trusts an upstream service blindly.
/// It has no SQL parser, so it works on a sanitised view of the text (string literals, quoted
/// identifiers and comments blanked out) and is deliberately conservative. The real barriers are
/// the READ ONLY transaction and, for strict setups, a least-privilege database role
/// (see QueryExecutionService). The function rules mirror the engine's — keep them in sync.
/// </summary>
public sealed partial class PostgresSqlValidator : ISqlValidatorService
{
    [GeneratedRegex(@"\b(LIMIT|FETCH\s+(FIRST|NEXT))\b", RegexOptions.IgnoreCase)]
    private static partial Regex LimitRegex();

    [GeneratedRegex(
        @"\b(INSERT|INTO|UPDATE|DELETE|MERGE|UPSERT|DROP|ALTER|TRUNCATE|CREATE|GRANT|REVOKE|" +
        @"COPY|VACUUM|ANALYZE|REINDEX|CLUSTER|LOCK|CALL|DO|EXEC|EXECUTE|PREPARE|" +
        @"LISTEN|NOTIFY|SET|RESET|SECURITY|REFRESH|PRAGMA)\b",
        RegexOptions.IgnoreCase)]
    private static partial Regex ForbiddenRegex();

    // A name (bare or "quoted") directly followed by "(" is a function call.
    [GeneratedRegex("""(?<![\w$])("(?:[^"]|"")+"|[A-Za-z_][\w$]*)\s*\(""")]
    private static partial Regex CallRegex();

    private static readonly HashSet<string> DeniedFunctions = new(StringComparer.OrdinalIgnoreCase)
    {
        "set_config", "current_setting", "nextval", "currval", "setval", "lastval", "ts_stat",
        "inet_server_addr", "inet_server_port", "inet_client_addr", "inet_client_port",
        "loread", "lowrite", "dblink",
    };

    private static readonly string[] DeniedPrefixes =
        ["lo_", "dblink", "query_to_", "table_to_", "cursor_to_", "schema_to_", "database_to_", "xmlforest_sql"];

    // Harmless built-ins that start with pg_; every other pg_* function is refused.
    private static readonly HashSet<string> SafePgFunctions = new(StringComparer.OrdinalIgnoreCase)
    {
        "pg_typeof", "pg_size_pretty", "pg_size_bytes", "pg_column_size", "pg_relation_size",
        "pg_total_relation_size", "pg_table_size", "pg_indexes_size", "pg_database_size",
        "pg_input_is_valid", "pg_collation_for", "pg_client_encoding",
    };

    public static bool IsDeniedFunction(string name) =>
        DeniedFunctions.Contains(name) ||
        DeniedPrefixes.Any(p => name.StartsWith(p, StringComparison.OrdinalIgnoreCase)) ||
        (name.StartsWith("pg_", StringComparison.OrdinalIgnoreCase) && !SafePgFunctions.Contains(name));

    public (bool IsValid, string Message) Validate(string sql)
    {
        if (string.IsNullOrWhiteSpace(sql))
            return (false, "SQL query is empty.");

        // Keywords and semicolons are looked for only outside literals, identifiers and comments.
        var code = PostgresSqlLexer.Sanitize(sql, keepQuotedIdentifiers: false).Trim().TrimEnd(';').Trim();

        if (code.Contains(';'))
            return (false, "Only a single SQL statement is permitted.");

        if (ForbiddenRegex().Match(code) is { Success: true } match)
            return (false, $"Query contains a forbidden keyword: {match.Value.ToUpperInvariant()}.");

        if (!code.StartsWith("SELECT", StringComparison.OrdinalIgnoreCase) &&
            !code.StartsWith("WITH", StringComparison.OrdinalIgnoreCase) &&
            !code.StartsWith("VALUES", StringComparison.OrdinalIgnoreCase) &&
            !code.StartsWith('('))
            return (false, "Only SELECT queries are permitted.");

        // Function names may be quoted ("pg_read_file"(...)), so keep quoted identifiers here.
        var withIdentifiers = PostgresSqlLexer.Sanitize(sql, keepQuotedIdentifiers: true);
        foreach (Match call in CallRegex().Matches(withIdentifiers))
        {
            var name = call.Groups[1].Value.Trim('"').Replace("\"\"", "\"");
            if (IsDeniedFunction(name))
                return (false, $"Function {name}() is not allowed in generated SQL.");
        }

        return (true, "Valid");
    }

    public string EnsureLimit(string sql, int limit = 100)
    {
        var query = sql.Trim().TrimEnd(';').TrimEnd();

        // A LIMIT inside a literal or a subquery's comment must not count as the query's own.
        return LimitRegex().IsMatch(PostgresSqlLexer.Sanitize(query, keepQuotedIdentifiers: false))
            ? $"{query};"
            : $"{query} LIMIT {limit};";
    }
}
