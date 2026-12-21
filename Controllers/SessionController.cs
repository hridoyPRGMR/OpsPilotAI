using Microsoft.AspNetCore.Mvc;
using Microsoft.AspNetCore.RateLimiting;
using OpsPilotAI.Infrastructure.Security;

namespace OpsPilotAI.Controllers;

/// <summary>
/// GET /api/session — answers "is this API key valid?" without touching the AI engine or the
/// database, so a client (the chat UI's Connect dialog) gets an immediate verdict even when
/// those are down or slow. The fallback authorization policy does the actual check.
/// </summary>
[ApiController]
[Route("api")]
public sealed class SessionController : ControllerBase
{
    [HttpGet("session")]
    [EnableRateLimiting(RateLimitingOptions.ApiPolicy)]
    [ProducesResponseType(StatusCodes.Status200OK)]
    [ProducesResponseType(StatusCodes.Status401Unauthorized)]
    public IActionResult Get() => Ok(new { clientId = User.Identity?.Name });
}
