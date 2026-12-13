using System.ComponentModel.DataAnnotations;

namespace OpsPilotAI.Infrastructure.AiEngine;

/// <summary>
/// Connection settings for the Python opspilot-ai-engine microservice, which owns schema
/// retrieval and LLM orchestration. Validated at startup (fail fast on bad config).
/// </summary>
public sealed class AiEngineOptions
{
    public const string SectionName = "AiEngine";

    /// <summary>Base URL of the engine, e.g. http://ai-engine:8000.</summary>
    [Required, Url]
    public required string BaseUrl { get; init; }

    /// <summary>Shared service secret sent as X-Engine-Key; must match the engine's ENGINE_API_KEY.</summary>
    [Required, MinLength(16)]
    public required string ApiKey { get; init; }

    /// <summary>
    /// Per-attempt timeout. SQL generation can include several LLM calls (self-correction),
    /// so keep this above the engine's LLM_TIMEOUT_SECONDS × LLM_MAX_ATTEMPTS.
    /// </summary>
    [Range(5, 3600)]
    public int TimeoutSeconds { get; init; } = 600;

    [Range(0, 5)]
    public int MaxRetryAttempts { get; init; } = 1;
}
