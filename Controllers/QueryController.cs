using Microsoft.AspNetCore.Mvc;
using Microsoft.AspNetCore.RateLimiting;
using OpsPilotAI.Features.Query.Dtos;
using OpsPilotAI.Features.Query.Services;
using OpsPilotAI.Infrastructure.Security;

namespace OpsPilotAI.Controllers;

/// <summary>
/// Main production endpoint.
/// POST /api/query — accepts a natural language question, returns SQL + results.
///
/// Requires an API key (fallback authorization policy) and is rate limited with the
/// stricter "ai" policy because every call triggers LLM inference in the AI engine.
/// PipelineException is caught by GlobalExceptionHandlingMiddleware and returned
/// as 422 Unprocessable Entity, so the controller stays clean.
/// </summary>
[ApiController]
[Route("api")]
public sealed class QueryController(
    IQueryOrchestrationService orchestration,
    ILogger<QueryController> logger) : ControllerBase
{
    [HttpPost("query")]
    [EnableRateLimiting(RateLimitingOptions.AiPolicy)]
    [ProducesResponseType<QueryResponse>(StatusCodes.Status200OK)]
    [ProducesResponseType<QueryResponse>(StatusCodes.Status422UnprocessableEntity)]
    [ProducesResponseType(StatusCodes.Status401Unauthorized)]
    [ProducesResponseType(StatusCodes.Status429TooManyRequests)]
    public async Task<IActionResult> Query(
        [FromBody] QueryRequest request,
        CancellationToken cancellationToken)
    {
        logger.LogInformation("Query request from {Client}: {Question}", User.Identity?.Name, request.Question);

        var result = await orchestration.ExecuteAsync(request.Question, cancellationToken);

        return Ok(new QueryResponse(
            Success:               result.Success,
            Question:              request.Question,
            Sql:                   result.ValidatedSql,
            Results:               result.Rows,
            RowCount:              result.RowCount,
            ExecutionTimeMs:       result.ExecutionTimeMs,
            ClarificationNeeded:   result.ClarificationNeeded,
            ClarificationQuestion: result.ClarificationQuestion
        ));
    }
}
