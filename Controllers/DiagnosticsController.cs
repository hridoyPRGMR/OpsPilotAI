using Microsoft.AspNetCore.Mvc;
using Microsoft.AspNetCore.RateLimiting;
using OpsPilotAI.Features.Query.Models;
using OpsPilotAI.Features.Query.Services;
using OpsPilotAI.Infrastructure.AiEngine;
using OpsPilotAI.Infrastructure.Security;

namespace OpsPilotAI.Controllers;

/// <summary>
/// Pipeline diagnostics — exposes each pipeline stage individually for debugging.
/// Retrieval, prompt and generation stages are served by the AI engine; validation and
/// execution are the gateway's own. All routes require an API key.
/// </summary>
[ApiController]
[Route("diagnostics")]
[EnableRateLimiting(RateLimitingOptions.ApiPolicy)]
public sealed class DiagnosticsController(
    IAiEngineClient aiEngine,
    IClientProfileProvider profiles,
    ISqlValidatorService sqlValidator,
    IQueryExecutionService execution,
    IOptions<QueryExecutionOptions> executionOptions) : ControllerBase
{
    // These routes run raw SQL and raw retrieval, which sidestep a client's table list and PII
    // masking. They are for operators: clients with a table list or without PII permission get 403.
    private IActionResult? Forbidden() =>
        profiles.For(User).IsUnrestricted
            ? null
            : StatusCode(StatusCodes.Status403Forbidden, new
            {
                error = "Diagnostics are limited to unrestricted API clients (no table list, CanViewPii)."
            });

    // ── AI engine: schema index + retrieval ─────────────────────────────────────

    /// <summary>Re-introspects the database and rebuilds the schema embedding index.</summary>
    [HttpPost("populate-vector-db")]
    [EnableRateLimiting(RateLimitingOptions.AiPolicy)]
    public async Task<IActionResult> PopulateVectorDb(CancellationToken cancellationToken)
    {
        if (Forbidden() is { } denied) return denied;
        var result = await aiEngine.RebuildSchemaIndexAsync(cancellationToken);
        return Ok(new
        {
            message = "Vector database populated successfully.",
            result.TablesIndexed,
            result.ElapsedMs
        });
    }

    [HttpGet("retrieve")]
    public async Task<IActionResult> Retrieve(
        [FromQuery] string query,
        [FromQuery] int topK = 5,
        CancellationToken cancellationToken = default)
    {
        if (Forbidden() is { } denied) return denied;
        if (string.IsNullOrWhiteSpace(query))
            return BadRequest(new { error = "query parameter is required." });

        if (topK is < 1 or > 20)
            return BadRequest(new { error = "topK must be between 1 and 20." });

        return Ok(await aiEngine.RetrieveSchemaAsync(query, topK, cancellationToken));
    }

    // ── AI engine: prompt + generation (no execution) ───────────────────────────

    [HttpPost("prompt")]
    public async Task<IActionResult> BuildPrompt(
        [FromBody] QuestionRequest request,
        CancellationToken cancellationToken) =>
        Forbidden() ?? Ok(await aiEngine.PreviewPromptAsync(request.Question, profiles.For(User), cancellationToken));

    [HttpPost("generate-sql")]
    [EnableRateLimiting(RateLimitingOptions.AiPolicy)]
    public async Task<IActionResult> GenerateSql(
        [FromBody] QuestionRequest request,
        CancellationToken cancellationToken) =>
        Forbidden() ?? Ok(await aiEngine.GenerateSqlAsync(request.Question, profiles.For(User), null, cancellationToken));

    // ── Gateway: validation ─────────────────────────────────────────────────────

    [HttpPost("validate-sql")]
    public IActionResult ValidateSql([FromBody] SqlRequest request)
    {
        if (Forbidden() is { } denied) return denied;
        var (isValid, message) = sqlValidator.Validate(request.Sql);
        var withLimit = isValid ? sqlValidator.EnsureLimit(request.Sql, executionOptions.Value.MaxRows) : request.Sql;

        return Ok(new { isValid, message, sql = withLimit });
    }

    // ── Gateway: read-only execution ────────────────────────────────────────────

    [HttpPost("execute")]
    public async Task<IActionResult> Execute(
        [FromBody] SqlRequest request,
        CancellationToken cancellationToken)
    {
        if (Forbidden() is { } denied) return denied;
        var (isValid, message) = sqlValidator.Validate(request.Sql);
        if (!isValid)
            return BadRequest(new { error = message });

        var safeSql = sqlValidator.EnsureLimit(request.Sql, executionOptions.Value.MaxRows);
        var result  = await execution.ExecuteAsync(safeSql, profiles.For(User).DbRole, cancellationToken);

        return Ok(result);
    }

    // ── Request models ──────────────────────────────────────────────────────────

    public sealed record QuestionRequest(string Question);
    public sealed record SqlRequest(string Sql);
}
