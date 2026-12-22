using System.ComponentModel.DataAnnotations;
using System.Text.Json;

namespace OpsPilotAI.Features.Feedback;

/// <summary>A user's verdict on one answer: right or wrong, optionally with the SQL they expected.</summary>
public sealed class FeedbackRequest
{
    [Required, MinLength(1), MaxLength(2000)]
    public required string Question { get; init; }

    [MaxLength(4000)]
    public string? Sql { get; init; }

    /// <summary>"correct" or "wrong".</summary>
    [Required, RegularExpression("^(correct|wrong)$", ErrorMessage = "Rating must be 'correct' or 'wrong'.")]
    public required string Rating { get; init; }

    /// <summary>What the answer should have been (SQL or plain words). Only meaningful for "wrong".</summary>
    [MaxLength(4000)]
    public string? Correction { get; init; }

    [MaxLength(1000)]
    public string? Comment { get; init; }

    /// <summary>Echoed from the answer, so a rating can be tied to the schema it was written against.</summary>
    [MaxLength(64)]
    public string? SchemaVersion { get; init; }

    [MaxLength(100)]
    public string? Model { get; init; }
}

public sealed record FeedbackEntry(
    DateTimeOffset At,
    string ClientId,
    string Rating,
    string Question,
    string? Sql,
    string? Correction,
    string? Comment,
    string? SchemaVersion,
    string? Model);

public interface IFeedbackStore
{
    Task AddAsync(FeedbackEntry entry, CancellationToken cancellationToken = default);
}

public sealed class FeedbackOptions
{
    public const string SectionName = "Feedback";

    /// <summary>JSON-lines file; one rating per line. Relative paths are under the app folder.</summary>
    public string Path { get; set; } = "logs/feedback.jsonl";
}

/// <summary>
/// Appends ratings to a JSON-lines file. Each line carries the question, SQL and schema version, so the
/// file can later be turned into eval cases (a "wrong" with a correction is a ready-made gold example).
/// Result rows are never stored.
/// </summary>
public sealed class JsonlFeedbackStore(Microsoft.Extensions.Options.IOptions<FeedbackOptions> options) : IFeedbackStore
{
    private static readonly JsonSerializerOptions Json = new(JsonSerializerDefaults.Web);
    private readonly SemaphoreSlim _gate = new(1, 1);

    public async Task AddAsync(FeedbackEntry entry, CancellationToken cancellationToken = default)
    {
        var path = options.Value.Path;
        var directory = System.IO.Path.GetDirectoryName(System.IO.Path.GetFullPath(path));
        if (!string.IsNullOrEmpty(directory))
            Directory.CreateDirectory(directory);

        var line = JsonSerializer.Serialize(entry, Json) + "\n";
        await _gate.WaitAsync(cancellationToken);
        try { await File.AppendAllTextAsync(path, line, cancellationToken); }
        finally { _gate.Release(); }
    }
}
