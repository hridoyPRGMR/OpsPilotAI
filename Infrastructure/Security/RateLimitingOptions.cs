using System.ComponentModel.DataAnnotations;

namespace OpsPilotAI.Infrastructure.Security;

/// <summary>
/// Fixed-window limits, partitioned per authenticated client (or per IP when anonymous).
/// "Api" covers cheap endpoints; "Ai" covers endpoints that trigger LLM inference.
/// </summary>
public sealed class RateLimitingOptions
{
    public const string SectionName = "RateLimiting";

    public const string ApiPolicy = "api";
    public const string AiPolicy = "ai";

    [Range(1, 100_000)]
    public int ApiPermitLimit { get; init; } = 120;

    [Range(1, 3600)]
    public int ApiWindowSeconds { get; init; } = 60;

    [Range(1, 10_000)]
    public int AiPermitLimit { get; init; } = 10;

    [Range(1, 3600)]
    public int AiWindowSeconds { get; init; } = 60;
}
