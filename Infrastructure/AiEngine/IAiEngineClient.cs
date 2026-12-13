using System.Text.Json;

namespace OpsPilotAI.Infrastructure.AiEngine;

/// <summary>
/// Typed client for the Python intelligence layer (schema retrieval + LLM orchestration).
/// Expected pipeline failures from the engine are rethrown as <see cref="Common.Exceptions.PipelineException"/>;
/// infrastructure failures as <see cref="AiEngineException"/>.
/// </summary>
public interface IAiEngineClient
{
    Task<EngineGenerateSqlResponse> GenerateSqlAsync(string question, CancellationToken cancellationToken = default);

    Task<EnginePromptPreview> PreviewPromptAsync(string question, CancellationToken cancellationToken = default);

    Task<IReadOnlyList<EngineSchemaMatch>> RetrieveSchemaAsync(
        string query, int topK, CancellationToken cancellationToken = default);

    Task<EngineIndexResult> RebuildSchemaIndexAsync(CancellationToken cancellationToken = default);

    /// <summary>Read-only schema inspection passthrough, e.g. "tables", "full", "graph".</summary>
    Task<JsonElement> GetSchemaAsync(string resource, CancellationToken cancellationToken = default);
}
