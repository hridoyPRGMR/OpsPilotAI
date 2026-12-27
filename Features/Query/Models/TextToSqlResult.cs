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
    /// <summary>The row cap cut the result: more rows exist than were returned.</summary>
    public bool Truncated { get; init; }
    /// <summary>The SQL has an ORDER BY, so a cut-off result shows its top rows.</summary>
    public bool Ordered { get; init; }
    /// <summary>What each output column means, as declared by the model (empty when it did not say).</summary>
    public IReadOnlyList<ColumnSpec> Columns { get; init; } = [];
    /// <summary>Choices the model made that the user did not state (a column, a date, a definition).</summary>
    public IReadOnlyList<string> Assumptions { get; init; } = [];
    /// <summary>Why the request was refused (it is not a question that more detail would fix).</summary>
    public string? Refusal { get; init; }
    /// <summary>The true number of rows when the result was cut (counted separately), else null.</summary>
    public long? TotalRows { get; init; }
    public long ExecutionTimeMs { get; init; }
    public IReadOnlyList<string> MaskedColumns { get; init; } = [];
    public string? Summary { get; init; }
    public string? SchemaVersion { get; init; }
    public string? Model { get; init; }
    public string? ContextQuestion { get; init; }
    /// <summary>How the answer reads best (trend, comparison, share, ranking, table, auto), as the model judged from the question.</summary>
    public string? Presentation { get; init; }
    /// <summary>Findings of a database health analysis (empty for ordinary data questions).</summary>
    public IReadOnlyList<HealthFinding> Findings { get; init; } = [];
    /// <summary>Set when the answer is an analysis, not data: "query plan" or "database health".</summary>
    public string? Analysis { get; init; }
}

public sealed record HealthFinding(string Severity, string? Table, string Title, string Detail, string? Suggestion);
