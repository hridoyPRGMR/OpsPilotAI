using System.Text.RegularExpressions;
using OpsPilotAI.Features.Query.Services;

namespace OpsPilotAI.Infrastructure.Dialects.SqlServer;

/// <summary>
/// SQL Server's check that SQL is a single, read-only SELECT/WITH query that calls no dangerous function.
///
/// The AI engine applies a parser-based check first (ai-engine/.../dialects/mssql/guard.py, built on sqlglot). This is
/// the gateway's own, independent scan: it has no parser, only a lexer, and works on a view of the text with strings,
/// quoted names and comments blanked out. It is deliberately conservative. T-SQL needs no separator between statements
/// (<c>SELECT 1 DELETE FROM t</c> is two), so the forbidden keywords are refused anywhere, not only at the start.
/// The real barriers are the transaction that is always rolled back, the time limit and a login that can only read
/// (<c>db_datareader</c>). The function lists mirror the engine's (DENIED_FUNCTIONS / DENIED_PREFIXES in guard.py):
/// keep them in sync.
/// </summary>
public sealed partial class SqlServerSqlValidator : ISqlValidatorService
{
    // Statements and clauses that are not a plain read. T-SQL has no statement separator, so these are refused anywhere
    // in the text: SELECT 1 DELETE ... has no ";" to stop at. INTO is SELECT ... INTO (it creates a table).
    [GeneratedRegex(
        @"\b(INSERT|UPDATE|DELETE|MERGE|DROP|ALTER|TRUNCATE|CREATE|RENAME|GRANT|REVOKE|DENY|EXEC|EXECUTE|DECLARE|SET|USE|" +
        @"BACKUP|RESTORE|KILL|SHUTDOWN|RECONFIGURE|DBCC|WAITFOR|BULK|INTO|OUTPUT|READTEXT|WRITETEXT|UPDATETEXT|BEGIN|COMMIT|" +
        @"ROLLBACK|SAVE|TRAN|TRANSACTION|PRINT|RAISERROR|THROW|RETURN|GOTO|WHILE|IF|OPEN|CLOSE|DEALLOCATE|CHECKPOINT|" +
        @"REVERT|SETUSER)\b",
        RegexOptions.IgnoreCase)]
    private static partial Regex ForbiddenRegex();

    // Table hints that take locks beyond a plain read. Everything else in WITH (...) (NOLOCK, INDEX ...) only reads.
    [GeneratedRegex(@"\b(UPDLOCK|XLOCK|TABLOCKX|HOLDLOCK)\b", RegexOptions.IgnoreCase)]
    private static partial Regex LockHintRegex();

    // NEXT VALUE FOR draws from a sequence: it changes state even in a SELECT.
    [GeneratedRegex(@"\bNEXT\s+VALUE\s+FOR\b", RegexOptions.IgnoreCase)]
    private static partial Regex SequenceRegex();

    // These are functions even without parentheses.
    [GeneratedRegex(@"\b(CURRENT_USER|SESSION_USER|SYSTEM_USER|USER)\b", RegexOptions.IgnoreCase)]
    private static partial Regex SessionUserRegex();

    // A possibly qualified name: [a].b."c" ... with a "(" after it when it is a call.
    [GeneratedRegex(
        @"(?<![\w$@#])(?<name>(?:\[(?:[^\]]|\]\])+\]|""(?:[^""]|"""")+""|[A-Za-z_][\w$@#]*)" +
        @"(?:\s*\.\s*(?:\[(?:[^\]]|\]\])+\]|""(?:[^""]|"""")+""|[A-Za-z_][\w$@#]*))*)(?<call>\s*\()?")]
    private static partial Regex NameRegex();

    // "a..b": the schema left out, which is still a name in another database.
    [GeneratedRegex(@"\.\s*\.")]
    private static partial Regex EmptyPartRegex();

    // The old catalog views that resolve from any database without a "sys." in front of them.
    private static readonly HashSet<string> CompatibilityViews = new(StringComparer.OrdinalIgnoreCase)
    {
        "sysobjects", "syscolumns", "sysindexes", "sysindexkeys", "sysusers", "syslogins", "sysxlogins", "sysdatabases",
        "sysprocesses", "sysservers", "syscomments", "sysdepends", "sysconfigures", "syscurconfigs", "syslockinfo",
        "syspermissions", "sysreferences", "sysfiles", "sysfilegroups", "systypes", "sysmessages", "sysoledbusers",
        "sysremotelogins", "sysproperties", "sysforeignkeys", "sysconstraints", "syscacheobjects", "sysaltfiles",
        "syscharsets", "syscursors", "sysdevices", "syslanguages", "sysmembers", "sysprotects", "sysfulltextcatalogs",
    };

    private static readonly HashSet<string> SystemNames = new(StringComparer.OrdinalIgnoreCase)
    {
        "sys", "information_schema", "master", "tempdb", "msdb", "model",
    };

    // Same list as the engine's DENIED_FUNCTIONS: files and other servers, the session's identity and state, sequences.
    private static readonly HashSet<string> DeniedFunctions = new(StringComparer.OrdinalIgnoreCase)
    {
        "openrowset", "opendatasource", "openquery", "openxml", "suser_sname", "suser_name", "suser_sid", "system_user",
        "session_user", "current_user", "user_name", "user_id", "original_login", "host_name", "host_id", "app_name",
        "db_name", "connectionproperty", "serverproperty", "permissions", "has_perms_by_name", "is_member",
        "is_srvrolemember", "scope_identity", "ident_current", "context_info", "cursor_status", "error_message",
        "trigger_nestlevel", "xact_state", "rowcount_big", "object_name", "newsequentialid",
    };

    private static readonly string[] DeniedPrefixes = ["xp_", "sp_", "fn_", "dm_", "sys_"];

    public static bool IsDeniedFunction(string name) =>
        DeniedFunctions.Contains(name) ||
        DeniedPrefixes.Any(p => name.StartsWith(p, StringComparison.OrdinalIgnoreCase));

    public (bool IsValid, string Message) Validate(string sql)
    {
        if (string.IsNullOrWhiteSpace(sql))
            return (false, "SQL query is empty.");

        if (!SqlServerSqlLexer.TrySanitize(sql, keepQuotedIdentifiers: false, out var blanked, out var refusal))
            return (false, refusal!);

        var code = blanked.Trim().TrimEnd(';').Trim();

        if (code.Length == 0)
            return (false, "SQL query is empty.");

        if (code.Contains(';'))
            return (false, "Only a single SQL statement is permitted.");

        // Variables (@x, @@ROWCOUNT) can hold state and read the server's settings; temporary tables (#t) are session state.
        if (code.Contains('@'))
            return (false, "Variables (@name) are not allowed in generated SQL.");
        if (code.Contains('#'))
            return (false, "Temporary tables (#name) are not allowed in generated SQL.");

        if (ForbiddenRegex().Match(code) is { Success: true } keyword)
            return (false, $"Query contains a forbidden keyword: {keyword.Value.ToUpperInvariant()}.");

        if (LockHintRegex().Match(code) is { Success: true } hint)
            return (false, $"Query contains a forbidden table hint: {hint.Value.ToUpperInvariant()}.");

        if (SequenceRegex().IsMatch(code))
            return (false, "Query contains a forbidden clause: NEXT VALUE FOR.");

        // The statement must start with SELECT or WITH, possibly inside parentheses ((SELECT ...) UNION (SELECT ...)).
        var head = code.TrimStart('(', ' ', '\t', '\r', '\n');
        if (!head.StartsWith("SELECT", StringComparison.OrdinalIgnoreCase) &&
            !head.StartsWith("WITH", StringComparison.OrdinalIgnoreCase))
            return (false, "Only SELECT queries are permitted.");

        if (SessionUserRegex().Match(code) is { Success: true } sessionUser)
            return (false, $"Function {sessionUser.Value.ToLowerInvariant()}() is not allowed in generated SQL.");

        // Names may be [quoted], so keep quoted names from here on.
        SqlServerSqlLexer.TrySanitize(sql, keepQuotedIdentifiers: true, out var withIdentifiers, out _);
        if (EmptyPartRegex().IsMatch(withIdentifiers))
            return (false, "Names with a left-out part (db..table) are not allowed; name the table, and the schema if needed.");

        foreach (Match match in NameRegex().Matches(withIdentifiers))
        {
            var parts = SplitName(match.Groups["name"].Value);
            if (parts.Count >= 3)
                return (false, "Names with three or more parts (database.schema.table, linked servers) are not allowed.");
            if (parts.Count == 2 && SystemNames.Contains(parts[0]))
                return (false, $"The system catalog ({parts[0]}) is not available to generated SQL.");
            if (parts.Count == 1 && CompatibilityViews.Contains(parts[0]))
                return (false, $"The system catalog ({parts[0]}) is not available to generated SQL.");
            if (match.Groups["call"].Success && IsDeniedFunction(parts[^1]))
                return (false, $"Function {parts[^1]}() is not allowed in generated SQL.");
        }

        return (true, "Valid");
    }

    /// <summary>
    /// <c>a.[b.c]."d"</c> → a, b.c, d. Splits on the dots outside quotes and removes the quotes.
    /// </summary>
    internal static List<string> SplitName(string name)
    {
        var parts = new List<string>();
        var i = 0;
        while (i < name.Length)
        {
            while (i < name.Length && (char.IsWhiteSpace(name[i]) || name[i] == '.')) i++;
            if (i >= name.Length) break;
            if (name[i] is '[' or '"')
            {
                var close = name[i] == '[' ? ']' : '"';
                var sb = new System.Text.StringBuilder();
                i++;
                while (i < name.Length)
                {
                    if (name[i] == close)
                    {
                        if (i + 1 < name.Length && name[i + 1] == close) { sb.Append(close); i += 2; continue; }
                        i++;
                        break;
                    }
                    sb.Append(name[i++]);
                }
                parts.Add(sb.ToString());
            }
            else
            {
                var start = i;
                while (i < name.Length && name[i] != '.' && !char.IsWhiteSpace(name[i])) i++;
                parts.Add(name[start..i]);
            }
        }
        return parts;
    }

    /// <summary>
    /// Puts <c>TOP (n)</c> on the query when it has no limit of its own. T-SQL has no LIMIT: the row cap goes right after
    /// the main SELECT (and DISTINCT / ALL). A query that already has TOP, OFFSET / FETCH, or a set operation at its top
    /// level is left as it is: the executor stops reading at MaxRows whatever the query says.
    /// </summary>
    public string EnsureLimit(string sql, int limit = 100)
    {
        var query = sql.Trim().TrimEnd(';').TrimEnd();

        if (!SqlServerSqlLexer.TrySanitize(query, keepQuotedIdentifiers: false, out var blanked, out _))
            return $"{query};";

        // Walk the text once, tracking parentheses, to find the first SELECT at depth 0 and any top-level limit or set operation.
        var depth = 0;
        var selectEnd = -1;
        var limited = false;
        foreach (Match token in TokenRegex().Matches(blanked))
        {
            var text = token.Value;
            if (text == "(") { depth++; continue; }
            if (text == ")") { depth = Math.Max(0, depth - 1); continue; }
            if (depth != 0) continue;
            switch (text.ToUpperInvariant())
            {
                case "SELECT" when selectEnd < 0:
                    selectEnd = SkipModifiers(blanked, token.Index + token.Length);
                    break;
                case "TOP" or "OFFSET" or "FETCH" or "UNION" or "INTERSECT" or "EXCEPT":
                    limited = true;
                    break;
            }
        }

        if (limited || selectEnd < 0) return $"{query};";
        return $"{query[..selectEnd]} TOP ({limit}){query[selectEnd..]};";
    }

    [GeneratedRegex(@"[()]|[A-Za-z_][\w$]*")]
    private static partial Regex TokenRegex();

    /// <summary>The position after DISTINCT or ALL when one follows the SELECT, otherwise right after the SELECT.</summary>
    private static int SkipModifiers(string blanked, int position)
    {
        var match = Regex.Match(blanked[position..], @"^\s*(DISTINCT|ALL)\b", RegexOptions.IgnoreCase);
        return match.Success ? position + match.Length : position;
    }
}
