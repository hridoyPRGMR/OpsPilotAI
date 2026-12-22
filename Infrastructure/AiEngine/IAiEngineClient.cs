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
        CancellationToken cancellationToken = default);

    Task<EnginePromptPreview> PreviewPromptAsync(
        string question, ClientProfile profile, CancellationToken cancellationToken = default);

    Task<IReadOnlyList<EngineSchemaMatch>> RetrieveSchemaAsync(
        string query, int topK, CancellationToken cancellationToken = default);

    Task<EngineIndexResult> RebuildSchemaIndexAsync(CancellationToken cancellationToken = default);

    /// <summary>Read-only schema inspection passthrough, e.g. "tables", "full", "graph".</summary>
    Task<JsonElement> GetSchemaAsync(string resource, CancellationToken cancellationToken = default);
}
