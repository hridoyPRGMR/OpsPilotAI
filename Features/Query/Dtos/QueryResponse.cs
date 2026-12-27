namespace OpsPilotAI.Features.Query.Dtos;

/// <summary>
/// The public API response shape for POST /api/query.
/// Kept separate from TextToSqlResult so the internal pipeline model and
/// the public contract can evolve independently.
///
/// When the AI engine needs more information, Success is false, ClarificationNeeded is true
/// and ClarificationQuestion holds the question to show the user; no SQL is executed.
/// MaskedColumns lists output columns whose values were hidden because they hold personal data.
/// Summary is a one-line description built by code from the rows (never by the model).
/// Turn is what to send back in the history of a later question (see <see cref="TurnNote"/>).
/// ContextQuestion is the earlier question this answer was understood in light of, when the request had history.
/// </summary>
public sealed record QueryResponse(
    bool Success,
    string Question,
    string Sql,
    IReadOnlyList<object> Results,
    int RowCount,
    long ExecutionTimeMs,
    string? Error = null,
    bool ClarificationNeeded = false,
    string? ClarificationQuestion = null,
    IReadOnlyList<string>? MaskedColumns = null,
    string? Summary = null,
    string? ContextQuestion = null,
    string? SchemaVersion = null,
    string? Model = null,
    string? Presentation = null,
    IReadOnlyList<Models.HealthFinding>? Findings = null,
    bool Truncated = false,
    long? TotalRows = null,
    IReadOnlyList<string>? Assumptions = null,
    string? Refusal = null,
    bool Ordered = false,
    IReadOnlyList<Models.ColumnSpec>? Columns = null,
    ConversationTurn? Turn = null);
