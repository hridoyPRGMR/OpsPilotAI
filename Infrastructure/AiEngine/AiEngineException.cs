using System.Net;

namespace OpsPilotAI.Infrastructure.AiEngine;

/// <summary>
/// The AI engine failed in a way that is not the caller's fault (model server down,
/// timeout, contract mismatch, bad service key). Surfaced as 502/504, never as 4xx.
/// </summary>
public sealed class AiEngineException(HttpStatusCode upstreamStatus, string message)
    : Exception(message)
{
    public HttpStatusCode UpstreamStatus { get; } = upstreamStatus;
}
