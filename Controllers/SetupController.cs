using Microsoft.AspNetCore.Mvc;
using Microsoft.AspNetCore.RateLimiting;
using OpsPilotAI.Features.Setup;
using OpsPilotAI.Infrastructure.Security;

namespace OpsPilotAI.Controllers;

/// <summary>
/// The setup assistant: a checklist of what works and what does not, and a test for a database connection.
/// For operators only (no table list, may see personal data), like the diagnostics routes. It never writes
/// configuration and never keeps what is pasted: a tested password lives for the length of one request.
/// </summary>
[ApiController]
[Route("api/setup")]
[EnableRateLimiting(RateLimitingOptions.ApiPolicy)]
public sealed class SetupController(IClientProfileProvider profiles, SetupService setup) : ControllerBase
{
    private IActionResult? Forbidden() =>
        profiles.For(User).IsUnrestricted
            ? null
            : StatusCode(StatusCodes.Status403Forbidden, new { error = "Setup is limited to unrestricted API clients (no table list, CanViewPii)." });

    [HttpGet]
    public async Task<IActionResult> Status(CancellationToken cancellationToken) =>
        Forbidden() ?? Ok(await setup.StatusAsync(cancellationToken));

    [HttpPost("test-connection")]
    public async Task<IActionResult> TestConnection([FromBody] ConnectionTestRequest request, CancellationToken cancellationToken)
    {
        if (Forbidden() is { } denied) return denied;
        var (ok, error, result) = await setup.TestConnectionAsync(request, cancellationToken);
        return ok ? Ok(result) : BadRequest(new { error });
    }
}
