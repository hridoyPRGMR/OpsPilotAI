namespace OpsPilotAI.Features.Query.Dtos;

/// <summary>
/// The public API response shape for POST /api/query.
/// Kept separate from TextToSqlResult so the internal pipeline model and
/// the public contract can evolve independently.
///
/// When the AI engine needs more information, Success is false, ClarificationNeeded is true
/// and ClarificationQuestion holds the question to show the user; no SQL is executed.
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
    string? ClarificationQuestion = null);
