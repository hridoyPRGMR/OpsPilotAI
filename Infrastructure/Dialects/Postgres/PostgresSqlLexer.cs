using System.Text;

namespace OpsPilotAI.Infrastructure.Dialects.Postgres;

/// <summary>
/// Just enough PostgreSQL lexing to scan a query for keywords and function calls without being
/// fooled by text that is data: string literals, quoted identifiers, dollar-quoted strings and
/// comments. A value such as <c>WHERE status = 'delete'</c> must not look like a DELETE.
/// </summary>
public static class PostgresSqlLexer
{
    /// <summary>
    /// Returns the SQL with string literals and comments blanked out (replaced by spaces). Quoted
    /// identifiers are kept (their quotes included) when <paramref name="keepQuotedIdentifiers"/>
    /// is true, otherwise blanked too. An unterminated literal or comment blanks to the end.
    /// </summary>
    public static string Sanitize(string sql, bool keepQuotedIdentifiers)
    {
        var output = new StringBuilder(sql.Length);
        var i = 0;
        while (i < sql.Length)
        {
            var c = sql[i];

            if (c == '-' && Peek(sql, i + 1) == '-')
            {
                while (i < sql.Length && sql[i] != '\n') i++;
                output.Append(' ');
            }
            else if (c == '/' && Peek(sql, i + 1) == '*')
            {
                var depth = 1;
                i += 2;
                while (i < sql.Length && depth > 0)
                {
                    if (sql[i] == '/' && Peek(sql, i + 1) == '*') { depth++; i += 2; }
                    else if (sql[i] == '*' && Peek(sql, i + 1) == '/') { depth--; i += 2; }
                    else i++;
                }
                output.Append(' ');
            }
            else if (c == '\'')
            {
                // E'...' strings also allow backslash escapes.
                var escapes = i > 0 && (sql[i - 1] is 'E' or 'e') && (i < 2 || !IsIdentChar(sql[i - 2]));
                i = SkipQuoted(sql, i, '\'', escapes);
                output.Append(' ');
            }
            else if (c == '"')
            {
                var end = SkipQuoted(sql, i, '"', backslashEscapes: false);
                if (keepQuotedIdentifiers)
                    output.Append(sql, i, end - i);
                else
                    output.Append(' ');
                i = end;
            }
            else if (c == '$' && TryDollarTag(sql, i, out var tag))
            {
                var close = sql.IndexOf(tag, i + tag.Length, StringComparison.Ordinal);
                i = close < 0 ? sql.Length : close + tag.Length;
                output.Append(' ');
            }
            else
            {
                output.Append(c);
                i++;
            }
        }
        return output.ToString();
    }

    private static char Peek(string s, int index) => index < s.Length ? s[index] : '\0';

    private static bool IsIdentChar(char c) => char.IsLetterOrDigit(c) || c is '_' or '$';

    /// <summary>Index just past the closing quote (doubled quotes are escapes).</summary>
    private static int SkipQuoted(string s, int start, char quote, bool backslashEscapes)
    {
        var i = start + 1;
        while (i < s.Length)
        {
            if (backslashEscapes && s[i] == '\\') { i += 2; continue; }
            if (s[i] == quote)
            {
                if (Peek(s, i + 1) == quote) { i += 2; continue; }
                return i + 1;
            }
            i++;
        }
        return s.Length;
    }

    /// <summary>Matches an opening dollar-quote tag such as $$ or $body$ (not a parameter like $1).</summary>
    private static bool TryDollarTag(string s, int start, out string tag)
    {
        tag = string.Empty;
        // A $ inside an identifier (foo$bar) is part of the name, not a quote.
        if (start > 0 && IsIdentChar(s[start - 1])) return false;
        var i = start + 1;
        while (i < s.Length && (char.IsLetter(s[i]) || s[i] == '_' || (i > start + 1 && char.IsDigit(s[i])))) i++;
        if (i >= s.Length || s[i] != '$') return false;
        tag = s[start..(i + 1)];
        return true;
    }
}
