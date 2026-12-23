using System.Text.RegularExpressions;
using OpsPilotAI.Features.Query.Services;

namespace OpsPilotAI.Infrastructure.Dialects.Sqlite;

/// <summary>
/// SQLite's check that SQL is a single, read-only SELECT/WITH query that calls no dangerous function.
///
/// The AI engine applies a stricter check (a parser, and SQLite's own compiler under an authorizer) before it returns
/// SQL; this is the gateway's own scan so the backend never trusts an upstream service blindly. It has no SQL parser,
/// so it works on a sanitised view of the text (literals, quoted names and comments blanked out) and is deliberately
/// conservative. The real barriers are the read-only connection and the authorizer in <see cref="SqliteQueryExecutor"/>.
/// The function rules mirror the engine's: keep them in sync.
/// </summary>
public sealed partial class SqliteSqlValidator : ISqlValidatorService
{
    [GeneratedRegex(@"\bLIMIT\b", RegexOptions.IgnoreCase)]
    private static partial Regex LimitRegex();

    // REPLACE is also a harmless string function, so it is refused only when it is not a call.
    [GeneratedRegex(
        @"\b(INSERT|UPDATE|DELETE|DROP|ALTER|CREATE|ATTACH|DETACH|PRAGMA|VACUUM|REINDEX|ANALYZE|" +
        @"BEGIN|COMMIT|ROLLBACK|SAVEPOINT|RELEASE|EXPLAIN|REPLACE(?!\s*\())\b",
        RegexOptions.IgnoreCase)]
    private static partial Regex ForbiddenRegex();

    // A name (bare or quoted) directly followed by "(" is a function call.
    [GeneratedRegex("""(?<![\w$])("(?:[^"]|"")+"|`(?:[^`]|``)+`|\[[^\]]+\]|[A-Za-z_][\w$]*)\s*\(""")]
    private static partial Regex CallRegex();

    // Any name, to catch a table-valued function used without parentheses (FROM pragma_table_info).
    [GeneratedRegex("""("(?:[^"]|"")+"|`(?:[^`]|``)+`|\[[^\]]+\]|[A-Za-z_][\w$]*)""")]
    private static partial Regex NameRegex();

    public static readonly IReadOnlySet<string> DeniedFunctions = new HashSet<string>(StringComparer.OrdinalIgnoreCase)
    {
        "load_extension", "readfile", "writefile", "edit", "fts3_tokenizer", "zeroblob", "randomblob", "sqlite_log",
    };

    public static bool IsDeniedFunction(string name) =>
        DeniedFunctions.Contains(name) || name.StartsWith("pragma_", StringComparison.OrdinalIgnoreCase);

    public (bool IsValid, string Message) Validate(string sql)
    {
        if (string.IsNullOrWhiteSpace(sql))
            return (false, "SQL query is empty.");

        var code = SqliteSqlLexer.Sanitize(sql, keepQuotedIdentifiers: false).Trim().TrimEnd(';').Trim();

        if (code.Contains(';'))
            return (false, "Only a single SQL statement is permitted.");

        if (ForbiddenRegex().Match(code) is { Success: true } match)
            return (false, $"Query contains a forbidden keyword: {match.Value.ToUpperInvariant()}.");

        if (!code.StartsWith("SELECT", StringComparison.OrdinalIgnoreCase) &&
            !code.StartsWith("WITH", StringComparison.OrdinalIgnoreCase) &&
            !code.StartsWith("VALUES", StringComparison.OrdinalIgnoreCase) &&
            !code.StartsWith('('))
            return (false, "Only SELECT queries are permitted.");

        // Function names may be quoted ("readfile"(...)), so keep quoted names here.
        var withNames = SqliteSqlLexer.Sanitize(sql, keepQuotedIdentifiers: true);
        foreach (Match call in CallRegex().Matches(withNames))
        {
            var name = SqliteSqlLexer.Unquote(call.Groups[1].Value);
            if (IsDeniedFunction(name))
                return (false, $"Function {name}() is not allowed in generated SQL.");
        }
        foreach (Match name in NameRegex().Matches(withNames))
        {
            var text = SqliteSqlLexer.Unquote(name.Value);
            if (text.StartsWith("pragma_", StringComparison.OrdinalIgnoreCase))
                return (false, $"{text} is not allowed in generated SQL.");
        }

        return (true, "Valid");
    }

    public string EnsureLimit(string sql, int limit = 100)
    {
        var query = sql.Trim().TrimEnd(';').TrimEnd();

        // A LIMIT inside a literal or a comment must not count as the query's own.
        return LimitRegex().IsMatch(SqliteSqlLexer.Sanitize(query, keepQuotedIdentifiers: false))
            ? $"{query};"
            : $"{query} LIMIT {limit};";
    }
}
