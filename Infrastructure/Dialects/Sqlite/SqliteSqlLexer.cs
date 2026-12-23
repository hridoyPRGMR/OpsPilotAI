using System.Text;

namespace OpsPilotAI.Infrastructure.Dialects.Sqlite;

/// <summary>
/// Just enough SQLite lexing to scan a query for keywords and function calls without being fooled by text that is
/// data: string literals, quoted identifiers and comments. SQLite quotes names three ways ("x", `x`, [x]) and has no
/// dollar-quoting; a block comment does not nest and an unterminated one runs to the end of the text.
/// </summary>
public static class SqliteSqlLexer
{
    /// <summary>
    /// The SQL with string literals and comments blanked out (replaced by a space). Quoted identifiers are kept when
    /// <paramref name="keepQuotedIdentifiers"/> is true (quotes included), otherwise blanked too.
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
                var close = sql.IndexOf("*/", i + 2, StringComparison.Ordinal);
                i = close < 0 ? sql.Length : close + 2;
                output.Append(' ');
            }
            else if (c == '\'')
            {
                i = SkipQuoted(sql, i, '\'');
                output.Append(' ');
            }
            else if (c is '"' or '`' or '[')
            {
                var end = c == '[' ? SkipBracket(sql, i) : SkipQuoted(sql, i, c);
                if (keepQuotedIdentifiers) output.Append(sql, i, end - i);
                else output.Append(' ');
                i = end;
            }
            else
            {
                output.Append(c);
                i++;
            }
        }
        return output.ToString();
    }

    /// <summary>Removes the quotes from one quoted or bare name: <c>"a""b"</c> becomes <c>a"b</c>.</summary>
    public static string Unquote(string name)
    {
        if (name.Length >= 2 && name[0] is '"' or '`' && name[^1] == name[0])
            return name[1..^1].Replace(new string(name[0], 2), name[0].ToString());
        if (name.Length >= 2 && name[0] == '[' && name[^1] == ']') return name[1..^1];
        return name;
    }

    private static char Peek(string s, int index) => index < s.Length ? s[index] : '\0';

    /// <summary>Index just past the closing quote (a doubled quote is an escape).</summary>
    private static int SkipQuoted(string s, int start, char quote)
    {
        var i = start + 1;
        while (i < s.Length)
        {
            if (s[i] == quote)
            {
                if (Peek(s, i + 1) == quote) { i += 2; continue; }
                return i + 1;
            }
            i++;
        }
        return s.Length;
    }

    private static int SkipBracket(string s, int start)
    {
        var close = s.IndexOf(']', start + 1);
        return close < 0 ? s.Length : close + 1;
    }
}
