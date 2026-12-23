using System.Text;

namespace OpsPilotAI.Infrastructure.Dialects.MySql;

/// <summary>
/// Just enough MySQL lexing to scan a query for keywords and function calls without being fooled by text that is data
/// (string literals, quoted names, comments), and to REFUSE text that MySQL would read differently from a parser:
/// <c>/*! ... */</c> (and MariaDB's <c>/*M! ... */</c>) is executed by the server although it looks like a comment, and a
/// comment inside a comment ends at the first <c>*/</c> in MySQL but is nested for many parsers.
///
/// MySQL's rules (default sql_mode, which the executor pins): strings use ' or " with backslash escapes and doubled
/// quotes; names use backticks with doubled backticks; comments are <c>#</c> to the end of the line, <c>--</c> followed by
/// white space or a control character (otherwise it is two minus signs), and <c>/* */</c>.
/// </summary>
public static class MySqlSqlLexer
{
    /// <summary>
    /// The SQL with string literals and comments replaced by spaces, or a reason the text must be refused. Backtick names
    /// are kept (quotes included) when <paramref name="keepQuotedIdentifiers"/> is true, otherwise blanked too.
    /// An unterminated literal blanks to the end; an unterminated comment is refused.
    /// </summary>
    public static bool TrySanitize(string sql, bool keepQuotedIdentifiers, out string text, out string? refusal)
    {
        var output = new StringBuilder(sql.Length);
        refusal = null;
        var i = 0;
        while (i < sql.Length)
        {
            var c = sql[i];

            if (c == '#')
            {
                while (i < sql.Length && sql[i] != '\n') i++;
                output.Append(' ');
            }
            else if (c == '-' && Peek(sql, i + 1) == '-' && IsCommentStart(sql, i + 2))
            {
                while (i < sql.Length && sql[i] != '\n') i++;
                output.Append(' ');
            }
            else if (c == '/' && Peek(sql, i + 1) == '*')
            {
                if (Peek(sql, i + 2) == '!' || (Peek(sql, i + 2) == 'M' && Peek(sql, i + 3) == '!'))
                {
                    text = string.Empty;
                    refusal = "Executable comments (/*! ... */) are not allowed.";
                    return false;
                }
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
                i = end + 2;
                output.Append(' ');
            }
            else if (c is '\'' or '"')
            {
                i = SkipQuoted(sql, i, c, backslashEscapes: true);
                output.Append(' ');
            }
            else if (c == '`')
            {
                var end = SkipQuoted(sql, i, '`', backslashEscapes: false);
                if (keepQuotedIdentifiers)
                    output.Append(sql, i, end - i);
                else
                    output.Append(' ');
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

    /// <summary>"-- " starts a comment only when white space, a control character or the end of the text follows.</summary>
    private static bool IsCommentStart(string s, int index) =>
        index >= s.Length || char.IsWhiteSpace(s[index]) || char.IsControl(s[index]);

    /// <summary>Index just past the closing quote (a doubled quote is an escaped one).</summary>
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
}
