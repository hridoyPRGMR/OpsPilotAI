using System.Text.Json;
using OpsPilotAI.Infrastructure.Security;

namespace OpsPilotAI.Infrastructure.AiEngine;

/// <summary>
/// Typed client for the Python intelligence layer (schema retrieval + LLM orchestration).
/// Expected pipeline failures from the engine are rethrown as <see cref="Common.Exceptions.PipelineException"/>;
/// infrastructure failures as <see cref="AiEngineException"/>.
/// </summary>
public interface IAiEngineClient
{
    /// <param name="profile">Whose question this is: its table list and PII permission shape the SQL.</param>
    Task<EngineGenerateSqlResponse> GenerateSqlAsync(
        string question, ClientProfile profile, IReadOnlyList<Features.Query.Dtos.ConversationTurn>? history,
        CancellationToken cancellationToken = default, string? failedSql = null, string? failedError = null);

    /// <summary>Starter questions for the chat's first screen, written by the model from the schema alone (never data).</summary>
    Task<EngineSetupStatus> SetupStatusAsync(CancellationToken cancellationToken = default);

    /// <summary>
    /// Hands an uploaded CSV / Excel file to the engine, which turns it into tables of the data file it manages.
    /// Throws <see cref="UploadRejectedException"/> when the file is the problem (unreadable, too big, a table clash),
    /// with a message written for the person who uploaded it.
    /// </summary>
    Task<EngineImportResult> ImportFileAsync(string filename, byte[] content, bool replace, CancellationToken cancellationToken = default);

    Task<IReadOnlyList<string>> SuggestQuestionsAsync(ClientProfile profile, CancellationToken cancellationToken = default);

    /// <summary>Applies the engine's SQL guard (one SELECT, table list, PII rules) to SQL not written by the model.</summary>
    Task<EngineCheckResponse> CheckSqlAsync(
        string sql, ClientProfile profile, CancellationToken cancellationToken = default);

    /// <summary>Index, scan and dead-row analysis of the caller's tables, from PostgreSQL's own statistics (no model).</summary>
    Task<EngineHealthReport> DatabaseHealthAsync(ClientProfile profile, CancellationToken cancellationToken = default, double growthFactor = 1);

    /// <summary>How a given query will run (its execution plan, estimates only: the query is not executed).</summary>
    Task<EngineHealthReport> QueryPlanAsync(string sql, ClientProfile profile, CancellationToken cancellationToken = default);

    /// <summary>Stores a confirmed question and SQL as a verified example.</summary>
    Task AddExampleAsync(
        string question, string sql, string? schemaVersion, CancellationToken cancellationToken = default);

    /// <summary>Stores a corrected business definition.</summary>
    Task PutGlossaryTermAsync(string term, string definition, CancellationToken cancellationToken = default);

    Task<EnginePromptPreview> PreviewPromptAsync(
        string question, ClientProfile profile, CancellationToken cancellationToken = default);

    Task<IReadOnlyList<EngineSchemaMatch>> RetrieveSchemaAsync(
        string query, int topK, CancellationToken cancellationToken = default);

    Task<EngineIndexResult> RebuildSchemaIndexAsync(CancellationToken cancellationToken = default);

    /// <summary>Read-only schema inspection passthrough, e.g. "tables", "full", "graph".</summary>
    Task<JsonElement> GetSchemaAsync(string resource, CancellationToken cancellationToken = default);
}
