using OpsPilotAI.Infrastructure.Dialects.Postgres;
using System.Net;
using System.Net.Http.Json;
using System.Text.Json;
using OpsPilotAI.Features.Setup;
using OpsPilotAI.Infrastructure.AiEngine;
using Xunit;

namespace OpsPilotAI.Tests;

public sealed class FakeInspector : IDatabaseInspector
{
    public DatabaseInspection Configured { get; set; } = new(true, null, "hotel", "opspilot_reader", []);
    public ConnectionParts? Tested { get; private set; }

    public Task<DatabaseInspection> InspectConfiguredAsync(CancellationToken cancellationToken) => Task.FromResult(Configured);

    public Task<DatabaseInspection> TestAsync(ConnectionParts parts, string schema, CancellationToken cancellationToken)
    {
        Tested = parts;
        return Task.FromResult(new DatabaseInspection(true, null, parts.Database, parts.Username,
            parts.Username == "postgres" ? ["is a SUPERUSER (can read and write everything, including server files)"] : [], 12, "17.2"));
    }
}

public class SetupGuideTests
{
    private static readonly ISetupGuide Guide = new PostgresSetupGuide();

    [Theory]
    [InlineData("postgresql://ana:s3cret%21@db.example.com:6543/hotel?sslmode=require", "db.example.com", 6543, "hotel", "ana", "s3cret!", "require")]
    [InlineData("postgres://ana@db.example.com/hotel", "db.example.com", 5432, "hotel", "ana", "", "prefer")]
    [InlineData("Host=db.example.com;Port=6543;Database=hotel;Username=ana;Password=s3cret!;SSL Mode=Require", "db.example.com", 6543, "hotel", "ana", "s3cret!", "require")]
    [InlineData("host=db.example.com port=6543 dbname=hotel user=ana password='s3cret!' sslmode=disable", "db.example.com", 6543, "hotel", "ana", "s3cret!", "disable")]
    [InlineData("Server=db.example.com;Initial Catalog=hotel;User Id=ana;Pwd=s3cret!", "db.example.com", 5432, "hotel", "ana", "s3cret!", "prefer")]
    public void Every_usual_connection_string_shape_is_understood(string input, string host, int port, string db, string user, string password, string ssl)
    {
        Assert.True(Guide.TryParse(input, out var p, out var error), error);
        Assert.Equal(new ConnectionParts(host, port, db, user, password, ssl), p);
    }

    [Theory]
    [InlineData("")]
    [InlineData("hello")]
    [InlineData("Host=a;Database=b")]                       // no user
    [InlineData("Host=a;Username=u;Database=b;Port=99999")]
    [InlineData("Host=a;Username=u;Database=b\nHost=evil")]
    public void Anything_else_is_refused_with_a_reason(string input)
    {
        Assert.False(Guide.TryParse(input, out _, out var error));
        Assert.NotEmpty(error);
    }

    [Fact]
    public void Only_six_things_are_taken_from_the_pasted_text()
    {
        // A certificate path or a password file keyword must not be able to reach the driver.
        Assert.True(Guide.TryParse("Host=a;Database=b;Username=u;Password=p;SSL Certificate=/etc/shadow;Passfile=/etc/passwd;Options=-c x=y", out var p, out _));
        Assert.Equal(new ConnectionParts("a", 5432, "b", "u", "p", "prefer"), p);
    }

    [Fact]
    public void Names_are_quoted_so_a_hostile_database_name_cannot_break_out_of_the_statement()
    {
        var sql = Guide.ReadOnlyRoleSql("hotel\"; DROP TABLE users; --", "pub\"lic");
        Assert.Contains("DATABASE \"hotel\"\"; DROP TABLE users; --\"", sql);
        Assert.Contains("SCHEMA \"pub\"\"lic\"", sql);
        Assert.Contains("NOSUPERUSER NOCREATEDB NOCREATEROLE", sql);
        Assert.DoesNotContain("INSERT", sql);
    }

    [Fact]
    public void The_env_block_never_repeats_the_password()
    {
        Guide.TryParse("postgresql://ana:s3cret!@db.example.com/hotel", out var p, out _);
        Assert.DoesNotContain("s3cret", Guide.EnvBlock(p, useReaderRole: false));
        var withReader = Guide.EnvBlock(p, useReaderRole: true);
        Assert.DoesNotContain("s3cret", withReader);
        Assert.Contains("TARGET_DB_USER=opspilot_reader", withReader);
        Assert.DoesNotContain('\r', withReader);
        Assert.Contains("TARGET_DB_HOST=db.example.com", withReader);
        Guide.TryParse("Host=localhost;Database=d;Username=u;Password=p", out var local, out _);
        Assert.Contains("TARGET_DB_HOST=host.docker.internal", Guide.EnvBlock(local, useReaderRole: false));   // localhost would be the container
    }

    [Fact]
    public void A_failure_is_described_by_kind_and_never_with_the_driver_text()
    {
        var wrong = new Npgsql.PostgresException("secret host 10.0.0.5 user ana", "FATAL", "FATAL", "28P01");
        var reason = Guide.Reason(wrong, "db", 5432);
        Assert.Equal("The database refused the user name or password.", reason);
        Assert.DoesNotContain("10.0.0.5", reason);
        Assert.Contains("did not answer", Guide.Reason(new TimeoutException(), "db", 5432));
    }

    [Theory]
    [InlineData("localhost", true)]
    [InlineData("127.0.0.1", true)]
    [InlineData("db.example.com", false)]
    [InlineData("host.docker.internal", false)]
    public void Localhost_is_flagged_because_inside_docker_it_means_the_container(string host, bool flagged) =>
        Assert.Equal(flagged, ConnectionHints.IsLocalHost(host));
}

public class SetupApiTests(GatewayFactory factory) : IClassFixture<GatewayFactory>
{
    [Fact]
    public async Task An_operator_gets_the_checklist_and_it_says_ready()
    {
        var res = await factory.ClientFor(GatewayFactory.AdminKey).GetAsync("/api/setup");
        Assert.Equal(HttpStatusCode.OK, res.StatusCode);
        var body = await res.Content.ReadFromJsonAsync<JsonElement>();
        Assert.True(body.GetProperty("ready").GetBoolean());
        var ids = body.GetProperty("checks").EnumerateArray().Select(c => c.GetProperty("id").GetString()).ToList();
        Assert.Contains("database", ids);
        Assert.Contains("engine", ids);
        Assert.Contains("index", ids);
    }

    [Fact]
    public async Task A_client_with_a_table_list_cannot_use_setup_at_all()
    {
        var analyst = factory.ClientFor(GatewayFactory.AnalystKey);
        Assert.Equal(HttpStatusCode.Forbidden, (await analyst.GetAsync("/api/setup")).StatusCode);
        var post = await analyst.PostAsJsonAsync("/api/setup/test-connection", new { connection = "Host=a;Database=b;Username=u" });
        Assert.Equal(HttpStatusCode.Forbidden, post.StatusCode);
        Assert.Equal(HttpStatusCode.Unauthorized, (await factory.CreateClient().GetAsync("/api/setup")).StatusCode);
    }

    [Fact]
    public async Task The_session_tells_the_page_whether_to_offer_setup()
    {
        var admin = await factory.ClientFor(GatewayFactory.AdminKey).GetFromJsonAsync<JsonElement>("/api/session");
        var analyst = await factory.ClientFor(GatewayFactory.AnalystKey).GetFromJsonAsync<JsonElement>("/api/session");
        Assert.True(admin.GetProperty("isOperator").GetBoolean());
        Assert.False(analyst.GetProperty("isOperator").GetBoolean());
    }

    [Fact]
    public async Task A_tested_connection_returns_facts_and_the_env_lines_but_never_the_password()
    {
        var res = await factory.ClientFor(GatewayFactory.AdminKey).PostAsJsonAsync("/api/setup/test-connection",
            new { connection = "postgresql://postgres:TopSecret99@localhost:5432/hotel", schema = "public" });
        Assert.Equal(HttpStatusCode.OK, res.StatusCode);
        var text = await res.Content.ReadAsStringAsync();
        Assert.DoesNotContain("TopSecret99", text);
        var body = JsonDocument.Parse(text).RootElement;
        Assert.True(body.GetProperty("reachable").GetBoolean());
        Assert.Equal(12, body.GetProperty("tables").GetInt32());
        Assert.Contains("CREATE ROLE opspilot_reader", body.GetProperty("roleSql").GetString());     // a superuser: needs the reader
        Assert.Contains("TARGET_DB_USER=opspilot_reader", body.GetProperty("envBlock").GetString());
        Assert.Contains("host.docker.internal", string.Join(' ', body.GetProperty("notes").EnumerateArray().Select(n => n.GetString())));
        Assert.Equal("TopSecret99", factory.Inspector.Tested!.Password);                              // it reached the inspector, only to be tested
    }

    [Fact]
    public async Task Nonsense_is_a_400_with_a_reason()
    {
        var res = await factory.ClientFor(GatewayFactory.AdminKey).PostAsJsonAsync("/api/setup/test-connection", new { connection = "hello" });
        Assert.Equal(HttpStatusCode.BadRequest, res.StatusCode);
        Assert.Contains("error", await res.Content.ReadAsStringAsync());
    }
}

public class SetupServiceTests
{
    private static readonly EngineSetupStatus Good = new(true, null, "public", 13, 13, "gemini", null, "embed", 3072, 2, 1);

    private static async Task<SetupReport> Run(DatabaseInspection db, EngineSetupStatus? engine) =>
        await new SetupService(new FakeInspector { Configured = db }, new PostgresSetupGuide(), new FakeEngine { Status = engine }).StatusAsync(default);

    private static string State(SetupReport r, string id) => r.Checks.Single(c => c.Id == id).State;

    [Fact]
    public async Task Everything_working_is_ready_with_no_warning()
    {
        var report = await Run(new(true, null, "hotel", "reader", []), Good);
        Assert.True(report.Ready);
        Assert.All(report.Checks, c => Assert.Equal("ok", c.State));
    }

    [Fact]
    public async Task A_superuser_is_a_warning_with_the_exact_sql_for_this_database_and_does_not_block()
    {
        var report = await Run(new(true, null, "hotel", "postgres", ["is a SUPERUSER (can read and write everything, including server files)"]), Good);
        Assert.True(report.Ready);
        var check = report.Checks.Single(c => c.Id == "privileges");
        Assert.Equal("warn", check.State);
        Assert.Contains("GRANT CONNECT ON DATABASE \"hotel\"", check.Sql);
        Assert.Contains("QUERY_DB_USER", check.Fix);
    }

    [Fact]
    public async Task An_unreachable_database_blocks_and_explains()
    {
        var report = await Run(new(false, "Nothing is listening on db:5432.", "hotel", "u", []), Good with { DatabaseOk = false, DatabaseError = "The host name could not be found." });
        Assert.False(report.Ready);
        Assert.Equal("fail", State(report, "database"));
        Assert.Contains("host.docker.internal", report.Checks.Single(c => c.Id == "database").Fix);
        Assert.DoesNotContain(report.Checks, c => c.Id == "privileges");
    }

    [Fact]
    public async Task A_dead_engine_blocks_and_never_leaks_its_error_text()
    {
        var report = await Run(new(true, null, "hotel", "reader", []), null);
        Assert.False(report.Ready);
        Assert.Equal("fail", State(report, "engine"));
        Assert.DoesNotContain("10.0.0.7", System.Text.Json.JsonSerializer.Serialize(report));
    }

    [Fact]
    public async Task No_visible_tables_blocks_and_a_missing_index_only_warns()
    {
        var none = await Run(new(true, null, "hotel", "reader", []), Good with { TablesVisible = 0, TablesIndexed = 0 });
        Assert.Equal("fail", State(none, "tables"));
        var fresh = await Run(new(true, null, "hotel", "reader", []), Good with { TablesIndexed = 0 });
        Assert.True(fresh.Ready);
        Assert.Equal("warn", State(fresh, "index"));
    }
}
