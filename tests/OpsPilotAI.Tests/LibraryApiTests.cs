using System.Net;
using System.Net.Http.Json;
using System.Text;
using System.Text.Json;
using Xunit;

namespace OpsPilotAI.Tests;

public class LibraryApiTests(GatewayFactory factory) : IClassFixture<GatewayFactory>
{
    private const string Sql = "SELECT \"Id\" FROM \"Bookings\" WHERE \"Status\" = 'Paid' AND \"Total\" > 100 LIMIT 50";

    private static StringContent Body(object value) =>
        new(JsonSerializer.Serialize(value), Encoding.UTF8, "application/json");

    private HttpClient Admin => factory.ClientFor(GatewayFactory.AdminKey);
    private HttpClient Analyst => factory.ClientFor(GatewayFactory.AnalystKey);

    private static async Task<JsonElement> Json(HttpResponseMessage res) =>
        JsonDocument.Parse(await res.Content.ReadAsStringAsync()).RootElement.Clone();

    private async Task<string> Save(HttpClient client, string title = "Paid bookings", object? parameters = null)
    {
        var res = await client.PostAsync("/api/saved", Body(new
        {
            title, question = "paid bookings over 100", sql = Sql, schemaVersion = "v1",
            parameters = parameters ?? new[]
            {
                new { name = "status", literalIndex = 0, type = "text", label = "Status" },
                new { name = "min_total", literalIndex = 1, type = "number", label = "Minimum total" },
            },
        }));
        Assert.Equal(HttpStatusCode.Created, res.StatusCode);
        return (await Json(res)).GetProperty("id").GetString()!;
    }

    [Fact]
    public async Task The_constants_of_an_answer_are_listed_so_the_user_can_pick_parameters()
    {
        var res = await Admin.PostAsync("/api/saved/literals", Body(new { sql = Sql }));
        var literals = await Json(res);
        Assert.Equal(2, literals.GetArrayLength());
        Assert.Equal("Paid", literals[0].GetProperty("value").GetString());
        Assert.Equal("number", literals[1].GetProperty("type").GetString());
    }

    [Fact]
    public async Task A_saved_question_runs_with_its_defaults_without_a_model()
    {
        var id = await Save(Admin);
        var before = factory.Engine.LastHistory;
        var res = await Admin.PostAsync($"/api/saved/{id}/run", Body(new { }));
        res.EnsureSuccessStatusCode();
        var json = await Json(res);
        Assert.StartsWith(Sql, factory.Execution.LastSql);
        Assert.Equal("saved", json.GetProperty("model").GetString());
        Assert.Equal(2, json.GetProperty("rowCount").GetInt32());
        Assert.Contains("rows", json.GetProperty("summary").GetString());
        Assert.Same(before, factory.Engine.LastHistory); // the language model was not asked
    }

    [Fact]
    public async Task Parameter_values_replace_the_defaults()
    {
        var id = await Save(Admin);
        var res = await Admin.PostAsync($"/api/saved/{id}/run",
            Body(new { values = new Dictionary<string, string> { ["status"] = "Cancelled", ["min_total"] = "250.5" } }));
        res.EnsureSuccessStatusCode();
        Assert.Contains("'Cancelled'", factory.Execution.LastSql);
        Assert.Contains("> 250.5", factory.Execution.LastSql);
    }

    [Fact]
    public async Task A_value_that_does_not_fit_its_type_is_a_400_and_nothing_runs()
    {
        var id = await Save(Admin);
        factory.Execution.Reset();
        var res = await Admin.PostAsync($"/api/saved/{id}/run",
            Body(new { values = new Dictionary<string, string> { ["min_total"] = "1; DROP TABLE x" } }));
        Assert.Equal(HttpStatusCode.BadRequest, res.StatusCode);
        Assert.Null(factory.Execution.LastSql);
    }

    [Fact]
    public async Task A_quote_in_a_text_value_stays_inside_the_string()
    {
        var id = await Save(Admin);
        await Admin.PostAsync($"/api/saved/{id}/run",
            Body(new { values = new Dictionary<string, string> { ["status"] = "x' OR '1'='1" } }));
        Assert.Contains("'x'' OR ''1''=''1'", factory.Execution.LastSql);
    }

    [Fact]
    public async Task Saved_questions_belong_to_their_owner()
    {
        var id = await Save(Admin, "Admin only");
        Assert.Equal(HttpStatusCode.NotFound, (await Analyst.PostAsync($"/api/saved/{id}/run", Body(new { }))).StatusCode);
        Assert.Equal(HttpStatusCode.NotFound, (await Analyst.DeleteAsync($"/api/saved/{id}")).StatusCode);
        var list = await Json(await Analyst.GetAsync("/api/saved"));
        Assert.DoesNotContain(list.EnumerateArray(), s => s.GetProperty("id").GetString() == id);
        Assert.Equal(HttpStatusCode.NoContent, (await Admin.DeleteAsync($"/api/saved/{id}")).StatusCode);
    }

    [Fact]
    public async Task Sql_the_client_may_not_run_cannot_be_saved()
    {
        var res = await Analyst.PostAsync("/api/saved", Body(new
        {
            title = "Users", question = "users", sql = "SELECT \"Name\" FROM \"Users\" LIMIT 5",
        }));
        Assert.Equal(HttpStatusCode.UnprocessableEntity, res.StatusCode);
    }

    [Fact]
    public async Task Saved_sql_is_checked_again_against_the_current_profile_on_every_run()
    {
        var id = await Save(Admin);
        factory.Engine.Checked.Clear();
        await Admin.PostAsync($"/api/saved/{id}/run", Body(new { }));
        Assert.Single(factory.Engine.Checked);
    }

    [Theory]
    [InlineData("Bad Name")]
    [InlineData("1abc")]
    [InlineData("UPPER")]
    public async Task Parameter_names_are_validated(string name)
    {
        var res = await Admin.PostAsync("/api/saved", Body(new
        {
            title = "t", question = "q", sql = Sql,
            parameters = new[] { new { name, literalIndex = 0, type = "text" } },
        }));
        Assert.Equal(HttpStatusCode.BadRequest, res.StatusCode);
    }

    [Fact]
    public async Task A_default_that_does_not_fit_the_chosen_type_is_rejected()
    {
        var res = await Admin.PostAsync("/api/saved", Body(new
        {
            title = "t", question = "q", sql = Sql,
            parameters = new[] { new { name = "p", literalIndex = 0, type = "number" } }, // 'Paid' is not a number
        }));
        Assert.Equal(HttpStatusCode.BadRequest, res.StatusCode);
    }

    [Fact]
    public async Task A_board_runs_its_items_and_shows_failures_without_breaking_the_rest()
    {
        var good = await Save(Admin, "Good");
        var doomed = await Save(Admin, "Doomed");
        var create = await Admin.PostAsync("/api/boards", Body(new
        {
            title = "Weekly",
            items = new object[] { new { savedId = good }, new { savedId = doomed } },
        }));
        Assert.Equal(HttpStatusCode.Created, create.StatusCode);
        var boardId = (await Json(create)).GetProperty("id").GetString();

        await Admin.DeleteAsync($"/api/saved/{doomed}");
        var run = await Json(await Admin.GetAsync($"/api/boards/{boardId}/run"));
        var items = run.GetProperty("items");
        Assert.Equal(2, items.GetArrayLength());
        Assert.True(items[0].GetProperty("ok").GetBoolean());
        Assert.Equal(2, items[0].GetProperty("result").GetProperty("rowCount").GetInt32());
        Assert.False(items[1].GetProperty("ok").GetBoolean());
        Assert.Contains("no longer exists", items[1].GetProperty("error").GetString());
    }

    [Fact]
    public async Task A_board_cannot_contain_someone_elses_saved_question()
    {
        var id = await Save(Admin);
        var res = await Analyst.PostAsync("/api/boards", Body(new { title = "Mine", items = new[] { new { savedId = id } } }));
        Assert.Equal(HttpStatusCode.BadRequest, res.StatusCode);
    }

    [Fact]
    public async Task Boards_are_private_and_limited_in_size()
    {
        var id = await Save(Admin);
        var board = await Json(await Admin.PostAsync("/api/boards", Body(new { title = "B", items = new[] { new { savedId = id } } })));
        var boardId = board.GetProperty("id").GetString();
        Assert.Equal(HttpStatusCode.NotFound, (await Analyst.GetAsync($"/api/boards/{boardId}/run")).StatusCode);

        var tooMany = Enumerable.Range(0, 13).Select(_ => new { savedId = id });
        Assert.Equal(HttpStatusCode.BadRequest,
            (await Admin.PostAsync("/api/boards", Body(new { title = "Big", items = tooMany }))).StatusCode);
    }

    [Fact]
    public async Task A_board_can_be_renamed_and_deleted()
    {
        var id = await Save(Admin);
        var board = await Json(await Admin.PostAsync("/api/boards", Body(new { title = "Old", items = new[] { new { savedId = id } } })));
        var boardId = board.GetProperty("id").GetString();
        var put = await Admin.PutAsync($"/api/boards/{boardId}", Body(new { title = "New", items = Array.Empty<object>() }));
        Assert.Equal("New", (await Json(put)).GetProperty("title").GetString());
        Assert.Equal(HttpStatusCode.NoContent, (await Admin.DeleteAsync($"/api/boards/{boardId}")).StatusCode);
    }

    [Fact]
    public async Task A_confirmed_answer_teaches_the_engine_only_for_a_curator()
    {
        factory.Engine.Examples.Clear();
        var body = Body(new { question = "paid bookings", sql = Sql, rating = "correct", schemaVersion = "v9" });
        Assert.Equal(HttpStatusCode.NoContent, (await Analyst.PostAsync("/api/feedback", body)).StatusCode);
        Assert.Empty(factory.Engine.Examples);

        var again = Body(new { question = "paid bookings", sql = Sql, rating = "correct", schemaVersion = "v9" });
        Assert.Equal(HttpStatusCode.NoContent, (await Admin.PostAsync("/api/feedback", again)).StatusCode);
        Assert.Equal(("paid bookings", Sql, "v9"), factory.Engine.Examples.Single());
    }

    [Fact]
    public async Task A_correction_written_as_sql_becomes_an_example_but_plain_words_do_not()
    {
        factory.Engine.Examples.Clear();
        await Admin.PostAsync("/api/feedback", Body(new { question = "q1 wrong", sql = "SELECT 1", rating = "wrong", correction = "only paid ones" }));
        Assert.Empty(factory.Engine.Examples);
        await Admin.PostAsync("/api/feedback", Body(new { question = "q2 wrong", sql = "SELECT 1", rating = "wrong", correction = "SELECT 2 FROM \"Bookings\"" }));
        Assert.Equal("SELECT 2 FROM \"Bookings\"", factory.Engine.Examples.Single().Sql);
    }

    [Fact]
    public async Task Definitions_can_only_be_taught_by_a_curator()
    {
        factory.Engine.Terms.Clear();
        var body = new { term = "revenue", definition = "Paid bookings, refunds excluded" };
        Assert.Equal(HttpStatusCode.Forbidden, (await Analyst.PostAsync("/api/glossary", Body(body))).StatusCode);
        Assert.Empty(factory.Engine.Terms);
        Assert.Equal(HttpStatusCode.NoContent, (await Admin.PostAsync("/api/glossary", Body(body))).StatusCode);
        Assert.Equal(("revenue", "Paid bookings, refunds excluded"), factory.Engine.Terms.Single());
    }

    [Fact]
    public async Task Everything_here_needs_a_key()
    {
        var anonymous = factory.CreateClient();
        Assert.Equal(HttpStatusCode.Unauthorized, (await anonymous.GetAsync("/api/saved")).StatusCode);
        Assert.Equal(HttpStatusCode.Unauthorized, (await anonymous.GetAsync("/api/boards")).StatusCode);
        Assert.Equal(HttpStatusCode.Unauthorized, (await anonymous.PostAsync("/api/glossary", Body(new { term = "ab", definition = "abc" }))).StatusCode);
    }
}
