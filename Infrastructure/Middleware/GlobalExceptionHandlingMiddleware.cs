using System.Net;
using OpsPilotAI.Common.Exceptions;
using OpsPilotAI.Infrastructure.AiEngine;
using Polly.CircuitBreaker;
using Polly.Timeout;

namespace OpsPilotAI.Infrastructure.Middleware;

/// <summary>
/// Catches all unhandled exceptions and returns a consistent JSON error envelope.
///
/// Key improvements over the original:
///   - Stack trace is ONLY included in Development (was leaked in all environments)
///   - PipelineException mapped to 422 Unprocessable Entity (it's a semantic failure, not 400/500)
///   - Uses IWebHostEnvironment to distinguish environments
///   - ErrorResponse is a record for immutability
/// </summary>
public sealed class GlobalExceptionHandlingMiddleware(
    RequestDelegate next,
    ILogger<GlobalExceptionHandlingMiddleware> logger,
    IWebHostEnvironment env)
{
    public async Task InvokeAsync(HttpContext context)
    {
        try
        {
            await next(context);
        }
        catch (OperationCanceledException) when (context.RequestAborted.IsCancellationRequested)
        {
            // The caller disconnected (e.g. pressed Stop in the chat): not an error, and there
            // is nobody left to send a response to.
            logger.LogInformation("Request cancelled by the client — {Method} {Path}",
                context.Request.Method, context.Request.Path);
        }
        catch (Exception ex)
        {
            logger.LogError(ex,
                "Unhandled exception — {Method} {Path}",
                context.Request.Method,
                context.Request.Path);

            // A streaming response has already sent its headers: a JSON error body cannot be
            // added (that would throw again). The stream reports its own failures as events.
            if (context.Response.HasStarted)
                return;

            await HandleExceptionAsync(context, ex);
        }
    }

    private Task HandleExceptionAsync(HttpContext context, Exception exception)
    {
        context.Response.ContentType = "application/json";

        var (statusCode, message) = ExceptionMapping.Describe(exception);

        context.Response.StatusCode = (int)statusCode;

        var response = new ErrorResponse(
            StatusCode: (int)statusCode,
            Message: message,
            Detail: env.IsDevelopment() ? exception.Message : null,
            StackTrace: env.IsDevelopment() ? exception.StackTrace : null,
            Timestamp: DateTime.UtcNow
        );

        return context.Response.WriteAsJsonAsync(response);
    }
}

/// <summary>
/// The single place that decides which HTTP status and user-facing message an exception maps to.
/// Shared by the middleware (normal responses) and the streaming endpoint, which has already sent
/// its headers by the time a failure occurs and so reports the same mapping as an event.
/// </summary>
public static class ExceptionMapping
{
    public static (HttpStatusCode StatusCode, string Message) Describe(Exception exception) => exception switch
    {
        PipelineException => (HttpStatusCode.UnprocessableEntity, exception.Message),
        AiEngineException engine => (engine.UpstreamStatus,
            engine.PublicMessage ?? "The AI engine failed to process the request."),
        BrokenCircuitException => (HttpStatusCode.ServiceUnavailable, "The AI engine is temporarily unavailable."),
        TimeoutRejectedException => (HttpStatusCode.GatewayTimeout, "The AI engine timed out."),
        ArgumentNullException or ArgumentException => (HttpStatusCode.BadRequest, "Invalid request parameters."),
        InvalidOperationException => (HttpStatusCode.BadRequest, exception.Message),
        TimeoutException or TaskCanceledException => (HttpStatusCode.RequestTimeout, "The request timed out."),
        HttpRequestException => (HttpStatusCode.ServiceUnavailable, "A downstream service is unavailable."),
        _ => (HttpStatusCode.InternalServerError, "An unexpected error occurred.")
    };
}

public sealed record ErrorResponse(
    int StatusCode,
    string Message,
    string? Detail,
    string? StackTrace,
    DateTime Timestamp);
