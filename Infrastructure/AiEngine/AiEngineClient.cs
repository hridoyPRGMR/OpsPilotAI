using System.Net;
using System.Text.Json;
using OpsPilotAI.Common.Exceptions;

namespace OpsPilotAI.Infrastructure.AiEngine;

/// <summary>
/// HttpClient-based implementation of <see cref="IAiEngineClient"/>.
/// BaseAddress, the X-Engine-Key header, timeouts and retries are configured at registration
/// (see Program.cs) so this class only deals with the HTTP contract.
/// </summary>
public sealed class AiEngineClient(HttpClient http, ILogger<AiEngineClient> logger) : IAiEngineClient
{
    public const string EngineKeyHeader = "X-Engine-Key";

    private static readonly JsonSerializerOptions Json = new(JsonSerializerDefaults.Web);

    private static readonly HashSet<string> SchemaResources =
        new(StringComparer.OrdinalIgnoreCase) { "tables", "full", "relationships", "graph", "semantic" };

    public Task<EngineGenerateSqlResponse> GenerateSqlAsync(
        string question, CancellationToken cancellationToken = default) =>
        PostAsync<EngineGenerateSqlResponse>("v1/sql/generate", new EngineQuestionRequest(question), cancellationToken);

    public Task<EnginePromptPreview> PreviewPromptAsync(
        string question, CancellationToken cancellationToken = default) =>
        PostAsync<EnginePromptPreview>("v1/sql/prompt", new EngineQuestionRequest(question), cancellationToken);

    public async Task<IReadOnlyList<EngineSchemaMatch>> RetrieveSchemaAsync(
        string query, int topK, CancellationToken cancellationToken = default)
    {
        var uri = $"v1/schema/retrieve?query={Uri.EscapeDataString(query)}&topK={topK}";
        return await SendAsync<List<EngineSchemaMatch>>(new HttpRequestMessage(HttpMethod.Get, uri), cancellationToken);
    }

    public Task<EngineIndexResult> RebuildSchemaIndexAsync(CancellationToken cancellationToken = default) =>
        SendAsync<EngineIndexResult>(new HttpRequestMessage(HttpMethod.Post, "v1/schema/index"), cancellationToken);

    public Task<JsonElement> GetSchemaAsync(string resource, CancellationToken cancellationToken = default)
    {
        if (!SchemaResources.Contains(resource))
            throw new ArgumentException($"Unknown schema resource '{resource}'.", nameof(resource));

        return SendAsync<JsonElement>(
            new HttpRequestMessage(HttpMethod.Get, $"v1/schema/{resource.ToLowerInvariant()}"), cancellationToken);
    }

    private Task<T> PostAsync<T>(string path, object body, CancellationToken cancellationToken) =>
        SendAsync<T>(new HttpRequestMessage(HttpMethod.Post, path) { Content = JsonContent.Create(body, options: Json) },
            cancellationToken);

    private async Task<T> SendAsync<T>(HttpRequestMessage request, CancellationToken cancellationToken)
    {
        using (request)
        using (var response = await http.SendAsync(request, cancellationToken))
        {
            if (response.IsSuccessStatusCode)
            {
                return await response.Content.ReadFromJsonAsync<T>(Json, cancellationToken)
                       ?? throw new AiEngineException(HttpStatusCode.BadGateway, "AI engine returned an empty body.");
            }

            throw await ToExceptionAsync(request, response, cancellationToken);
        }
    }

    private async Task<Exception> ToExceptionAsync(
        HttpRequestMessage request, HttpResponseMessage response, CancellationToken cancellationToken)
    {
        var raw = await response.Content.ReadAsStringAsync(cancellationToken);
        var error = TryParseError(raw);

        logger.LogWarning("AI engine {Method} {Path} failed — {Status}: {Body}",
            request.Method, request.RequestUri, (int)response.StatusCode, raw);

        // 422 with a stage = expected pipeline failure (no schema, unsafe SQL after retries, ...).
        if (response.StatusCode == HttpStatusCode.UnprocessableEntity &&
            error?.Error is { } message &&
            Enum.TryParse<PipelineStage>(error.Stage, ignoreCase: true, out var stage))
        {
            return new PipelineException(stage, message);
        }

        if (response.StatusCode == HttpStatusCode.Unauthorized)
        {
            logger.LogError("AI engine rejected the service key — check AiEngine:ApiKey / ENGINE_API_KEY.");
            return new AiEngineException(HttpStatusCode.BadGateway, "AI engine authentication failed.");
        }

        // 503 at the generation stage = the model provider is overloaded or unreachable. The engine
        // wrote that message for end users (no provider internals), so pass it through.
        if (response.StatusCode == HttpStatusCode.ServiceUnavailable &&
            string.Equals(error?.Stage, nameof(PipelineStage.SqlGeneration), StringComparison.OrdinalIgnoreCase) &&
            error?.Error is { } busy)
        {
            return new AiEngineException(HttpStatusCode.ServiceUnavailable, busy, publicMessage: busy);
        }

        var upstream = response.StatusCode == HttpStatusCode.GatewayTimeout
            ? HttpStatusCode.GatewayTimeout
            : HttpStatusCode.BadGateway;

        return new AiEngineException(upstream, error?.Error ?? $"AI engine returned {(int)response.StatusCode}.");
    }

    private static EngineErrorBody? TryParseError(string raw)
    {
        try
        {
            return JsonSerializer.Deserialize<EngineErrorBody>(raw, Json);
        }
        catch (JsonException)
        {
            return null;
        }
    }
}
