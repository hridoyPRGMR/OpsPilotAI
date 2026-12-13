namespace OpsPilotAI.Infrastructure.AiEngine;

// Wire contracts for opspilot-ai-engine (camelCase JSON, see the engine's contracts.py).

public sealed record EngineQuestionRequest(string Question, int? TopK = null);

public sealed record EngineGenerateSqlResponse(
    string? Sql,
    IReadOnlyList<string> TablesUsed,
    IReadOnlyList<string> RelevantTables,
    double ConfidenceScore,
    bool ClarificationNeeded,
    string? ClarificationQuestion,
    int Attempts,
    string Model);

public sealed record EnginePromptPreview(
    string SystemPrompt,
    string UserPrompt,
    IReadOnlyList<string> RelevantTables);

public sealed record EngineSchemaMatch(string TableName, string SchemaText, double Score);

public sealed record EngineIndexResult(int TablesIndexed, long ElapsedMs);

public sealed record EngineErrorBody(string? Error, string? Stage);
