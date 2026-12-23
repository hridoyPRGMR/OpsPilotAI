using System.ComponentModel.DataAnnotations;
using Microsoft.AspNetCore.Mvc;
using Microsoft.AspNetCore.RateLimiting;
using OpsPilotAI.Infrastructure.AiEngine;
using OpsPilotAI.Infrastructure.Security;

namespace OpsPilotAI.Controllers;

public sealed class GlossaryTermRequest
{
    [Required, MinLength(2), MaxLength(80)] public required string Term { get; init; }
    [Required, MinLength(3), MaxLength(500)] public required string Definition { get; init; }
}

/// <summary>
/// POST /api/glossary — teach the engine what a business word means ("revenue excludes refunds").
/// The definition is added to the prompt whenever a later question uses the term. Only clients with
/// CanCurate may do this, because it changes answers for everyone.
/// </summary>
[ApiController]
[Route("api/glossary")]
[EnableRateLimiting(RateLimitingOptions.ApiPolicy)]
public sealed class GlossaryController(
    IAiEngineClient aiEngine, IClientProfileProvider profiles, ILogger<GlossaryController> logger) : ControllerBase
{
    [HttpPost]
    public async Task<IActionResult> Put([FromBody] GlossaryTermRequest request, CancellationToken ct)
    {
        var client = profiles.For(User);
        if (!client.CanCurate)
            return StatusCode(StatusCodes.Status403Forbidden, new { message = "This API client may not change definitions." });
        await aiEngine.PutGlossaryTermAsync(request.Term.Trim(), request.Definition.Trim(), ct);
        logger.LogInformation("Glossary term '{Term}' saved by {Client}", request.Term.Trim(), client.ClientId);
        return NoContent();
    }
}
