using System.Text.RegularExpressions;

using OpsPilotAI.Features.Query.Services;

namespace OpsPilotAI.Infrastructure.Dialects.MySql;

/// <summary>
/// MySQL's check that SQL is a single, read-only SELECT/WITH query that calls no dangerous function.
///
/// The AI engine applies a parser-based check first (ai-engine/.../dialects/mysql/guard.py, built on sqlglot). This is
/// the gateway's own, independent scan, so the backend never trusts an upstream service blindly: it has no parser, only
/// a lexer, and works on a view of the text with strings, quoted names and comments blanked out. It is deliberately
/// conservative. The real barriers are the READ ONLY transaction, the time limit and a login that can only SELECT.
/// The function lists mirror the engine's (DENIED_FUNCTIONS / DENIED_PREFIXES in guard.py): keep them in sync.
/// </summary>
public sealed partial class MySqlSqlValidator : ISqlValidatorService
{
    [GeneratedRegex(@"\bLIMIT\b", RegexOptions.IgnoreCase)]
    private static partial Regex LimitRegex();

    // Statements and clauses that are not a plain read. TABLE is the "TABLE t" statement (also allowed inside a UNION);
    // the word is always quoted when it is a name. LOCK also covers LOCK IN SHARE MODE.
    [GeneratedRegex(
        @"\b(INSERT|UPDATE|DELETE|MERGE|DROP|ALTER|TRUNCATE|CREATE|RENAME|GRANT|REVOKE|CALL|DO|HANDLER|LOAD|LOCK|UNLOCK|" +
        @"SET|RESET|FLUSH|KILL|PREPARE|EXECUTE|DEALLOCATE|SHOW|DESCRIBE|EXPLAIN|USE|INTO|OUTFILE|DUMPFILE|PROCEDURE|TABLE)\b",
        RegexOptions.IgnoreCase)]
    private static partial Regex ForbiddenRegex();

    // REPLACE(str, a, b) is the string function; REPLACE INTO / a bare REPLACE statement is not.
    [GeneratedRegex(@"\bREPLACE\b(?!\s*\()", RegexOptions.IgnoreCase)]
    private static partial Regex ReplaceStatementRegex();

    // SUBSTRING(x FROM 1 FOR 2) uses FOR; only the locking read FOR UPDATE / FOR SHARE is refused.
    [GeneratedRegex(@"\bFOR\s+(UPDATE|SHARE)\b", RegexOptions.IgnoreCase)]
    private static partial Regex LockingReadRegex();

    // These are functions even without parentheses.
    [GeneratedRegex(@"\b(CURRENT_USER|SESSION_USER|SYSTEM_USER)\b", RegexOptions.IgnoreCase)]
    private static partial Regex SessionUserRegex();

    // A name (bare or `quoted`) directly followed by "(" is a function call.
    [GeneratedRegex(@"(?<![\w$])(`(?:[^`]|``)+`|[A-Za-z_][\w$]*)\s*\(")]
    private static partial Regex CallRegex();

    // Same list as the engine's DENIED_FUNCTIONS: files, sleeping and CPU burners, locks, replication waits, the session's state.
    private static readonly HashSet<string> DeniedFunctions = new(StringComparer.OrdinalIgnoreCase)
    {
        "load_file", "sleep", "benchmark", "get_lock", "release_lock", "release_all_locks", "is_free_lock",
        "is_used_lock", "master_pos_wait", "source_pos_wait", "wait_for_executed_gtid_set",
        "wait_until_sql_thread_after_gtids", "connection_id", "found_rows", "last_insert_id", "row_count",
        "user", "current_user", "session_user", "system_user", "name_const",
    };

    private static readonly string[] DeniedPrefixes = ["sys_", "ps_"];

    public static bool IsDeniedFunction(string name) =>
        DeniedFunctions.Contains(name) ||
        DeniedPrefixes.Any(p => name.StartsWith(p, StringComparison.OrdinalIgnoreCase));

    public (bool IsValid, string Message) Validate(string sql)
    {
        if (string.IsNullOrWhiteSpace(sql))
            return (false, "SQL query is empty.");

        if (!MySqlSqlLexer.TrySanitize(sql, keepQuotedIdentifiers: false, out var blanked, out var refusal))
            return (false, refusal!);

        var code = blanked.Trim().TrimEnd(';').Trim();

        if (code.Length == 0)
            return (false, "SQL query is empty.");

        if (code.Contains(';'))
            return (false, "Only a single SQL statement is permitted.");

        // User variables (@x) and system variables (@@x) can set state and read server settings.
        if (code.Contains('@'))
            return (false, "Variables (@name) are not allowed in generated SQL.");

        if (ForbiddenRegex().Match(code) is { Success: true } keyword)
            return (false, $"Query contains a forbidden keyword: {keyword.Value.ToUpperInvariant()}.");

        if (ReplaceStatementRegex().IsMatch(code))
            return (false, "Query contains a forbidden keyword: REPLACE.");

        if (LockingReadRegex().Match(code) is { Success: true } locking)
            return (false, $"Query contains a forbidden clause: {Regex.Replace(locking.Value.ToUpperInvariant(), @"\s+", " ")}.");

        // The statement must start with SELECT or WITH, possibly inside parentheses ((SELECT ...) UNION (SELECT ...)).
        var head = code.TrimStart('(', ' ', '\t', '\r', '\n');
        if (!head.StartsWith("SELECT", StringComparison.OrdinalIgnoreCase) &&
            !head.StartsWith("WITH", StringComparison.OrdinalIgnoreCase))
            return (false, "Only SELECT queries are permitted.");

        if (SessionUserRegex().Match(code) is { Success: true } sessionUser)
            return (false, $"Function {sessionUser.Value.ToLowerInvariant()}() is not allowed in generated SQL.");

        // Function names may be `quoted`, so keep quoted names here.
        MySqlSqlLexer.TrySanitize(sql, keepQuotedIdentifiers: true, out var withIdentifiers, out _);
        foreach (Match call in CallRegex().Matches(withIdentifiers))
        {
            var name = call.Groups[1].Value.Trim('`').Replace("``", "`");
            if (IsDeniedFunction(name))
                return (false, $"Function {name}() is not allowed in generated SQL.");
        }

        return (true, "Valid");
    }

    public string EnsureLimit(string sql, int limit = 100)
    {
        var query = sql.Trim().TrimEnd(';').TrimEnd();

        // A LIMIT inside a literal or a comment must not count as the query's own. If the text cannot be read, add one anyway.
        var hasLimit = MySqlSqlLexer.TrySanitize(query, keepQuotedIdentifiers: false, out var blanked, out _)
                       && LimitRegex().IsMatch(blanked);
        if (hasLimit) return $"{query};";

        // A trailing line comment would swallow the LIMIT, so it goes on a line of its own.
        var separator = query.Contains('#') || query.Contains("--", StringComparison.Ordinal) ? "\n" : " ";
        return $"{query}{separator}LIMIT {limit};";
    }
}
