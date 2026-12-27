using System.ComponentModel.DataAnnotations;

namespace OpsPilotAI.Features.Query.Dtos;

/// <summary>
/// Extracted from the nested class inside QueryController.
/// Adding [Required] enables model-binding validation before the action runs.
/// </summary>
public sealed class QueryRequest
{
    [Required(AllowEmptyStrings = false, ErrorMessage = "Question is required.")]
    [MinLength(3, ErrorMessage = "Question must be at least 3 characters.")]
    [MaxLength(2000, ErrorMessage = "Question must not exceed 2000 characters.")]
    public required string Question { get; init; }

    /// <summary>
    /// Earlier turns of this conversation, oldest first (at most <see cref="MaxHistory"/>), so a
    /// follow-up such as "and their email?" can be understood. Optional.
    /// </summary>
    [MaxLength(MaxHistory, ErrorMessage = "History must not exceed 5 turns.")]
    public IReadOnlyList<ConversationTurn>? History { get; init; }

    public const int MaxHistory = 5;
}

public sealed class ConversationTurn
{
    [Required, MinLength(1), MaxLength(2000)]
    public required string Question { get; init; }

    [MaxLength(4000)]
    public string? Sql { get; init; }

    /// <summary>Set (with no SQL) when this turn ended in a question put back to the user: the next message is
    /// either the reply or a new question, and the engine's model decides which.</summary>
    [MaxLength(2000)]
    public string? Asked { get; init; }
}
