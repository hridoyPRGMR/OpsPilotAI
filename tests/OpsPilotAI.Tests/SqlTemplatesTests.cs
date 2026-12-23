using OpsPilotAI.Features.Library;
using Xunit;

namespace OpsPilotAI.Tests;

public class SqlTemplatesTests
{
    private const string Sql = "SELECT \"Name\" FROM \"Users\" WHERE \"City\" = 'Dhaka' AND \"Age\" > 30 AND \"Joined\" >= '2026-01-01' LIMIT 100";

    [Fact]
    public void Finds_text_numbers_and_dates_but_not_the_limit()
    {
        var literals = SqlTemplates.FindLiterals(Sql);
        Assert.Equal(["Dhaka", "30", "2026-01-01"], literals.Select(l => l.Value));
        Assert.Equal([ParamType.Text, ParamType.Number, ParamType.Date], literals.Select(l => l.Suggested));
    }

    [Fact]
    public void Ignores_digits_inside_identifiers_comments_and_quoted_names()
    {
        var literals = SqlTemplates.FindLiterals("SELECT t1.col2, \"a 5\" FROM t1 -- 7\nWHERE x = 1 /* 8 */ LIMIT 5 OFFSET 10");
        Assert.Equal(["1"], literals.Select(l => l.Value));
    }

    [Fact]
    public void Column_positions_in_order_by_and_group_by_are_not_constants()
    {
        var literals = SqlTemplates.FindLiterals("SELECT a, sum(b) FROM t WHERE c > 5 GROUP BY 1 ORDER BY 1 LIMIT 10");
        Assert.Equal(["5"], literals.Select(l => l.Value));
    }

    [Fact]
    public void Handles_escaped_quotes_and_decimals()
    {
        var literals = SqlTemplates.FindLiterals("SELECT 1 WHERE n = 'O''Brien' AND p > 0.25");
        Assert.Equal(["1", "O'Brien", "0.25"], literals.Select(l => l.Value));
    }

    [Fact]
    public void Builds_a_template_and_renders_it_back()
    {
        var template = SqlTemplates.BuildTemplate(Sql, [(0, "city"), (2, "since")]);
        Assert.Contains("\"City\" = {{city}}", template);
        Assert.Contains(">= {{since}}", template);
        Assert.Contains("\"Age\" > 30", template);

        var parameters = new[] { ("city", ParamType.Text, "Dhaka"), ("since", ParamType.Date, "2026-01-01") };
        Assert.Equal(Sql, SqlTemplates.Render(template, parameters, null));
        var other = SqlTemplates.Render(template, parameters, new Dictionary<string, string> { ["city"] = "Rajshahi", ["since"] = "2026-03-15" });
        Assert.Contains("'Rajshahi'", other);
        Assert.Contains("'2026-03-15'", other);
    }

    [Fact]
    public void Text_values_cannot_break_out_of_their_quotes()
    {
        var parameters = new[] { ("city", ParamType.Text, "x") };
        var sql = SqlTemplates.Render("SELECT 1 WHERE c = {{city}}", parameters,
            new Dictionary<string, string> { ["city"] = "x'; DROP TABLE \"Users\"; --" });
        Assert.Equal("SELECT 1 WHERE c = 'x''; DROP TABLE \"Users\"; --'", sql);
    }

    [Fact]
    public void Backslashes_use_an_explicit_escape_string()
    {
        var sql = SqlTemplates.Render("SELECT {{v}}", [("v", ParamType.Text, "a")], new Dictionary<string, string> { ["v"] = @"a\'b" });
        Assert.Equal(@"SELECT E'a\\''b'", sql);
    }

    [Theory]
    [InlineData(ParamType.Number, "1; DROP TABLE x")]
    [InlineData(ParamType.Number, "abc")]
    [InlineData(ParamType.Date, "2026-13-40")]
    [InlineData(ParamType.Date, "2026-01-01' OR '1'='1")]
    [InlineData(ParamType.Text, "")]
    public void Values_that_do_not_fit_their_type_are_rejected(ParamType type, string value) =>
        Assert.Throws<TemplateException>(() => SqlTemplates.RenderValue("p", type, value));

    [Fact]
    public void Numbers_are_normalised()
    {
        Assert.Equal("1234.50", SqlTemplates.RenderValue("p", ParamType.Number, "1234.50"));
        Assert.Equal("-3", SqlTemplates.RenderValue("p", ParamType.Number, "-3"));
    }

    [Fact]
    public void Text_longer_than_the_limit_is_rejected() =>
        Assert.Throws<TemplateException>(() => SqlTemplates.RenderValue("p", ParamType.Text, new string('x', 201)));

    [Fact]
    public void A_template_cannot_be_built_from_sql_that_already_has_placeholders() =>
        Assert.Throws<TemplateException>(() => SqlTemplates.BuildTemplate("SELECT '{{a}}'", [(0, "a")]));

    [Fact]
    public void An_unknown_literal_index_is_rejected() =>
        Assert.Throws<TemplateException>(() => SqlTemplates.BuildTemplate("SELECT 1", [(5, "a")]));

    [Fact]
    public void An_unknown_placeholder_is_rejected_when_rendering() =>
        Assert.Throws<TemplateException>(() => SqlTemplates.Render("SELECT {{nope}}", [("a", ParamType.Text, "x")], null));
}
