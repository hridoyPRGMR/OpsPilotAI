using System.Globalization;

namespace OpsPilotAI.Features.Query.Services;

/// <summary>
/// One-line description of a result. Every number in it is read from the rows or counted by
/// code, never produced by a language model, so the summary cannot state a figure the data does
/// not contain. Masked columns are strings, so they never reach the arithmetic.
/// </summary>
public static class ResultSummarizer
{
    private const int LabelLength = 40;

    public static string Summarize(IReadOnlyList<object> rows, bool truncated = false)
    {
        if (rows.Count == 0)
            return "No rows matched.";

        var data = rows.OfType<IDictionary<string, object?>>().ToList();
        if (data.Count == 0)
            return Rows(rows.Count, truncated);

        var columns = data[0].Keys.ToList();
        if (data.Count == 1 && columns.Count == 1)
            return $"{Humanize(columns[0])}: {Show(data[0][columns[0]])}";

        var numeric = columns.Where(c => IsNumericColumn(data, c)).ToList();
        var label = columns.FirstOrDefault(c => !numeric.Contains(c) && IsLabelColumn(data, c));
        var head = Rows(data.Count, truncated);

        if (numeric.Count == 0)
            return head;

        var measure = numeric[0];
        var values = data.Select(r => ToDecimal(r[measure])).Where(v => v.HasValue).Select(v => v!.Value).ToList();
        if (values.Count == 0)
            return head;

        var summary = $"{head} {Humanize(measure)}: sum {Show(values.Sum())}, average {Show(Math.Round(values.Average(), 2))}.";
        if (label is not null && values.Count > 1)
        {
            var top = data.Where(r => ToDecimal(r[measure]).HasValue).MaxBy(r => ToDecimal(r[measure])!.Value)!;
            summary += $" Highest: {Clip(Show(top[label]))} ({Show(ToDecimal(top[measure])!.Value)}).";
        }
        return summary;
    }

    private static string Rows(int count, bool truncated) =>
        $"{count} row{(count == 1 ? "" : "s")}{(truncated ? " (more exist; the result was capped)" : "")}.";

    private static bool IsNumericColumn(List<IDictionary<string, object?>> data, string column)
    {
        var seen = false;
        foreach (var row in data)
        {
            var value = row[column];
            if (value is null) continue;
            if (!IsNumber(value)) return false;
            seen = true;
        }
        return seen;
    }

    private static bool IsLabelColumn(List<IDictionary<string, object?>> data, string column) =>
        data.All(r => r[column] is null or string or Guid or DateTime or DateOnly or DateTimeOffset) &&
        data.Any(r => r[column] is not null && !ResultMasker.MaskText.Equals(r[column]));

    private static bool IsNumber(object value) =>
        value is byte or sbyte or short or ushort or int or uint or long or ulong or float or double or decimal;

    private static decimal? ToDecimal(object? value)
    {
        if (value is null || !IsNumber(value)) return null;
        try { return Convert.ToDecimal(value, CultureInfo.InvariantCulture); }
        catch (OverflowException) { return null; }
    }

    private static string Show(object? value) => value switch
    {
        null => "none",
        decimal d => (d.Scale > 4 ? Math.Round(d, 2) : d).ToString(CultureInfo.InvariantCulture),
        DateTime dt => dt.ToString("yyyy-MM-dd HH:mm", CultureInfo.InvariantCulture),
        DateOnly d => d.ToString("yyyy-MM-dd", CultureInfo.InvariantCulture),
        IFormattable f => f.ToString(null, CultureInfo.InvariantCulture),
        _ => value.ToString() ?? ""
    };

    private static string Clip(string text) => text.Length <= LabelLength ? text : text[..(LabelLength - 1)] + "…";

    private static string Humanize(string column) =>
        string.IsNullOrEmpty(column) ? column : char.ToUpperInvariant(column[0]) + column[1..].Replace('_', ' ');
}
