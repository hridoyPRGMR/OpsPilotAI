using System.Threading.Channels;
using Microsoft.AspNetCore.Mvc;
using Microsoft.AspNetCore.RateLimiting;
using OpsPilotAI.Common.Exceptions;
using OpsPilotAI.Features.Query.Dtos;
using OpsPilotAI.Features.Query.Models;
using OpsPilotAI.Features.Query.Services;
using OpsPilotAI.Infrastructure.Middleware;
using OpsPilotAI.Infrastructure.Security;
using OpsPilotAI.Infrastructure.Streaming;

namespace OpsPilotAI.Controllers;

/// <summary>
/// Main production endpoints.
///   POST /api/query         — natural language question in, SQL + results out (one JSON response).
///   POST /api/query/stream  — the same pipeline as server-sent events, for the chat UI:
///                             `status` events while it works, then one `result` or `error`.
///
/// Both require an API key (fallback authorization policy) and are rate limited with the
/// stricter "ai" policy because every call triggers LLM inference in the AI engine.
/// On POST /api/query, PipelineException is caught by GlobalExceptionHandlingMiddleware and
/// returned as 422 Unprocessable Entity, so the action stays clean.
/// </summary>
[ApiController]
[Route("api")]
public sealed class QueryController(
    IQueryOrchestrationService orchestration,
    IClientProfileProvider profiles,
    ILogger<QueryController> logger) : ControllerBase
{
    private static readonly TimeSpan KeepAliveInterval = TimeSpan.FromSeconds(15);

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

        var result = await orchestration.ExecuteAsync(
            request.Question, profiles.For(User), history: request.History, cancellationToken: cancellationToken);

        return Ok(ToResponse(request.Question, result));
    }

    /// <summary>
    /// Streams the pipeline as server-sent events: zero or more <c>status</c> events, then exactly
    /// one terminal <c>result</c> (a <see cref="QueryResponse"/>, including clarification requests)
    /// or <c>error</c> event. Failures after the stream starts cannot change the HTTP status, so
    /// they arrive as an <c>error</c> event carrying the status code the plain endpoint would use.
    /// </summary>
    [HttpPost("query/stream")]
    [EnableRateLimiting(RateLimitingOptions.AiPolicy)]
    [Produces("text/event-stream")]
    [ProducesResponseType(StatusCodes.Status200OK)]
    [ProducesResponseType(StatusCodes.Status401Unauthorized)]
    [ProducesResponseType(StatusCodes.Status429TooManyRequests)]
    public async Task StreamQuery([FromBody] QueryRequest request, CancellationToken cancellationToken)
    {
        logger.LogInformation("Streaming query from {Client}: {Question}", User.Identity?.Name, request.Question);

        ServerSentEvents.Prepare(Response);

        // The pipeline writes events into a channel; this loop is the only writer to the response,
        // so events stay ordered and never interleave.
        var channel = Channel.CreateUnbounded<SseEvent>(new UnboundedChannelOptions { SingleReader = true });
        var pipeline = RunPipelineAsync(request.Question, request.History, profiles.For(User), channel.Writer, cancellationToken);

        await Response.StartAsync(cancellationToken);

        while (true)
        {
            using var idle = CancellationTokenSource.CreateLinkedTokenSource(cancellationToken);
            idle.CancelAfter(KeepAliveInterval);
            try
            {
                if (!await channel.Reader.WaitToReadAsync(idle.Token))
                    break; // pipeline finished and the channel is drained
            }
            catch (OperationCanceledException) when (!cancellationToken.IsCancellationRequested)
            {
                await ServerSentEvents.WriteKeepAliveAsync(Response, cancellationToken);
                continue;
            }

            while (channel.Reader.TryRead(out var evt))
                await ServerSentEvents.WriteAsync(Response, evt, cancellationToken);
        }

        await pipeline;
    }

    private async Task RunPipelineAsync(
        string question, IReadOnlyList<ConversationTurn>? history, ClientProfile client,
        ChannelWriter<SseEvent> events, CancellationToken cancellationToken)
    {
        try
        {
            var progress = new ChannelProgress(events);
            var result = await orchestration.ExecuteAsync(question, client, progress, history, cancellationToken);
            events.TryWrite(new SseEvent("result", ToResponse(question, result)));
        }
        catch (OperationCanceledException) when (cancellationToken.IsCancellationRequested)
        {
            // The client went away; nobody is listening.
        }
        catch (Exception ex)
        {
            var (status, message) = ExceptionMapping.Describe(ex);
            if (ex is PipelineException)
                logger.LogWarning("Streaming pipeline failed ({Stage}): {Message}", ((PipelineException)ex).Stage, ex.Message);
            else
                logger.LogError(ex, "Streaming pipeline failed unexpectedly");

            events.TryWrite(new SseEvent("error", new StreamError(
                (int)status, message, (ex as PipelineException)?.Stage.ToString())));
        }
        finally
        {
            events.TryComplete();
        }
    }

    private static QueryResponse ToResponse(string question, TextToSqlResult result) => new(
        Success:               result.Success,
        Question:              question,
        Sql:                   result.ValidatedSql,
        Results:               result.Rows,
        RowCount:              result.RowCount,
        ExecutionTimeMs:       result.ExecutionTimeMs,
        ClarificationNeeded:   result.ClarificationNeeded,
        ClarificationQuestion: result.ClarificationQuestion,
        MaskedColumns:         result.MaskedColumns,
        Summary:               result.Summary,
        ContextQuestion:       result.ContextQuestion,
        SchemaVersion:         result.SchemaVersion,
        Model:                 result.Model);

    /// <summary>Synchronous IProgress: Progress&lt;T&gt; posts to the thread pool and can reorder events.</summary>
    private sealed class ChannelProgress(ChannelWriter<SseEvent> events) : IProgress<QueryProgress>
    {
        public void Report(QueryProgress value) => events.TryWrite(new SseEvent("status", value));
    }

    private sealed record StreamError(int StatusCode, string Message, string? Stage);
}
