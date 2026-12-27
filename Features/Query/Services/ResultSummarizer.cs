using System.Globalization;
using OpsPilotAI.Features.Query.Models;

namespace OpsPilotAI.Features.Query.Services;

/// <summary>
/// One-line description of a result. Every number in it is read from the rows or counted by
/// code, never produced by a language model, so the summary cannot state a figure the data does
/// not contain. Masked columns are strings, so they never reach the arithmetic.
/// </summary>
public static class ResultSummarizer
{
    private const int LabelLength = 40;

    /// <param name="spec">What the model said each column means (see <see cref="ColumnSpec"/>). Where it is silent the
    /// column name is used as a fallback.</param>
    public static string Summarize(
        IReadOnlyList<object> rows, bool truncated = false, long? totalRows = null, IReadOnlyList<ColumnSpec>? spec = null)
    {
        var roles = (spec ?? []).ToDictionary(c => c.Name, c => c.Role, StringComparer.OrdinalIgnoreCase);
        bool IsId(string c) => roles.TryGetValue(c, out var r) ? r == "id" : IsIdLike(c);
        bool IsRate(string c) => roles.TryGetValue(c, out var r) ? r == "rate" : IsAverageLike(c);

        if (rows.Count == 0)
            return "No rows matched. The query ran without error, so either nothing in the data fits it, or a filter value is " +
                   "written differently from how it is stored. Check the filters in the SQL.";

        // A cut-off result is only a part: a sum, an average or a "highest" over it would be presented as a figure
        // about the whole, so none is stated. The row count says what is shown and what exists.
        if (truncated)
            return Rows(rows.Count, true, totalRows);

        var data = rows.OfType<IDictionary<string, object?>>().ToList();
        if (data.Count == 0)
            return Rows(rows.Count, truncated);

        var columns = data[0].Keys.ToList();
        if (data.Count == 1 && columns.Count == 1)
            return $"{Humanize(columns[0])}: {Show(data[0][columns[0]])}";

        // One row is a record, not a series: a sum or an average of a single value says nothing.
        if (data.Count == 1)
            return string.Join(", ", columns.Take(4).Select(c => $"{Humanize(c)}: {Clip(Show(data[0][c]))}")) + ".";

        var numeric = columns.Where(c => IsNumericColumn(data, c)).ToList();
        var label = columns.FirstOrDefault(c => !numeric.Contains(c) && IsLabelColumn(data, c) && !(roles.TryGetValue(c, out var role) && role == "id"));
        var head = Rows(data.Count, truncated);

        if (numeric.Count == 0)
            return head;

        var measure = numeric.FirstOrDefault(c => !IsId(c) && !IsRate(c))
            ?? numeric.FirstOrDefault(c => !IsId(c)) ?? numeric[0];
        var values = data.Select(r => ToDecimal(r[measure])).Where(v => v.HasValue).Select(v => v!.Value).ToList();
        if (values.Count == 0)
            return head;

        // A rating, score or rate is not additive: a sum of star ratings means nothing, so only report its average.
        // The rows may be a "top 50" the user asked for, so the figures say what they were worked out over.
        var over = data.Count > 1 ? $" (across these {data.Count:N0} rows)" : "";
        var summary = IsRate(measure)
            ? $"{head} {Humanize(measure)}: average {Show(Math.Round(values.Average(), 2))}{over}."
            : $"{head} {Humanize(measure)}: sum {Show(values.Sum())}, average {Show(Math.Round(values.Average(), 2))}{over}.";
        if (label is not null && values.Count > 1)
        {
            var top = data.Where(r => ToDecimal(r[measure]).HasValue).MaxBy(r => ToDecimal(r[measure])!.Value)!;
            var best = ToDecimal(top[measure])!.Value;
            var tied = values.Count(v => v == best);
            // Naming one of several equal leaders would present a tie as a winner.
            summary += tied > 1
                ? $" Highest: {tied} tied at {Show(best)}."
                : $" Highest: {Clip(Show(top[label]))} ({Show(best)}).";
        }
        return summary;
    }

    private static readonly System.Text.RegularExpressions.Regex AverageLike =
        new("rating|score|star|rank|avg|average|mean|rate|ratio|percent|pct", System.Text.RegularExpressions.RegexOptions.IgnoreCase | System.Text.RegularExpressions.RegexOptions.Compiled);
    private static readonly System.Text.RegularExpressions.Regex IdLike =
        new("(^|_)id$|[a-z]Id$|(^|_)year$|[a-z]Year$|zip|postal|phone|(^|_)(status|type|kind|code|flag|state)$|[a-z](Status|Type|Kind|Code|Flag|State)$", System.Text.RegularExpressions.RegexOptions.Compiled | System.Text.RegularExpressions.RegexOptions.IgnoreCase);
    private static bool IsAverageLike(string column) => AverageLike.IsMatch(column);
    private static bool IsIdLike(string column) => IdLike.IsMatch(column);

    private static string Rows(int count, bool truncated, long? totalRows = null) =>
        truncated
            ? totalRows is { } total
                ? $"Showing the first {count:N0} of {total:N0} rows."
                : $"Showing the first {count:N0} rows; more exist."
            : $"{count} row{(count == 1 ? "" : "s")}.";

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
        data.All(r => r[column] is null or string or DateTime or DateOnly or DateTimeOffset) &&   // a Guid is an id, not a name
        !data.Any(r => r[column] is string s && Guid.TryParse(s, out _)) &&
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
        decimal d => Number(d.Scale > 4 ? Math.Round(d, 2) : d),
        int or long or short or byte or sbyte or ushort or uint or ulong => Convert.ToDecimal(value, CultureInfo.InvariantCulture).ToString("N0", CultureInfo.InvariantCulture),
        double or float => Number(Convert.ToDecimal(value, CultureInfo.InvariantCulture)),
        DateTime dt => dt.ToString(dt.TimeOfDay == TimeSpan.Zero ? "yyyy-MM-dd" : "yyyy-MM-dd HH:mm", CultureInfo.InvariantCulture),
        DateOnly d => d.ToString("yyyy-MM-dd", CultureInfo.InvariantCulture),
        IFormattable f => f.ToString(null, CultureInfo.InvariantCulture),
        _ => value.ToString() ?? ""
    };

    // Thousands separators, and the decimals the value already has (at most 2): the same figure the table shows.
    private static string Number(decimal d) => d.ToString("N" + Math.Min(Math.Max((int)d.Scale, 0), 2), CultureInfo.InvariantCulture);

    private static string Clip(string text) => text.Length <= LabelLength ? text : text[..(LabelLength - 1)] + "…";

    private static string Humanize(string column) =>
        string.IsNullOrEmpty(column) ? column : char.ToUpperInvariant(column[0]) + column[1..].Replace('_', ' ');
}
