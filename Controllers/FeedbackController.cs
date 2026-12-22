using Microsoft.AspNetCore.Mvc;
using OpsPilotAI.Features.Feedback;
using OpsPilotAI.Infrastructure.Security;

namespace OpsPilotAI.Controllers;

/// <summary>POST /api/feedback — rate an answer as correct or wrong (optionally with the expected SQL).</summary>
[ApiController]
[Route("api")]
public sealed class FeedbackController(IFeedbackStore store, IClientProfileProvider profiles) : ControllerBase
{
    [HttpPost("feedback")]
    [ProducesResponseType(StatusCodes.Status204NoContent)]
    [ProducesResponseType(StatusCodes.Status401Unauthorized)]
    public async Task<IActionResult> Rate([FromBody] FeedbackRequest request, CancellationToken cancellationToken)
    {
        await store.AddAsync(new FeedbackEntry(
            DateTimeOffset.UtcNow, profiles.For(User).ClientId, request.Rating,
            request.Question, request.Sql, request.Correction, request.Comment,
            request.SchemaVersion, request.Model), cancellationToken);
        return NoContent();
    }
}
