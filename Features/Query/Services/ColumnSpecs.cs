using OpsPilotAI.Features.Query.Models;

namespace OpsPilotAI.Features.Query.Services;

public static class ColumnSpecs
{
    /// <summary>
    /// Keeps only the entries that name a column the result really has (case-insensitive) and spells them as the
    /// result does, so a misspelt or invented name from the model is dropped instead of misapplied.
    /// </summary>
    public static IReadOnlyList<ColumnSpec> Align(IReadOnlyList<object> rows, IReadOnlyList<ColumnSpec>? spec)
    {
        if (spec is not { Count: > 0 } || rows.OfType<IDictionary<string, object?>>().FirstOrDefault() is not { } first)
            return [];
        var actual = first.Keys.ToDictionary(k => k, k => k, StringComparer.OrdinalIgnoreCase);
        return spec
            .Where(c => actual.ContainsKey(c.Name))
            .GroupBy(c => actual[c.Name], StringComparer.OrdinalIgnoreCase)
            .Select(g => g.First() with { Name = g.Key })
            .ToList();
    }
}
