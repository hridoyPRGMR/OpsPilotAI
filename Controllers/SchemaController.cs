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
///
/// A client with a table list sees only those tables. The bulk views (full schema, relationships,
/// graph, semantic documents) would reveal the rest, so they are limited to unrestricted clients.
/// </summary>
[ApiController]
[Route("schema")]
[EnableRateLimiting(RateLimitingOptions.ApiPolicy)]
public sealed class SchemaController(IAiEngineClient aiEngine, IClientProfileProvider profiles) : ControllerBase
{
    private ClientProfile Client => profiles.For(User);

    [HttpGet("tables")]
    public async Task<IActionResult> GetTables(CancellationToken cancellationToken)
    {
        var tables = await aiEngine.GetSchemaAsync("tables", cancellationToken);
        if (Client.AllowedTables is null)
            return Ok(tables);

        return Ok(tables.EnumerateArray()
            .Select(t => t.GetString())
            .Where(t => t is not null && Client.MaySee(t))
            .ToList());
    }

    [HttpGet("columns/{table}")]
    public async Task<IActionResult> GetColumns(string table, CancellationToken cancellationToken)
    {
        var schema = await aiEngine.GetSchemaAsync("full", cancellationToken);

        foreach (var entry in schema.EnumerateArray())
        {
            if (entry.TryGetProperty("tableName", out var name) &&
                string.Equals(name.GetString(), table, StringComparison.OrdinalIgnoreCase) &&
                Client.MaySee(name.GetString()!))
            {
                return Ok(entry.GetProperty("columns"));
            }
        }

        return NotFound(new { error = $"Table '{table}' not found." });
    }

    [HttpGet("relationships")]
    public Task<IActionResult> GetRelationships(CancellationToken cancellationToken) =>
        Bulk("relationships", cancellationToken);

    [HttpGet("full")]
    public Task<IActionResult> GetFullSchema(CancellationToken cancellationToken) =>
        Bulk("full", cancellationToken);

    [HttpGet("semantic")]
    public Task<IActionResult> GetSemanticDocuments(CancellationToken cancellationToken) =>
        Bulk("semantic", cancellationToken);

    [HttpGet("graph")]
    public Task<IActionResult> GetGraph(CancellationToken cancellationToken) =>
        Bulk("graph", cancellationToken);

    private async Task<IActionResult> Bulk(string resource, CancellationToken cancellationToken)
    {
        if (Client.AllowedTables is not null)
            return StatusCode(StatusCodes.Status403Forbidden, new
            {
                error = "This API client is limited to specific tables and cannot read the whole schema. " +
                        "Use /schema/tables and /schema/columns/{table}."
            });

        JsonElement result = await aiEngine.GetSchemaAsync(resource, cancellationToken);
        return Ok(result);
    }
}
