using Microsoft.AspNetCore.Mvc;
using Microsoft.AspNetCore.RateLimiting;
using OpsPilotAI.Infrastructure.AiEngine;
using OpsPilotAI.Infrastructure.Security;

namespace OpsPilotAI.Controllers;

/// <summary>
/// GET /api/session — answers "is this API key valid?" without touching the AI engine or the
/// database, so a client (the chat UI's Connect dialog) gets an immediate verdict even when
/// those are down or slow. The fallback authorization policy does the actual check.
/// </summary>
[ApiController]
[Route("api")]
public sealed class SessionController(IClientProfileProvider profiles, IAiEngineClient aiEngine) : ControllerBase
{
    /// <summary>
    /// Starter questions for the first screen. They are a nicety: if the engine or the model is busy the list is empty
    /// and the page shows its plain defaults, never an error.
    /// </summary>
    [HttpGet("suggestions")]
    [EnableRateLimiting(RateLimitingOptions.ApiPolicy)]
    public async Task<IActionResult> Suggestions(CancellationToken cancellationToken)
    {
        try
        {
            return Ok(new { questions = await aiEngine.SuggestQuestionsAsync(profiles.For(User), cancellationToken) });
        }
        catch (Exception ex) when (ex is not OperationCanceledException)
        {
            return Ok(new { questions = Array.Empty<string>() });
        }
    }

    [HttpGet("session")]
    [EnableRateLimiting(RateLimitingOptions.ApiPolicy)]
    [ProducesResponseType(StatusCodes.Status200OK)]
    [ProducesResponseType(StatusCodes.Status401Unauthorized)]
    public IActionResult Get() =>
        Ok(new { clientId = User.Identity?.Name, canCurate = profiles.For(User).CanCurate, isOperator = profiles.For(User).IsUnrestricted });
}
