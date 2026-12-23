namespace OpsPilotAI.Features.Query.Models;

/// <summary>
/// What one output column of a query means, declared by the model that wrote the query. The summary and the
/// charts use it instead of guessing a meaning from the column name.
/// Role: total (can be added up), rate (an average, rating, ratio: never added), id (a key, code or year),
/// label (a name or category), time (a date). Unit: money, percent, count, days or none.
/// </summary>
public sealed record ColumnSpec(string Name, string Role = "label", string Unit = "none");
