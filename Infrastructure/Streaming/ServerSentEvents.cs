using System.Text.Json;

namespace OpsPilotAI.Infrastructure.Streaming;

/// <summary>One server-sent event: a name and a JSON-serialisable payload.</summary>
public sealed record SseEvent(string Name, object Data);

/// <summary>
/// Minimal Server-Sent Events writer. Browsers' EventSource cannot POST or send an X-Api-Key
/// header, so the chat page reads this stream with fetch(); the wire format is standard SSE.
/// </summary>
public static class ServerSentEvents
{
    // Web defaults = camelCase, the same as MVC's JSON output, so result rows and the
    // QueryResponse look identical to POST /api/query.
    private static readonly JsonSerializerOptions Json = new(JsonSerializerDefaults.Web);

    public static void Prepare(HttpResponse response)
    {
        response.ContentType = "text/event-stream";
        response.Headers.CacheControl = "no-cache";
        response.Headers["X-Accel-Buffering"] = "no"; // ask nginx-style proxies not to buffer
        response.HttpContext.Features.Get<Microsoft.AspNetCore.Http.Features.IHttpResponseBodyFeature>()
            ?.DisableBuffering();
    }

    public static async Task WriteAsync(HttpResponse response, SseEvent evt, CancellationToken cancellationToken)
    {
        // Serialised JSON contains no raw newlines, so a single data: line is always enough.
        var payload = $"event: {evt.Name}\ndata: {JsonSerializer.Serialize(evt.Data, Json)}\n\n";
        await response.WriteAsync(payload, cancellationToken);
        await response.Body.FlushAsync(cancellationToken);
    }

    /// <summary>A comment line keeps idle connections open through proxies during long LLM calls.</summary>
    public static async Task WriteKeepAliveAsync(HttpResponse response, CancellationToken cancellationToken)
    {
        await response.WriteAsync(": keep-alive\n\n", cancellationToken);
        await response.Body.FlushAsync(cancellationToken);
    }
}
