using System.Net;

namespace OpsPilotAI.Infrastructure.AiEngine;

/// <summary>
/// The AI engine failed in a way that is not the caller's fault (model server down,
/// timeout, contract mismatch, bad service key). Surfaced as 502/503/504, never as 4xx.
/// </summary>
/// <param name="publicMessage">
/// Optional wording that is safe and useful to show the end user as-is (e.g. "the AI model is
/// busy, try again"). When null the caller sees a generic message and the details stay in the log.
/// </param>
public sealed class AiEngineException(HttpStatusCode upstreamStatus, string message, string? publicMessage = null)
    : Exception(message)
{
    public HttpStatusCode UpstreamStatus { get; } = upstreamStatus;

    public string? PublicMessage { get; } = publicMessage;
}
