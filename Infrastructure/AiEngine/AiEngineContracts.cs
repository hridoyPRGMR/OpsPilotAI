namespace OpsPilotAI.Infrastructure.AiEngine;

// Wire contracts for opspilot-ai-engine (camelCase JSON, see the engine's contracts.py).

/// <param name="AllowedTables">The calling client's table list; null = no restriction.</param>
/// <param name="MaskPii">Ask the engine to mask protected columns in the SQL it writes.</param>
public sealed record EngineQuestionRequest(
    string Question,
    int? TopK = null,
    IReadOnlyList<string>? AllowedTables = null,
    bool MaskPii = false,
    IReadOnlyList<EngineHistoryTurn>? History = null);

public sealed record EngineHistoryTurn(string Question, string? Sql);

public sealed record EngineGenerateSqlResponse(
    string? Sql,
    IReadOnlyList<string> TablesUsed,
    IReadOnlyList<string> RelevantTables,
    double ConfidenceScore,
    bool ClarificationNeeded,
    string? ClarificationQuestion,
    int Attempts,
    string Model,
    IReadOnlyList<string>? MaskedColumns = null,
    string? SchemaVersion = null);

public sealed record EnginePromptPreview(
    string SystemPrompt,
    string UserPrompt,
    IReadOnlyList<string> RelevantTables);

public sealed record EngineSchemaMatch(string TableName, string SchemaText, double Score);

public sealed record EngineIndexResult(int TablesIndexed, long ElapsedMs);

public sealed record EngineErrorBody(string? Error, string? Stage);
