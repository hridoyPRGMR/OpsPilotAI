namespace OpsPilotAI.Features.Query.Models;

/// <summary>
/// Full pipeline result returned by QueryOrchestrationService.
/// Extracted from the nested class so controllers and tests can reference it directly.
/// </summary>
public sealed record TextToSqlResult
{
    public required bool Success { get; init; }
    public required string Message { get; init; }
    public IReadOnlyList<string> RelevantTables { get; init; } = [];
    /// <summary>Tables the executed SQL actually reads (from the engine's parser).</summary>
    public IReadOnlyList<string> TablesUsed { get; init; } = [];
    public string GeneratedSql { get; init; } = string.Empty;
    public string ValidatedSql { get; init; } = string.Empty;
    public double ConfidenceScore { get; init; }
    public bool ClarificationNeeded { get; init; }
    public string? ClarificationQuestion { get; init; }
    public IReadOnlyList<object> Rows { get; init; } = [];
    public int RowCount { get; init; }
    public long ExecutionTimeMs { get; init; }
    public IReadOnlyList<string> MaskedColumns { get; init; } = [];
    public string? Summary { get; init; }
    public string? SchemaVersion { get; init; }
    public string? Model { get; init; }
    public string? ContextQuestion { get; init; }
}
