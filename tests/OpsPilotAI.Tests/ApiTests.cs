using System.Net;
using System.Net.Http.Json;
using System.Security.Cryptography;
using System.Text;
using System.Text.Json;
using Microsoft.AspNetCore.Hosting;
using Microsoft.AspNetCore.Mvc.Testing;
using Microsoft.Extensions.Configuration;
using Microsoft.Extensions.DependencyInjection;
using Microsoft.Extensions.DependencyInjection.Extensions;
using Microsoft.Extensions.Hosting;
using OpsPilotAI.Features.Feedback;
using OpsPilotAI.Features.Query.Dtos;
using OpsPilotAI.Features.Query.Models;
using OpsPilotAI.Features.Query.Services;
using OpsPilotAI.Infrastructure.AiEngine;
using OpsPilotAI.Infrastructure.Security;
using Xunit;

namespace OpsPilotAI.Tests;

/// <summary>The whole gateway over HTTP, with the AI engine and the database replaced by fakes.</summary>
public sealed class GatewayFactory : WebApplicationFactory<Program>
{
    public const string AdminKey = "admin-key-0123456789";
    public const string AnalystKey = "analyst-key-0123456789";
    public const string HashedKey = "hashed-key-0123456789";

    public FakeEngine Engine { get; } = new();
    public FakeInspector Inspector { get; } = new();
    public FakeExecution Execution { get; } = new();
    public List<AuditEntry> Audit { get; } = [];
    public List<FeedbackEntry> Feedback { get; } = [];

    protected override void ConfigureWebHost(IWebHostBuilder builder)
    {
        builder.UseEnvironment("Testing");
        builder.ConfigureAppConfiguration((_, config) => config.AddInMemoryCollection(new Dictionary<string, string?>
        {
            ["ConnectionStrings:DefaultConnection"] = "Host=127.0.0.1;Port=1;Database=x;Username=x;Password=x;Timeout=1",
            ["AiEngine:BaseUrl"] = "http://127.0.0.1:1",
            ["AiEngine:ApiKey"] = "engine-key-0123456789",
            ["Authentication:ApiKeys:0:ClientId"] = "admin",
            ["Authentication:ApiKeys:0:Key"] = AdminKey,
            ["Authentication:ApiKeys:0:CanViewPii"] = "true",
            ["Authentication:ApiKeys:0:CanCurate"] = "true",
            ["Library:Path"] = Path.Combine(Path.GetTempPath(), "opspilot-tests", $"library-{Guid.NewGuid():N}.json"),
            ["Authentication:ApiKeys:1:ClientId"] = "analyst",
            ["Authentication:ApiKeys:1:Key"] = AnalystKey,
            ["Authentication:ApiKeys:1:AllowedTablesCsv"] = "Bookings,Rooms",
            ["Authentication:ApiKeys:1:DbRole"] = "analyst_ro",
            ["Authentication:ApiKeys:2:ClientId"] = "hashed",
            ["Authentication:ApiKeys:2:KeySha256"] = Convert.ToHexString(SHA256.HashData(Encoding.UTF8.GetBytes(HashedKey))),
            ["Authentication:ApiKeys:2:CanViewPii"] = "true",
            ["RateLimiting:AiPermitLimit"] = "1000",
            ["Serilog:WriteTo:0:Name"] = "Console",
            ["Serilog:WriteTo:1:Name"] = "Console",
            ["Audit:Path"] = Path.Combine(Path.GetTempPath(), "opspilot-tests", "audit-.log"),
        }));
        builder.ConfigureServices(services =>
        {
            services.RemoveAll<IHostedService>();   // the startup privilege check would try to reach a database
            services.RemoveAll<IAiEngineClient>();
            services.AddSingleton<IAiEngineClient>(Engine);
            services.RemoveAll<IQueryExecutionService>();
            services.AddSingleton<IQueryExecutionService>(Execution);
            services.RemoveAll<OpsPilotAI.Features.Setup.IDatabaseInspector>();
            services.AddSingleton<OpsPilotAI.Features.Setup.IDatabaseInspector>(Inspector);
            services.RemoveAll<IQueryAudit>();
            services.AddSingleton<IQueryAudit>(new ListAudit(Audit));
            services.RemoveAll<IFeedbackStore>();
            services.AddSingleton<IFeedbackStore>(new ListFeedback(Feedback));
        });
    }

    public HttpClient ClientFor(string key)
    {
        var client = CreateClient();
        client.DefaultRequestHeaders.Add("X-Api-Key", key);
        return client;
    }

    private sealed class ListFeedback(List<FeedbackEntry> entries) : IFeedbackStore
    {
        public Task AddAsync(FeedbackEntry entry, CancellationToken ct = default)
        {
            lock (entries) entries.Add(entry);
            return Task.CompletedTask;
        }
    }

    private sealed class ListAudit(List<AuditEntry> entries) : IQueryAudit
    {
        public void Record(AuditEntry entry) { lock (entries) entries.Add(entry); }
    }
}

public sealed class FakeEngine : IAiEngineClient
{
    public string? Sql { get; set; } = "SELECT \"Id\", \"Email\" FROM \"Users\" LIMIT 5";
    public IReadOnlyList<string> Masked { get; set; } = [];
    public ClientProfile? LastProfile { get; private set; }

    public IReadOnlyList<ConversationTurn>? LastHistory { get; private set; }
    public int? BasedOnTurn { get; set; } // null = the last turn

    public List<(string Question, string Sql, string? Version)> Examples { get; } = [];
    public List<(string Term, string Definition)> Terms { get; } = [];
    public List<string> Checked { get; } = [];

    public Task<EngineCheckResponse> CheckSqlAsync(string sql, ClientProfile profile, CancellationToken ct = default)
    {
        Checked.Add(sql);
        if (sql.Contains("Secrets", StringComparison.OrdinalIgnoreCase))
            throw new Common.Exceptions.PipelineException(Common.Exceptions.PipelineStage.SqlValidation, "Table 'Secrets' is not available.");
        if (profile.AllowedTables is not null && sql.Contains("\"Users\"", StringComparison.Ordinal))
            throw new Common.Exceptions.PipelineException(Common.Exceptions.PipelineStage.SqlValidation, "Table 'Users' is not available to this client.");
        return Task.FromResult(new EngineCheckResponse(sql, ["Bookings"], []));
    }

    public Task AddExampleAsync(string question, string sql, string? schemaVersion, CancellationToken ct = default)
    {
        Examples.Add((question, sql, schemaVersion));
        return Task.CompletedTask;
    }

    public Task PutGlossaryTermAsync(string term, string definition, CancellationToken ct = default)
    {
        Terms.Add((term, definition));
        return Task.CompletedTask;
    }

    public Task<EngineGenerateSqlResponse> GenerateSqlAsync(
        string question, ClientProfile profile, IReadOnlyList<ConversationTurn>? history, CancellationToken ct = default, string? failedSql = null, string? failedError = null)
    {
        LastProfile = profile;
        LastHistory = history;
        return Task.FromResult(new EngineGenerateSqlResponse(Sql, ["Users"], ["Users"], 0.9, false, null, 1, "fake-model", Masked, "v123", "comparison", BasedOnTurn ?? history?.Count ?? 0));
    }

    public EngineSetupStatus? Status { get; set; } = new(true, null, "public", 3, 3, "fake-llm", null, "fake-embed", 8);

    public Task<EngineSetupStatus> SetupStatusAsync(CancellationToken ct = default) =>
        Status is { } s ? Task.FromResult(s) : throw new HttpRequestException("engine at http://10.0.0.7:8000 is down");

    public List<(string Name, byte[] Content, bool Replace)> Imported { get; } = [];
    public Exception? ImportError { get; set; }

    public Task<EngineImportResult> ImportFileAsync(string filename, byte[] content, bool replace, CancellationToken ct = default)
    {
        if (ImportError is { } error) throw error;
        Imported.Add((filename, content, replace));
        return Task.FromResult(new EngineImportResult(
            [new EngineImportedTable(Path.GetFileNameWithoutExtension(filename), 1, ["a", "b"], filename, null)], true, null));
    }

    public Task<IReadOnlyList<string>> SuggestQuestionsAsync(ClientProfile profile, CancellationToken ct = default) =>
        Task.FromResult<IReadOnlyList<string>>(["How many users do we have?", "Which room is booked most often?"]);

    public Task<EngineHealthReport> QueryPlanAsync(string sql, ClientProfile profile, CancellationToken ct = default) =>
        Task.FromResult(new EngineHealthReport("This query looks efficient.", [], [new Dictionary<string, object?> { ["step"] = "Index Scan on Users", ["cost"] = 8.3 }]));

    public Task<EngineHealthReport> DatabaseHealthAsync(ClientProfile profile, CancellationToken ct = default, double growthFactor = 1) =>
        Task.FromResult(new EngineHealthReport("Checked 1 tables: nothing to fix.", [], [new Dictionary<string, object?> { ["table"] = "Users", ["rows"] = 3 }]));

    public Task<EnginePromptPreview> PreviewPromptAsync(string question, ClientProfile profile, CancellationToken ct = default) =>
        Task.FromResult(new EnginePromptPreview("system", question, ["Users"]));

    public Task<IReadOnlyList<EngineSchemaMatch>> RetrieveSchemaAsync(string query, int topK, CancellationToken ct = default) =>
        Task.FromResult<IReadOnlyList<EngineSchemaMatch>>([]);

    public Task<EngineIndexResult> RebuildSchemaIndexAsync(CancellationToken ct = default) =>
        Task.FromResult(new EngineIndexResult(1, 1));

    public Task<JsonElement> GetSchemaAsync(string resource, CancellationToken ct = default) =>
        Task.FromResult(JsonDocument.Parse(resource switch
        {
            "tables" => "[\"Bookings\",\"Rooms\",\"Users\"]",
            "full" => "[{\"tableName\":\"Users\",\"columns\":[{\"name\":\"Id\"}]},{\"tableName\":\"Rooms\",\"columns\":[{\"name\":\"Number\"}]}]",
            _ => "[]",
        }).RootElement.Clone());
}

public sealed class FakeExecution : IQueryExecutionService
{
    public string? LastSql { get; private set; }
    public string? LastRole { get; private set; }

    public void Reset() { LastSql = null; LastRole = null; }

    public Task<ExecutionResult> ExecuteAsync(string sql, string? dbRole = null, CancellationToken ct = default)
    {
        LastSql = sql;
        LastRole = dbRole;
        IReadOnlyList<object> rows =
        [
            new Dictionary<string, object?> { ["Id"] = 1, ["Email"] = "ana@example.com" },
            new Dictionary<string, object?> { ["Id"] = 2, ["Email"] = "bo@example.com" },
        ];
        return Task.FromResult(new ExecutionResult { Success = true, Rows = rows, RowCount = 2, Message = "ok" });
    }
}

public class ApiTests(GatewayFactory factory) : IClassFixture<GatewayFactory>
{
    private static StringContent Question(string text = "who are the users?") =>
        new(JsonSerializer.Serialize(new { question = text }), Encoding.UTF8, "application/json");

    [Fact]
    public async Task A_missing_or_wrong_key_is_401()
    {
        var anonymous = factory.CreateClient();
        Assert.Equal(HttpStatusCode.Unauthorized, (await anonymous.PostAsync("/api/query", Question())).StatusCode);
        Assert.Equal(HttpStatusCode.Unauthorized, (await factory.ClientFor("nope-nope-nope-nope").GetAsync("/api/session")).StatusCode);
    }

    [Theory]
    [InlineData(GatewayFactory.AdminKey, "admin")]
    [InlineData(GatewayFactory.AnalystKey, "analyst")]
    [InlineData(GatewayFactory.HashedKey, "hashed")]
    public async Task Keys_identify_the_client_including_hashed_keys(string key, string expected)
    {
        var body = await factory.ClientFor(key).GetFromJsonAsync<JsonElement>("/api/session");
        Assert.Equal(expected, body.GetProperty("clientId").GetString());
    }

    [Fact]
    public async Task The_client_profile_reaches_the_engine_and_the_executor()
    {
        var res = await factory.ClientFor(GatewayFactory.AnalystKey).PostAsync("/api/query", Question());

        Assert.True(res.StatusCode == HttpStatusCode.OK, await res.Content.ReadAsStringAsync());
        Assert.Equal(["Bookings", "Rooms"], factory.Engine.LastProfile!.AllowedTables);
        Assert.False(factory.Engine.LastProfile.CanViewPii);
        Assert.Equal("analyst_ro", factory.Execution.LastRole);
    }

    [Fact]
    public async Task Personal_data_is_masked_for_clients_without_permission()
    {
        var restricted = await (await factory.ClientFor(GatewayFactory.AnalystKey).PostAsync("/api/query", Question()))
            .Content.ReadFromJsonAsync<JsonElement>();
        var rows = restricted.GetProperty("results");
        Assert.Equal("***", rows[0].GetProperty("Email").GetString());
        Assert.Equal(1, rows[0].GetProperty("Id").GetInt32());
        Assert.Equal("Email", restricted.GetProperty("maskedColumns")[0].GetString());

        var operatorView = await (await factory.ClientFor(GatewayFactory.AdminKey).PostAsync("/api/query", Question()))
            .Content.ReadFromJsonAsync<JsonElement>();
        Assert.Equal("ana@example.com", operatorView.GetProperty("results")[0].GetProperty("Email").GetString());
    }

    [Fact]
    public async Task The_gateway_blocks_dangerous_sql_even_if_the_engine_returns_it()
    {
        factory.Engine.Sql = "SELECT pg_read_file('/etc/passwd')";
        try
        {
            var res = await factory.ClientFor(GatewayFactory.AdminKey).PostAsync("/api/query", Question());
            Assert.Equal(HttpStatusCode.UnprocessableEntity, res.StatusCode);
            Assert.Contains("not allowed", await res.Content.ReadAsStringAsync());
        }
        finally { factory.Engine.Sql = "SELECT \"Id\", \"Email\" FROM \"Users\" LIMIT 5"; }
    }

    [Fact]
    public async Task Every_question_is_audited_with_who_what_and_outcome()
    {
        factory.Audit.Clear();
        await factory.ClientFor(GatewayFactory.AnalystKey).PostAsync("/api/query", Question("audit me please"));

        var entry = Assert.Single(factory.Audit);
        Assert.Equal("analyst", entry.ClientId);
        Assert.Equal("audit me please", entry.Question);
        Assert.Equal("ok", entry.Outcome);
        Assert.Equal(2, entry.RowCount);
        Assert.Contains("Email", entry.MaskedColumns!);
        Assert.Contains("SELECT", entry.Sql);
    }

    [Fact]
    public async Task Blocked_questions_are_audited_too()
    {
        factory.Audit.Clear();
        factory.Engine.Sql = "DROP TABLE users";
        try
        {
            await factory.ClientFor(GatewayFactory.AdminKey).PostAsync("/api/query", Question("drop it"));
        }
        finally { factory.Engine.Sql = "SELECT \"Id\", \"Email\" FROM \"Users\" LIMIT 5"; }

        var entry = Assert.Single(factory.Audit);
        Assert.Equal("blocked", entry.Outcome);
        Assert.Equal("SqlValidation", entry.Stage);
    }

    [Fact]
    public async Task Restricted_clients_see_only_their_tables_in_the_schema()
    {
        var analyst = factory.ClientFor(GatewayFactory.AnalystKey);

        var tables = await analyst.GetFromJsonAsync<string[]>("/schema/tables");
        Assert.Equal(["Bookings", "Rooms"], tables!);

        Assert.Equal(HttpStatusCode.OK, (await analyst.GetAsync("/schema/columns/Rooms")).StatusCode);
        Assert.Equal(HttpStatusCode.NotFound, (await analyst.GetAsync("/schema/columns/Users")).StatusCode);
        Assert.Equal(HttpStatusCode.Forbidden, (await analyst.GetAsync("/schema/full")).StatusCode);
        Assert.Equal(HttpStatusCode.Forbidden, (await analyst.GetAsync("/schema/graph")).StatusCode);

        var admin = factory.ClientFor(GatewayFactory.AdminKey);
        Assert.Equal(3, (await admin.GetFromJsonAsync<string[]>("/schema/tables"))!.Length);
        Assert.Equal(HttpStatusCode.OK, (await admin.GetAsync("/schema/full")).StatusCode);
    }

    [Fact]
    public async Task Diagnostics_that_bypass_the_policy_are_operator_only()
    {
        var analyst = factory.ClientFor(GatewayFactory.AnalystKey);
        var runSql = new StringContent("""{"sql":"SELECT 1"}""", Encoding.UTF8, "application/json");

        Assert.Equal(HttpStatusCode.Forbidden, (await analyst.PostAsync("/diagnostics/execute", runSql)).StatusCode);
        Assert.Equal(HttpStatusCode.Forbidden, (await analyst.PostAsync("/diagnostics/generate-sql", Question())).StatusCode);
        Assert.Equal(HttpStatusCode.Forbidden, (await analyst.PostAsync("/diagnostics/populate-vector-db", null)).StatusCode);
        Assert.Equal(HttpStatusCode.Forbidden, (await analyst.GetAsync("/diagnostics/retrieve?query=users")).StatusCode);

        var admin = factory.ClientFor(GatewayFactory.AdminKey);
        var again = new StringContent("""{"sql":"SELECT 1"}""", Encoding.UTF8, "application/json");
        Assert.Equal(HttpStatusCode.OK, (await admin.PostAsync("/diagnostics/execute", again)).StatusCode);
    }

    [Fact]
    public async Task The_stream_endpoint_applies_the_same_policy()
    {
        var res = await factory.ClientFor(GatewayFactory.AnalystKey).PostAsync("/api/query/stream", Question());
        var text = await res.Content.ReadAsStringAsync();

        Assert.Equal(HttpStatusCode.OK, res.StatusCode);
        Assert.Contains("event: result", text);
        Assert.Contains("***", text);
        Assert.DoesNotContain("ana@example.com", text);
    }

    [Fact]
    public async Task Follow_up_history_reaches_the_engine_and_the_answer_names_its_context()
    {
        var body = JsonSerializer.Serialize(new
        {
            question = "and their emails?",
            history = new[] { new { question = "who stayed in room 101?", sql = "SELECT 1" } },
        });
        var res = await factory.ClientFor(GatewayFactory.AdminKey)
            .PostAsync("/api/query", new StringContent(body, Encoding.UTF8, "application/json"));
        res.EnsureSuccessStatusCode();
        var json = JsonDocument.Parse(await res.Content.ReadAsStringAsync()).RootElement;

        Assert.Equal("who stayed in room 101?", json.GetProperty("contextQuestion").GetString());
        Assert.Equal("comparison", json.GetProperty("presentation").GetString());   // the engine's hint reaches the browser
        Assert.Equal("who stayed in room 101?", factory.Engine.LastHistory![0].Question);
        Assert.Equal("v123", json.GetProperty("schemaVersion").GetString());
        Assert.Equal("fake-model", json.GetProperty("model").GetString());
        Assert.StartsWith("2 rows.", json.GetProperty("summary").GetString());
    }

    [Fact]
    public async Task The_answer_names_the_turn_the_model_built_on_not_just_the_last_one()
    {
        factory.Engine.BasedOnTurn = 1;
        var body = JsonSerializer.Serialize(new
        {
            question = "and their emails?",
            history = new[] { new { question = "who stayed in room 101?", sql = "SELECT 1" }, new { question = "how many rooms?", sql = "SELECT 2" } },
        });
        var res = await factory.ClientFor(GatewayFactory.AdminKey)
            .PostAsync("/api/query", new StringContent(body, Encoding.UTF8, "application/json"));
        res.EnsureSuccessStatusCode();
        var json = JsonDocument.Parse(await res.Content.ReadAsStringAsync()).RootElement;

        Assert.Equal("who stayed in room 101?", json.GetProperty("contextQuestion").GetString());
        Assert.Equal("comparison", json.GetProperty("presentation").GetString());   // the engine's hint reaches the browser
        Assert.Equal("who stayed in room 101?", factory.Engine.LastHistory![0].Question);
        Assert.Equal("v123", json.GetProperty("schemaVersion").GetString());
        Assert.Equal("fake-model", json.GetProperty("model").GetString());
        Assert.StartsWith("2 rows.", json.GetProperty("summary").GetString());
        factory.Engine.BasedOnTurn = null;
    }

    [Fact]
    public async Task Too_much_history_is_rejected()
    {
        var turns = Enumerable.Range(0, 6).Select(i => new { question = $"q{i}" });
        var body = JsonSerializer.Serialize(new { question = "and now?", history = turns });
        var res = await factory.ClientFor(GatewayFactory.AdminKey)
            .PostAsync("/api/query", new StringContent(body, Encoding.UTF8, "application/json"));
        Assert.Equal(HttpStatusCode.BadRequest, res.StatusCode);
    }

    [Fact]
    public async Task Feedback_is_stored_with_the_client_and_schema_version()
    {
        var body = JsonSerializer.Serialize(new
        {
            question = "how many rooms?", sql = "SELECT 1", rating = "wrong",
            correction = "SELECT count(*) FROM \"Rooms\"", schemaVersion = "v123",
        });
        var res = await factory.ClientFor(GatewayFactory.AnalystKey)
            .PostAsync("/api/feedback", new StringContent(body, Encoding.UTF8, "application/json"));
        Assert.Equal(HttpStatusCode.NoContent, res.StatusCode);
        var saved = factory.Feedback.Last();
        Assert.Equal("analyst", saved.ClientId);
        Assert.Equal("wrong", saved.Rating);
        Assert.Equal("v123", saved.SchemaVersion);
        Assert.Contains("Rooms", saved.Correction);
    }

    [Fact]
    public async Task Feedback_needs_a_valid_rating_and_a_key()
    {
        var bad = new StringContent("{\"question\":\"x\",\"rating\":\"meh\"}", Encoding.UTF8, "application/json");
        Assert.Equal(HttpStatusCode.BadRequest, (await factory.ClientFor(GatewayFactory.AdminKey).PostAsync("/api/feedback", bad)).StatusCode);
        var ok = new StringContent("{\"question\":\"x\",\"rating\":\"correct\"}", Encoding.UTF8, "application/json");
        Assert.Equal(HttpStatusCode.Unauthorized, (await factory.CreateClient().PostAsync("/api/feedback", ok)).StatusCode);
    }
}
