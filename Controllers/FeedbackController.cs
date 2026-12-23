using Microsoft.AspNetCore.Mvc;
using OpsPilotAI.Features.Feedback;
using OpsPilotAI.Infrastructure.AiEngine;
using OpsPilotAI.Infrastructure.Security;

namespace OpsPilotAI.Controllers;

/// <summary>POST /api/feedback — rate an answer as correct or wrong (optionally with the expected SQL).</summary>
[ApiController]
[Route("api")]
public sealed class FeedbackController(
    IFeedbackStore store, IClientProfileProvider profiles, IAiEngineClient aiEngine, ILogger<FeedbackController> logger)
    : ControllerBase
{
    [HttpPost("feedback")]
    [ProducesResponseType(StatusCodes.Status204NoContent)]
    [ProducesResponseType(StatusCodes.Status401Unauthorized)]
    public async Task<IActionResult> Rate([FromBody] FeedbackRequest request, CancellationToken cancellationToken)
    {
        var client = profiles.For(User);
        await store.AddAsync(new FeedbackEntry(
            DateTimeOffset.UtcNow, client.ClientId, request.Rating,
            request.Question, request.Sql, request.Correction, request.Comment,
            request.SchemaVersion, request.Model), cancellationToken);
        await LearnAsync(client, request, cancellationToken);
        return NoContent();
    }

    /// <summary>
    /// A confirmed answer (or a correction written as SQL) becomes a verified example for similar questions.
    /// Only clients with CanCurate teach the engine, and the engine re-checks the SQL before storing it.
    /// Best effort: a failure here never fails the rating.
    /// </summary>
    private async Task LearnAsync(ClientProfile client, FeedbackRequest request, CancellationToken ct)
    {
        if (!client.CanCurate) return;
        var sql = request.Rating == "correct" ? request.Sql : request.Correction;
        if (string.IsNullOrWhiteSpace(sql) || !LooksLikeQuery(sql)) return;
        try { await aiEngine.AddExampleAsync(request.Question, sql.Trim(), request.SchemaVersion, ct); }
        catch (Exception ex) when (ex is not OperationCanceledException)
        {
            logger.LogWarning("Could not store a verified example: {Message}", ex.Message);
        }
    }

    private static bool LooksLikeQuery(string text)
    {
        var start = text.TrimStart();
        return start.StartsWith("select", StringComparison.OrdinalIgnoreCase) ||
               start.StartsWith("with", StringComparison.OrdinalIgnoreCase);
    }
}
