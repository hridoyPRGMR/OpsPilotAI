using System.Globalization;
using System.Text;
using System.Text.RegularExpressions;

namespace OpsPilotAI.Features.Library;

public enum ParamType { Text, Number, Date }

/// <summary>A constant found in a SQL text: a quoted string or a number (never a LIMIT/OFFSET count).</summary>
public sealed record SqlLiteral(int Index, int Start, int Length, string Value, ParamType Suggested, string Context);

/// <summary>A value was missing or did not fit its parameter's type. The message is safe to show.</summary>
public sealed class TemplateException(string message) : Exception(message);

/// <summary>
/// Turns constants in a validated SQL text into named placeholders (<c>{{name}}</c>) and back.
/// Values are never concatenated as typed: text is quoted, numbers and dates are parsed first, and the
/// rendered SQL still goes through the engine guard and the gateway validator before it runs.
/// </summary>
public static partial class SqlTemplates
{
    public const int MaxTextLength = 200;

    [GeneratedRegex("^[a-z][a-z0-9_]{0,30}$")]
    public static partial Regex NamePattern();

    [GeneratedRegex(@"\{\{([a-z][a-z0-9_]{0,30})\}\}")]
    private static partial Regex Placeholder();

    [GeneratedRegex(@"^\d{4}-\d{2}-\d{2}$")]
    private static partial Regex IsoDate();

    private static readonly HashSet<string> CountKeywords = new(StringComparer.OrdinalIgnoreCase) { "LIMIT", "OFFSET", "FETCH", "BY" }; // BY: ORDER BY 1 / GROUP BY 1 are positions

    public static IReadOnlyList<SqlLiteral> FindLiterals(string sql)
    {
        var found = new List<SqlLiteral>();
        string lastWord = "";
        var i = 0;
        while (i < sql.Length)
        {
            var c = sql[i];
            if (c == '\'')
            {
                var start = i++;
                var text = new StringBuilder();
                while (i < sql.Length)
                {
                    if (sql[i] == '\'')
                    {
                        if (i + 1 < sql.Length && sql[i + 1] == '\'') { text.Append('\''); i += 2; continue; }
                        break;
                    }
                    text.Append(sql[i++]);
                }
                if (i >= sql.Length) break; // unterminated: leave it to the validators
                i++;
                var value = text.ToString();
                found.Add(Make(found.Count, sql, start, i - start, value, IsoDate().IsMatch(value) ? ParamType.Date : ParamType.Text));
                lastWord = "";
            }
            else if (c == '"')
            {
                i++;
                while (i < sql.Length && !(sql[i] == '"' && !(i + 1 < sql.Length && sql[i + 1] == '"'))) i += sql[i] == '"' ? 2 : 1;
                i++;
                lastWord = "";
            }
            else if (c == '-' && i + 1 < sql.Length && sql[i + 1] == '-')
            {
                while (i < sql.Length && sql[i] != '\n') i++;
            }
            else if (c == '/' && i + 1 < sql.Length && sql[i + 1] == '*')
            {
                var end = sql.IndexOf("*/", i + 2, StringComparison.Ordinal);
                i = end < 0 ? sql.Length : end + 2;
            }
            else if (char.IsLetter(c) || c == '_')
            {
                var start = i;
                while (i < sql.Length && (char.IsLetterOrDigit(sql[i]) || sql[i] == '_' || sql[i] == '$')) i++;
                lastWord = sql[start..i];
            }
            else if (char.IsDigit(c) && (i == 0 || sql[i - 1] != '.'))
            {
                var start = i;
                while (i < sql.Length && char.IsDigit(sql[i])) i++;
                if (i < sql.Length && sql[i] == '.' && i + 1 < sql.Length && char.IsDigit(sql[i + 1]))
                {
                    i++;
                    while (i < sql.Length && char.IsDigit(sql[i])) i++;
                }
                if (i < sql.Length && (sql[i] is 'e' or 'E') && i + 1 < sql.Length &&
                    (char.IsDigit(sql[i + 1]) || (sql[i + 1] is '+' or '-' && i + 2 < sql.Length && char.IsDigit(sql[i + 2]))))
                {
                    i += 2;
                    while (i < sql.Length && char.IsDigit(sql[i])) i++;
                }
                if (i < sql.Length && (char.IsLetter(sql[i]) || sql[i] == '_')) // part of a word, not a number
                {
                    while (i < sql.Length && (char.IsLetterOrDigit(sql[i]) || sql[i] == '_')) i++;
                    continue;
                }
                if (!CountKeywords.Contains(lastWord))
                    found.Add(Make(found.Count, sql, start, i - start, sql[start..i], ParamType.Number));
                lastWord = "";
            }
            else
            {
                if (!char.IsWhiteSpace(c)) lastWord = c == '(' ? lastWord : "";
                i++;
            }
        }
        return found;
    }

    private static SqlLiteral Make(int index, string sql, int start, int length, string value, ParamType type)
    {
        var from = Math.Max(0, start - 24);
        var to = Math.Min(sql.Length, start + length + 12);
        return new SqlLiteral(index, start, length, value, type, sql[from..to].Replace('\n', ' '));
    }

    /// <summary>Replaces the chosen literals (by index) with <c>{{name}}</c>.</summary>
    public static string BuildTemplate(string sql, IEnumerable<(int LiteralIndex, string Name)> picks)
    {
        if (sql.Contains("{{", StringComparison.Ordinal))
            throw new TemplateException("The SQL may not contain '{{'.");
        var literals = FindLiterals(sql);
        var chosen = picks.Select(p =>
        {
            if (p.LiteralIndex < 0 || p.LiteralIndex >= literals.Count)
                throw new TemplateException($"There is no constant number {p.LiteralIndex} in the SQL.");
            return (Literal: literals[p.LiteralIndex], p.Name);
        }).OrderBy(p => p.Literal.Start).ToList();

        var result = new StringBuilder();
        var cursor = 0;
        foreach (var (literal, name) in chosen)
        {
            result.Append(sql, cursor, literal.Start - cursor).Append("{{").Append(name).Append("}}");
            cursor = literal.Start + literal.Length;
        }
        return result.Append(sql, cursor, sql.Length - cursor).ToString();
    }

    public static IReadOnlyList<string> PlaceholdersIn(string template) =>
        [.. Placeholder().Matches(template).Select(m => m.Groups[1].Value).Distinct()];

    /// <summary>The SQL with every placeholder replaced by its value, rendered for its type.</summary>
    public static string Render(
        string template,
        IReadOnlyList<(string Name, ParamType Type, string Default)> parameters,
        IReadOnlyDictionary<string, string>? values)
    {
        var byName = parameters.ToDictionary(p => p.Name);
        return Placeholder().Replace(template, m =>
        {
            var name = m.Groups[1].Value;
            if (!byName.TryGetValue(name, out var parameter))
                throw new TemplateException($"The saved SQL uses an unknown parameter '{name}'.");
            var raw = values is not null && values.TryGetValue(name, out var given) && !string.IsNullOrWhiteSpace(given)
                ? given.Trim() : parameter.Default;
            return RenderValue(name, parameter.Type, raw);
        });
    }

    public static string RenderValue(string name, ParamType type, string raw)
    {
        switch (type)
        {
            case ParamType.Number:
                if (!decimal.TryParse(raw, NumberStyles.Number, CultureInfo.InvariantCulture, out var number))
                    throw new TemplateException($"'{name}' must be a number.");
                return number.ToString(CultureInfo.InvariantCulture);
            case ParamType.Date:
                if (!DateOnly.TryParseExact(raw, "yyyy-MM-dd", CultureInfo.InvariantCulture, DateTimeStyles.None, out var date))
                    throw new TemplateException($"'{name}' must be a date written yyyy-MM-dd.");
                return $"'{date:yyyy-MM-dd}'";
            default:
                if (raw.Length is 0 or > MaxTextLength)
                    throw new TemplateException($"'{name}' must be between 1 and {MaxTextLength} characters.");
                if (raw.Contains('\0'))
                    throw new TemplateException($"'{name}' contains an invalid character.");
                var quoted = raw.Replace("'", "''");
                // E'..' makes backslashes explicit, so the result does not depend on a server setting.
                return raw.Contains('\\') ? $"E'{quoted.Replace("\\", "\\\\")}'" : $"'{quoted}'";
        }
    }

    public static ParamType ParseType(string type) => type.ToLowerInvariant() switch
    {
        "text" => ParamType.Text,
        "number" => ParamType.Number,
        "date" => ParamType.Date,
        _ => throw new TemplateException($"Unknown parameter type '{type}' (use text, number or date)."),
    };
}
