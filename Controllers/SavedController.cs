using System.ComponentModel.DataAnnotations;
using Microsoft.AspNetCore.Mvc;
using Microsoft.AspNetCore.RateLimiting;
using OpsPilotAI.Features.Library;
using OpsPilotAI.Features.Query.Dtos;
using OpsPilotAI.Features.Query.Services;
using OpsPilotAI.Infrastructure.AiEngine;
using OpsPilotAI.Infrastructure.Security;

namespace OpsPilotAI.Controllers;

public sealed class LiteralsRequest
{
    [Required, MinLength(1), MaxLength(20000)]
    public required string Sql { get; init; }
}

public sealed class ParameterPick
{
    [Required] public required string Name { get; init; }
    /// <summary>Position in the list returned by POST /api/saved/literals.</summary>
    public required int LiteralIndex { get; init; }
    /// <summary>"text", "number" or "date"; defaults to what the constant looks like.</summary>
    public string? Type { get; init; }
    [MaxLength(80)] public string? Label { get; init; }
}

public sealed class SaveQuestionRequest
{
    [Required, MinLength(1), MaxLength(100)] public required string Title { get; init; }
    [Required, MinLength(1), MaxLength(2000)] public required string Question { get; init; }
    [Required, MinLength(1), MaxLength(20000)] public required string Sql { get; init; }
    [MaxLength(8)] public IReadOnlyList<ParameterPick>? Parameters { get; init; }
    [MaxLength(64)] public string? SchemaVersion { get; init; }
}

public sealed class RunSavedRequest
{
    public Dictionary<string, string>? Values { get; init; }
}

/// <summary>
/// Saved questions: pin a good answer and re-run its validated SQL without a model, optionally with
/// parameters. Every run goes through the engine guard under the caller's current profile.
/// </summary>
[ApiController]
[Route("api/saved")]
[EnableRateLimiting(RateLimitingOptions.ApiPolicy)]
public sealed class SavedController(
    ILibraryStore library,
    IQueryOrchestrationService orchestration,
    IAiEngineClient aiEngine,
    ISqlValidatorService validator,
    IClientProfileProvider profiles) : ControllerBase
{
    private ClientProfile Client => profiles.For(User);

    public static object Describe(SavedQuestion s) => new
    {
        s.Id, s.Title, s.Question, Sql = s.Template, s.Parameters, s.CreatedAt, s.SchemaVersion,
    };

    [HttpGet]
    public async Task<IActionResult> List(CancellationToken ct) =>
        Ok((await library.ListSavedAsync(Client.ClientId, ct)).Select(Describe));

    /// <summary>The constants in a SQL text, so the user can choose which become parameters.</summary>
    [HttpPost("literals")]
    public IActionResult Literals([FromBody] LiteralsRequest request) =>
        Ok(SqlTemplates.FindLiterals(request.Sql).Select(l => new
        {
            l.Index, l.Value, Type = l.Suggested.ToString().ToLowerInvariant(), l.Context,
        }));

    [HttpPost]
    public async Task<IActionResult> Save([FromBody] SaveQuestionRequest request, CancellationToken ct)
    {
        var client = Client;
        string template;
        List<SavedParameter> parameters;
        try
        {
            var picks = request.Parameters ?? [];
            if (picks.Select(p => p.Name).Distinct().Count() != picks.Count ||
                picks.Select(p => p.LiteralIndex).Distinct().Count() != picks.Count)
                throw new TemplateException("Each parameter needs its own name and its own constant.");

            var literals = SqlTemplates.FindLiterals(request.Sql);
            parameters = [];
            foreach (var pick in picks)
            {
                if (!SqlTemplates.NamePattern().IsMatch(pick.Name))
                    throw new TemplateException($"'{pick.Name}' is not a valid parameter name (lower case letters, digits, _).");
                if (pick.LiteralIndex < 0 || pick.LiteralIndex >= literals.Count)
                    throw new TemplateException($"There is no constant number {pick.LiteralIndex} in the SQL.");
                var literal = literals[pick.LiteralIndex];
                var type = pick.Type is { Length: > 0 } t ? SqlTemplates.ParseType(t) : literal.Suggested;
                SqlTemplates.RenderValue(pick.Name, type, literal.Value); // the default must itself be valid
                parameters.Add(new SavedParameter(pick.Name, type.ToString().ToLowerInvariant(),
                    pick.Label ?? pick.Name.Replace('_', ' '), literal.Value));
            }
            template = SqlTemplates.BuildTemplate(request.Sql,
                picks.Select(p => (p.LiteralIndex, p.Name)));
        }
        catch (TemplateException ex)
        {
            return BadRequest(new { message = ex.Message });
        }

        // Only SQL this client may run can be saved (same guard and validator as a normal answer).
        var check = await aiEngine.CheckSqlAsync(request.Sql, client, ct);
        var (ok, why) = validator.Validate(check.Sql);
        if (!ok) return UnprocessableEntity(new { message = $"That SQL cannot be saved: {why}" });

        var saved = new SavedQuestion(
            Guid.NewGuid().ToString("N")[..12], client.ClientId, request.Title.Trim(), request.Question.Trim(),
            template, parameters, DateTimeOffset.UtcNow, request.SchemaVersion);
        await library.AddSavedAsync(saved, ct);
        return CreatedAtAction(nameof(List), Describe(saved));
    }

    [HttpDelete("{id}")]
    public async Task<IActionResult> Delete(string id, CancellationToken ct) =>
        await library.DeleteSavedAsync(Client.ClientId, id, ct) ? NoContent() : NotFound();

    [HttpPost("{id}/run")]
    public async Task<IActionResult> Run(string id, [FromBody] RunSavedRequest? request, CancellationToken ct)
    {
        var saved = await library.GetSavedAsync(Client.ClientId, id, ct);
        if (saved is null) return NotFound();
        try
        {
            var result = await RunSaved(orchestration, saved, request?.Values, Client, ct);
            return Ok(QueryResponseMapper.From(saved.Question, result));
        }
        catch (TemplateException ex)
        {
            return BadRequest(new { message = ex.Message });
        }
    }

    /// <summary>Renders a saved question with its parameter values and runs it. Shared with boards.</summary>
    public static Task<Features.Query.Models.TextToSqlResult> RunSaved(
        IQueryOrchestrationService orchestration, SavedQuestion saved, IReadOnlyDictionary<string, string>? values,
        ClientProfile client, CancellationToken ct)
    {
        var sql = SqlTemplates.Render(
            saved.Template,
            [.. saved.Parameters.Select(p => (p.Name, SqlTemplates.ParseType(p.Type), p.Default))],
            values);
        return orchestration.ExecuteSqlAsync(saved.Title, sql, client, ct);
    }
}
