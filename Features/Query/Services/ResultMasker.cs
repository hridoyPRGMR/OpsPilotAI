using System.Text.RegularExpressions;
using Microsoft.Extensions.Options;
using OpsPilotAI.Infrastructure.Security;

namespace OpsPilotAI.Features.Query.Services;

public sealed record MaskOutcome(IReadOnlyList<object> Rows, IReadOnlyList<string> MaskedColumns);

/// <summary>Hides personal-data columns in result rows for clients that may not see them.</summary>
public interface IResultMasker
{
    MaskOutcome Mask(IReadOnlyList<object> rows, bool canViewPii);

    bool IsProtected(string column);
}

/// <summary>
/// Last line of the PII defence: whatever the SQL looked like, an output column whose *name*
/// matches Security:PiiColumns is replaced by ***. The AI engine already rewrites the SQL (so an
/// aliased column is masked at the source); this catches what a name can reveal, e.g. the
/// columns of a SELECT * that the engine could not expand.
/// </summary>
public sealed class ResultMasker : IResultMasker
{
    public const string MaskText = "***";

    private readonly Regex[] _patterns;

    public ResultMasker(IOptions<SecurityOptions> options) : this(options.Value.PiiPatterns()) { }

    public ResultMasker(IEnumerable<string> patterns) =>
        _patterns = [.. patterns.Select(ToRegex)];

    public bool IsProtected(string column) => _patterns.Any(p => p.IsMatch(column));

    public MaskOutcome Mask(IReadOnlyList<object> rows, bool canViewPii)
    {
        if (canViewPii || rows.Count == 0)
            return new MaskOutcome(rows, []);

        // All rows of a result share their columns, so decide once from the first row.
        var protectedColumns = rows[0] is IDictionary<string, object?> first
            ? first.Keys.Where(IsProtected).ToList()
            : [];
        if (protectedColumns.Count == 0)
            return new MaskOutcome(rows, []);

        var masked = new List<object>(rows.Count);
        foreach (var row in rows)
        {
            var source = (IDictionary<string, object?>)row;
            var copy = new Dictionary<string, object?>(source.Count, StringComparer.Ordinal);
            foreach (var (key, value) in source)
                copy[key] = value is not null && protectedColumns.Contains(key) ? MaskText : value;
            masked.Add(copy);
        }
        return new MaskOutcome(masked, protectedColumns);
    }

    // "table.column" patterns: only the column part is known here, so match on that (stricter).
    private static Regex ToRegex(string pattern)
    {
        var column = pattern[(pattern.LastIndexOf('.') + 1)..].Trim();
        var regex = "^" + Regex.Escape(column).Replace(@"\*", ".*").Replace(@"\?", ".") + "$";
        return new Regex(regex, RegexOptions.IgnoreCase | RegexOptions.CultureInvariant | RegexOptions.Compiled);
    }
}
