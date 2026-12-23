using System.ComponentModel.DataAnnotations;
using Microsoft.AspNetCore.Mvc;
using Microsoft.AspNetCore.RateLimiting;
using OpsPilotAI.Common.Exceptions;
using OpsPilotAI.Features.Library;
using OpsPilotAI.Features.Query.Dtos;
using OpsPilotAI.Features.Query.Services;
using OpsPilotAI.Infrastructure.AiEngine;
using OpsPilotAI.Infrastructure.Middleware;
using OpsPilotAI.Infrastructure.Security;

namespace OpsPilotAI.Controllers;

public sealed class BoardItemRequest
{
    [Required] public required string SavedId { get; init; }
    public Dictionary<string, string>? Values { get; init; }
}

public sealed class BoardRequest
{
    [Required, MinLength(1), MaxLength(100)] public required string Title { get; init; }
    [Required, MaxLength(BoardsController.MaxItems)] public required IReadOnlyList<BoardItemRequest> Items { get; init; }
}

/// <summary>
/// Boards: several saved questions on one page (KPIs, charts, tables). Running a board runs each item
/// on its own; one that fails shows "could not fetch" and does not break the rest.
/// </summary>
[ApiController]
[Route("api/boards")]
[EnableRateLimiting(RateLimitingOptions.ApiPolicy)]
public sealed class BoardsController(
    ILibraryStore library,
    IQueryOrchestrationService orchestration,
    IClientProfileProvider profiles,
    ILogger<BoardsController> logger) : ControllerBase
{
    public const int MaxItems = 12;
    private const int Parallel = 3;
    private static readonly TimeSpan ItemBudget = TimeSpan.FromSeconds(60);

    private ClientProfile Client => profiles.For(User);

    [HttpGet]
    public async Task<IActionResult> List(CancellationToken ct) =>
        Ok((await library.ListBoardsAsync(Client.ClientId, ct)).Select(b => new { b.Id, b.Title, b.Items, b.CreatedAt }));

    [HttpPost]
    public async Task<IActionResult> Create([FromBody] BoardRequest request, CancellationToken ct)
    {
        var board = new Board(Guid.NewGuid().ToString("N")[..12], Client.ClientId, request.Title.Trim(),
            ToItems(request), DateTimeOffset.UtcNow);
        if (!await ItemsExist(request, ct)) return BadRequest(new { message = "One of the saved questions does not exist." });
        await library.UpsertBoardAsync(board, ct);
        return CreatedAtAction(nameof(List), new { board.Id, board.Title, board.Items, board.CreatedAt });
    }

    [HttpPut("{id}")]
    public async Task<IActionResult> Update(string id, [FromBody] BoardRequest request, CancellationToken ct)
    {
        var existing = await library.GetBoardAsync(Client.ClientId, id, ct);
        if (existing is null) return NotFound();
        if (!await ItemsExist(request, ct)) return BadRequest(new { message = "One of the saved questions does not exist." });
        var board = existing with { Title = request.Title.Trim(), Items = ToItems(request) };
        await library.UpsertBoardAsync(board, ct);
        return Ok(new { board.Id, board.Title, board.Items, board.CreatedAt });
    }

    [HttpDelete("{id}")]
    public async Task<IActionResult> Delete(string id, CancellationToken ct) =>
        await library.DeleteBoardAsync(Client.ClientId, id, ct) ? NoContent() : NotFound();

    [HttpGet("{id}/run")]
    public async Task<IActionResult> Run(string id, CancellationToken ct)
    {
        var client = Client;
        var board = await library.GetBoardAsync(client.ClientId, id, ct);
        if (board is null) return NotFound();

        using var gate = new SemaphoreSlim(Parallel);
        var items = await Task.WhenAll(board.Items.Select(async item =>
        {
            await gate.WaitAsync(ct);
            try { return await RunItem(item, client, ct); }
            finally { gate.Release(); }
        }));
        return Ok(new { board.Id, board.Title, GeneratedAt = DateTimeOffset.UtcNow, Items = items });
    }

    private async Task<object> RunItem(BoardItem item, ClientProfile client, CancellationToken ct)
    {
        var saved = await library.GetSavedAsync(client.ClientId, item.SavedId, ct);
        if (saved is null)
            return new { item.SavedId, Title = "(deleted)", Ok = false, Error = "This saved question no longer exists." };

        using var budget = CancellationTokenSource.CreateLinkedTokenSource(ct);
        budget.CancelAfter(ItemBudget);
        try
        {
            var result = await SavedController.RunSaved(orchestration, saved, item.Values, client, budget.Token);
            return new { item.SavedId, saved.Title, Ok = true, Result = QueryResponseMapper.From(saved.Question, result) };
        }
        catch (OperationCanceledException) when (!ct.IsCancellationRequested)
        {
            return new { item.SavedId, saved.Title, Ok = false, Error = "Could not fetch: it took too long." };
        }
        catch (TemplateException ex)
        {
            return new { item.SavedId, saved.Title, Ok = false, Error = $"Could not fetch: {ex.Message}" };
        }
        catch (Exception ex) when (ex is PipelineException or AiEngineException)
        {
            return new { item.SavedId, saved.Title, Ok = false, Error = $"Could not fetch: {ExceptionMapping.Describe(ex).Message}" };
        }
        catch (Exception ex) when (ex is not OperationCanceledException)
        {
            logger.LogError(ex, "Board item {Saved} failed unexpectedly", item.SavedId);
            return new { item.SavedId, saved.Title, Ok = false, Error = "Could not fetch: unexpected error." };
        }
    }

    private static IReadOnlyList<BoardItem> ToItems(BoardRequest request) =>
        [.. request.Items.Select(i => new BoardItem(i.SavedId, i.Values))];

    private async Task<bool> ItemsExist(BoardRequest request, CancellationToken ct)
    {
        foreach (var item in request.Items)
            if (await library.GetSavedAsync(Client.ClientId, item.SavedId, ct) is null)
                return false;
        return true;
    }
}
