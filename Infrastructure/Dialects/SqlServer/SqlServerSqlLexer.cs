using System.Text;

namespace OpsPilotAI.Infrastructure.Dialects.SqlServer;

/// <summary>
/// Just enough T-SQL lexing to scan a query for keywords and function calls without being fooled by text that is data
/// (string literals, quoted names, comments), and to REFUSE text that SQL Server would read differently from a parser:
/// comments nest in T-SQL (<c>/* a /* b */ c */</c> is one comment), and a scanner that does not nest would think the
/// code resumes after the first <c>*/</c>. A comment inside a comment is therefore refused, as is a comment that never ends.
///
/// T-SQL's rules (the executor pins QUOTED_IDENTIFIER ON): strings use ' with a doubled quote as the only escape (no
/// backslash), names use [brackets] (a doubled ] is an escaped one) or "double quotes", and comments are <c>--</c> to the
/// end of the line and <c>/* */</c>.
///
/// The result has the same length as the input, so a position in it is a position in the original: blanked text becomes
/// spaces (line breaks are kept).
/// </summary>
public static class SqlServerSqlLexer
{
    public static bool TrySanitize(string sql, bool keepQuotedIdentifiers, out string text, out string? refusal)
    {
        var output = new StringBuilder(sql.Length);
        refusal = null;
        var i = 0;
        while (i < sql.Length)
        {
            var c = sql[i];

            if (c == '-' && Peek(sql, i + 1) == '-')
            {
                var end = i;
                while (end < sql.Length && sql[end] != '\n') end++;
                Blank(output, sql, i, end);
                i = end;
            }
            else if (c == '/' && Peek(sql, i + 1) == '*')
            {
                var end = sql.IndexOf("*/", i + 2, StringComparison.Ordinal);
                if (end < 0)
                {
                    text = string.Empty;
                    refusal = "A /* comment is never closed.";
                    return false;
                }
                if (sql.IndexOf("/*", i + 2, end - (i + 2), StringComparison.Ordinal) >= 0)
                {
                    text = string.Empty;
                    refusal = "Nested /* comments are not allowed.";
                    return false;
                }
                Blank(output, sql, i, end + 2);
                i = end + 2;
            }
            else if (c == '\'')
            {
                var end = SkipQuoted(sql, i, '\'');
                Blank(output, sql, i, end);
                i = end;
            }
            else if (c is '[' or '"')
            {
                var end = SkipQuoted(sql, i, c == '[' ? ']' : '"');
                if (keepQuotedIdentifiers)
                    output.Append(sql, i, end - i);
                else
                    Blank(output, sql, i, end);
                i = end;
            }
            else
            {
                output.Append(c);
                i++;
            }
        }
        text = output.ToString();
        return true;
    }

    private static char Peek(string s, int index) => index < s.Length ? s[index] : '\0';

    private static void Blank(StringBuilder output, string sql, int from, int to)
    {
        for (var k = from; k < to; k++)
            output.Append(sql[k] is '\n' or '\r' ? sql[k] : ' ');
    }

    /// <summary>Index just past the closing quote (a doubled closing quote is an escaped one). Unterminated: the end of the text.</summary>
    private static int SkipQuoted(string s, int start, char close)
    {
        var i = start + 1;
        while (i < s.Length)
        {
            if (s[i] == close)
            {
                if (Peek(s, i + 1) == close) { i += 2; continue; }
                return i + 1;
            }
            i++;
        }
        return s.Length;
    }
}
