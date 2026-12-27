using System.Net;
using System.Text.Json;
using OpsPilotAI.Common.Exceptions;
using OpsPilotAI.Infrastructure.Security;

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
        string question, ClientProfile profile, IReadOnlyList<Features.Query.Dtos.ConversationTurn>? history,
        CancellationToken cancellationToken = default, string? failedSql = null, string? failedError = null) =>
        PostAsync<EngineGenerateSqlResponse>(
            "v1/sql/generate", ToRequest(question, profile, history, failedSql, failedError), cancellationToken);

    public Task<EngineCheckResponse> CheckSqlAsync(
        string sql, ClientProfile profile, CancellationToken cancellationToken = default) =>
        PostAsync<EngineCheckResponse>(
            "v1/sql/check", new EngineCheckRequest(sql, profile.AllowedTables, !profile.CanViewPii), cancellationToken);

    public Task<EngineHealthReport> DatabaseHealthAsync(ClientProfile profile, CancellationToken cancellationToken = default, double growthFactor = 1) =>
        PostAsync<EngineHealthReport>("v1/analysis/db-health", new EngineHealthRequest(profile.AllowedTables, growthFactor), cancellationToken);

    public Task<EngineSetupStatus> SetupStatusAsync(CancellationToken cancellationToken = default) =>
        SendAsync<EngineSetupStatus>(new HttpRequestMessage(HttpMethod.Get, "v1/setup/status"), cancellationToken);

    public Task<EngineImportResult> ImportFileAsync(string filename, byte[] content, bool replace, CancellationToken cancellationToken = default) =>
        SendAsync<EngineImportResult>(
            new HttpRequestMessage(HttpMethod.Post, $"v1/data/import?filename={Uri.EscapeDataString(filename)}&replace={(replace ? "true" : "false")}")
            {
                Content = new ByteArrayContent(content) { Headers = { ContentType = new("application/octet-stream") } }
            },
            cancellationToken);

    public async Task<IReadOnlyList<string>> SuggestQuestionsAsync(ClientProfile profile, CancellationToken cancellationToken = default) =>
        (await PostAsync<EngineSuggestResponse>("v1/schema/suggest", new EngineSuggestRequest(profile.AllowedTables), cancellationToken)).Questions;

    public Task<EngineHealthReport> QueryPlanAsync(string sql, ClientProfile profile, CancellationToken cancellationToken = default) =>
        PostAsync<EngineHealthReport>(
            "v1/analysis/query-plan", new EngineQueryPlanRequest(sql, profile.AllowedTables, !profile.CanViewPii), cancellationToken);

    public async Task AddExampleAsync(
        string question, string sql, string? schemaVersion, CancellationToken cancellationToken = default) =>
        await PostAsync<JsonElement>(
            "v1/examples", new EngineExampleRequest(question, sql, schemaVersion), cancellationToken);

    public async Task PutGlossaryTermAsync(string term, string definition, CancellationToken cancellationToken = default)
    {
        using var request = new HttpRequestMessage(HttpMethod.Put, "v1/glossary")
        {
            Content = JsonContent.Create(new EngineGlossaryRequest(term, definition), options: Json)
        };
        using var response = await http.SendAsync(request, cancellationToken);
        if (!response.IsSuccessStatusCode)
            throw await ToExceptionAsync(request, response, cancellationToken);
    }

    public Task<EnginePromptPreview> PreviewPromptAsync(
        string question, ClientProfile profile, CancellationToken cancellationToken = default) =>
        PostAsync<EnginePromptPreview>("v1/sql/prompt", ToRequest(question, profile), cancellationToken);

    private static EngineQuestionRequest ToRequest(
        string question, ClientProfile profile, IReadOnlyList<Features.Query.Dtos.ConversationTurn>? history = null,
        string? failedSql = null, string? failedError = null) =>
        new(question, AllowedTables: profile.AllowedTables, MaskPii: !profile.CanViewPii,
            History: history?.Select(t => new EngineHistoryTurn(
                t.Question, t.Sql, t.Asked, t.Outcome, t.Note,
                // The request model bounds how many, not how long each is; the engine bounds both.
                t.Assumptions?.Select(a => a.Length <= 300 ? a : a[..300]).ToList())).ToList(),
            FailedSql: failedSql, FailedError: failedError);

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

        // The uploaded file itself was refused (unreadable, too big, a table that already exists). The engine wrote the
        // message for the person who uploaded it.
        if ((int)response.StatusCode is >= 400 and < 500 && error?.Error is { } rejected &&
            string.Equals(error.Stage, "DataImport", StringComparison.OrdinalIgnoreCase))
            return new UploadRejectedException(response.StatusCode, rejected);

        // 422 with a stage = expected pipeline failure (no schema, unsafe SQL after retries, ...).
        if (response.StatusCode == HttpStatusCode.UnprocessableEntity &&
            error?.Error is { } message &&
            Enum.TryParse<PipelineStage>(error.Stage, ignoreCase: true, out var stage))
        {
            return new PipelineException(stage, message);
        }

        // 403 = the caller's table list leaves nothing to query; the message is written for users.
        if (response.StatusCode == HttpStatusCode.Forbidden && error?.Error is { } denied)
            return new PipelineException(PipelineStage.SchemaRetrieval, denied);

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
