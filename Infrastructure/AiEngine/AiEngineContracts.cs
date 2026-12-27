namespace OpsPilotAI.Infrastructure.AiEngine;

// Wire contracts for opspilot-ai-engine (camelCase JSON, see the engine's contracts.py).

/// <param name="AllowedTables">The calling client's table list; null = no restriction.</param>
/// <param name="MaskPii">Ask the engine to mask protected columns in the SQL it writes.</param>
public sealed record EngineQuestionRequest(
    string Question,
    int? TopK = null,
    IReadOnlyList<string>? AllowedTables = null,
    bool MaskPii = false,
    IReadOnlyList<EngineHistoryTurn>? History = null,
    string? FailedSql = null,
    string? FailedError = null);

public sealed record EngineHistoryTurn(
    string Question, string? Sql, string? Asked = null,
    string? Outcome = null, string? Note = null, IReadOnlyList<string>? Assumptions = null);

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
    string? SchemaVersion = null,
    string? Presentation = null,
    int BasedOnTurn = 0,
    string? Intent = null,
    IReadOnlyList<string>? Assumptions = null,
    string? RefusalReason = null,
    bool Ordered = false,
    double GrowthFactor = 1,
    IReadOnlyList<OpsPilotAI.Features.Query.Models.ColumnSpec>? Columns = null);

public sealed record EngineHealthRequest(IReadOnlyList<string>? AllowedTables, double GrowthFactor = 1);

public sealed record EngineSetupStatus(
    bool DatabaseOk,
    string? DatabaseError,
    string SchemaName,
    int TablesVisible,
    int TablesIndexed,
    string LlmModel,
    string? FallbackModel,
    string EmbeddingModel,
    int EmbeddingDimensions,
    int LearnedExamples = 0,
    int LearnedTerms = 0,
    string Dialect = "postgresql",
    bool AcceptsFiles = false);

public sealed record EngineImportedTable(string Name, int Rows, IReadOnlyList<string> Columns, string Source, string? Note);

/// <summary>What the engine made of an uploaded file. "Indexed" is false when only the search index could not be rebuilt.</summary>
public sealed record EngineImportResult(IReadOnlyList<EngineImportedTable> Tables, bool Indexed, string? IndexNote);

public sealed record EngineSuggestRequest(IReadOnlyList<string>? AllowedTables);

public sealed record EngineSuggestResponse(IReadOnlyList<string> Questions);

public sealed record EngineQueryPlanRequest(string Sql, IReadOnlyList<string>? AllowedTables, bool MaskPii);

public sealed record EngineHealthFinding(string Severity, string? Table, string Title, string Detail, string? Suggestion);

public sealed record EngineHealthReport(
    string Summary,
    IReadOnlyList<EngineHealthFinding> Findings,
    IReadOnlyList<Dictionary<string, object?>> Tables);

public sealed record EngineCheckRequest(string Sql, IReadOnlyList<string>? AllowedTables, bool MaskPii);

public sealed record EngineCheckResponse(
    string Sql,
    IReadOnlyList<string> TablesUsed,
    IReadOnlyList<string>? MaskedColumns = null);

public sealed record EngineExampleRequest(string Question, string Sql, string? SchemaVersion);

public sealed record EngineGlossaryRequest(string Term, string Definition);

public sealed record EnginePromptPreview(
    string SystemPrompt,
    string UserPrompt,
    IReadOnlyList<string> RelevantTables);

public sealed record EngineSchemaMatch(string TableName, string SchemaText, double Score);

public sealed record EngineIndexResult(int TablesIndexed, long ElapsedMs);

public sealed record EngineErrorBody(string? Error, string? Stage);
