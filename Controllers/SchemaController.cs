using System.Text.Json;
using Microsoft.AspNetCore.Mvc;
using Microsoft.AspNetCore.RateLimiting;
using OpsPilotAI.Infrastructure.AiEngine;
using OpsPilotAI.Infrastructure.Security;

namespace OpsPilotAI.Controllers;

/// <summary>
/// Read-only schema inspection. Schema introspection now lives in the AI engine; these
/// routes keep their original URLs and proxy to it so callers stay behind the gateway's
/// authentication and rate limiting.
/// </summary>
[ApiController]
[Route("schema")]
[EnableRateLimiting(RateLimitingOptions.ApiPolicy)]
public sealed class SchemaController(IAiEngineClient aiEngine) : ControllerBase
{
    [HttpGet("tables")]
    public Task<JsonElement> GetTables(CancellationToken cancellationToken) =>
        aiEngine.GetSchemaAsync("tables", cancellationToken);

    [HttpGet("columns/{table}")]
    public async Task<IActionResult> GetColumns(string table, CancellationToken cancellationToken)
    {
        var schema = await aiEngine.GetSchemaAsync("full", cancellationToken);

        foreach (var entry in schema.EnumerateArray())
        {
            if (entry.TryGetProperty("tableName", out var name) &&
                string.Equals(name.GetString(), table, StringComparison.OrdinalIgnoreCase))
            {
                return Ok(entry.GetProperty("columns"));
            }
        }

        return NotFound(new { error = $"Table '{table}' not found." });
    }

    [HttpGet("relationships")]
    public Task<JsonElement> GetRelationships(CancellationToken cancellationToken) =>
        aiEngine.GetSchemaAsync("relationships", cancellationToken);

    [HttpGet("full")]
    public Task<JsonElement> GetFullSchema(CancellationToken cancellationToken) =>
        aiEngine.GetSchemaAsync("full", cancellationToken);

    [HttpGet("semantic")]
    public Task<JsonElement> GetSemanticDocuments(CancellationToken cancellationToken) =>
        aiEngine.GetSchemaAsync("semantic", cancellationToken);

    [HttpGet("graph")]
    public Task<JsonElement> GetGraph(CancellationToken cancellationToken) =>
        aiEngine.GetSchemaAsync("graph", cancellationToken);
}
