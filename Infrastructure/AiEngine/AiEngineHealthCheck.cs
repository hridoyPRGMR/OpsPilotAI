using Microsoft.Extensions.Diagnostics.HealthChecks;

namespace OpsPilotAI.Infrastructure.AiEngine;

/// <summary>
/// Probes the engine's /readyz with a short-timeout client (not the long-timeout, retrying
/// client used for LLM calls). Registered with Degraded as failure status: the API can still
/// serve health/diagnostics while the engine is down, but queries will fail.
/// </summary>
public sealed class AiEngineHealthCheck(IHttpClientFactory httpClientFactory) : IHealthCheck
{
    public const string ClientName = "AiEngineHealth";

    public async Task<HealthCheckResult> CheckHealthAsync(
        HealthCheckContext context, CancellationToken cancellationToken = default)
    {
        try
        {
            var client = httpClientFactory.CreateClient(ClientName);
            using var response = await client.GetAsync("readyz", cancellationToken);

            return response.IsSuccessStatusCode
                ? HealthCheckResult.Healthy("AI engine is ready.")
                : new HealthCheckResult(context.Registration.FailureStatus,
                    $"AI engine readiness returned {(int)response.StatusCode}.");
        }
        catch (Exception ex) when (ex is HttpRequestException or TaskCanceledException)
        {
            return new HealthCheckResult(context.Registration.FailureStatus, "AI engine is unreachable.", ex);
        }
    }
}
