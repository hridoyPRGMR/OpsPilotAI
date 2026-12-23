namespace OpsPilotAI.Features.Library;

/// <param name="Type">"text", "number" or "date".</param>
public sealed record SavedParameter(string Name, string Type, string Label, string Default);

/// <summary>A pinned question: the validated SQL (with {{placeholders}}) that re-runs without a model.</summary>
public sealed record SavedQuestion(
    string Id,
    string Owner,
    string Title,
    string Question,
    string Template,
    IReadOnlyList<SavedParameter> Parameters,
    DateTimeOffset CreatedAt,
    string? SchemaVersion);

public sealed record BoardItem(string SavedId, Dictionary<string, string>? Values);

public sealed record Board(string Id, string Owner, string Title, IReadOnlyList<BoardItem> Items, DateTimeOffset CreatedAt);

public sealed class LibraryOptions
{
    public const string SectionName = "Library";

    /// <summary>JSON file holding saved questions and boards. Relative paths are under the app folder.</summary>
    public string Path { get; set; } = "data/library.json";
}
