using OpsPilotAI.Features.Query.Models;
using OpsPilotAI.Features.Query.Services;
using Xunit;

namespace OpsPilotAI.Tests;

public class ResultSummarizerTests
{
    private static IReadOnlyList<object> Rows(params Dictionary<string, object?>[] rows) => rows;

    private static Dictionary<string, object?> Row(params (string Key, object? Value)[] cells) =>
        cells.ToDictionary(c => c.Key, c => c.Value);

    [Fact]
    public void Ratings_are_averaged_not_summed_and_big_numbers_get_separators()
    {
        var text = ResultSummarizer.Summarize(Rows(
            Row(("Name", "A"), ("StarRating", 5), ("Bookings", 400000)),
            Row(("Name", "B"), ("StarRating", 3), ("Bookings", 250000))));
        Assert.Contains("Bookings: sum 650,000", text);       // the real measure, not the rating
        Assert.DoesNotContain("StarRating: sum", text);

        var onlyRating = ResultSummarizer.Summarize(Rows(
            Row(("Name", "A"), ("StarRating", 5)), Row(("Name", "B"), ("StarRating", 3))));
        Assert.Contains("StarRating: average 4", onlyRating);
        Assert.DoesNotContain("sum", onlyRating);
    }

    [Fact]
    public void An_empty_result_says_so_and_what_to_check()
    {
        Assert.StartsWith("No rows matched.", ResultSummarizer.Summarize([]));
        Assert.Contains("Check the filters", ResultSummarizer.Summarize([]));
    }

    [Fact]
    public void A_single_value_is_stated_with_its_column()
    {
        var rows = Rows(Row(("total_revenue", 1234.50m)));
        Assert.Equal("Total revenue: 1,234.50", ResultSummarizer.Summarize(rows));
    }

    [Fact]
    public void Totals_average_and_the_highest_label_come_from_the_rows()
    {
        var rows = Rows(
            Row(("city", "Dhaka"), ("revenue", 100.00m)),
            Row(("city", "Rajshahi"), ("revenue", 300.00m)),
            Row(("city", "Khulna"), ("revenue", 200.00m)));
        var text = ResultSummarizer.Summarize(rows);
        Assert.Contains("3 rows.", text);
        Assert.Contains("sum 600.00", text);
        Assert.Contains("average 200.00", text);
        Assert.Contains("(across these 3 rows)", text);   // never read as a figure about all the data
        Assert.Contains("Highest: Rajshahi (300.00)", text);
    }

    [Fact]
    public void Long_database_decimals_are_rounded_for_display()
    {
        var rows = Rows(Row(("k", "a"), ("v", 375.0000000000000000m)), Row(("k", "b"), ("v", 225.5000000000000000m)));
        var text = ResultSummarizer.Summarize(rows);
        Assert.Contains("sum 600.50", text);
        Assert.Contains("Highest: a (375.00)", text);
    }

    [Fact]
    public void A_tie_for_the_highest_value_is_not_presented_as_a_winner()
    {
        var rows = Rows(Row(("city", "A"), ("hotels", 50)), Row(("city", "B"), ("hotels", 50)), Row(("city", "C"), ("hotels", 40)));
        var text = ResultSummarizer.Summarize(rows);
        Assert.Contains("2 tied at 50", text);
        Assert.DoesNotContain("Highest: A", text);
    }

    [Fact]
    public void A_capped_result_is_flagged()
    {
        var rows = Rows(Row(("name", "a")), Row(("name", "b")));
        Assert.Equal("Showing the first 2 rows; more exist.", ResultSummarizer.Summarize(rows, truncated: true));
    }

    [Fact]
    public void A_capped_result_never_states_a_sum_or_average_of_the_part()
    {
        var rows = Rows(Row(("name", "a"), ("revenue", 100m)), Row(("name", "b"), ("revenue", 50m)));
        var text = ResultSummarizer.Summarize(rows, truncated: true, totalRows: 1500);
        Assert.Equal("Showing the first 2 of 1,500 rows.", text);
        Assert.DoesNotContain("sum", text);
        Assert.DoesNotContain("Highest", text);
    }

    [Fact]
    public void Masked_values_are_never_treated_as_numbers()
    {
        var rows = Rows(Row(("email", "***"), ("n", 1)), Row(("email", "***"), ("n", 2)));
        var text = ResultSummarizer.Summarize(rows);
        Assert.DoesNotContain("***", text);
        Assert.Contains("sum 3", text);
    }

    [Fact]
    public void A_long_label_is_clipped()
    {
        var rows = Rows(Row(("name", new string('x', 90)), ("n", 5)), Row(("name", "y"), ("n", 1)));
        Assert.True(ResultSummarizer.Summarize(rows).Length < 200);
    }

    [Fact]
    public void Text_only_results_just_count_rows()
    {
        var rows = Rows(Row(("name", "a")), Row(("name", "b")));
        Assert.Equal("2 rows.", ResultSummarizer.Summarize(rows));
    }
    [Fact]
    public void A_column_the_model_calls_a_total_is_summed_even_if_its_name_sounds_like_a_rating()
    {
        var rows = new List<object>
        {
            new Dictionary<string, object?> { ["Tier"] = "gold", ["Score"] = 30 },
            new Dictionary<string, object?> { ["Tier"] = "silver", ["Score"] = 10 },
        };
        Assert.DoesNotContain("sum", ResultSummarizer.Summarize(rows));  // without a declaration the name says "score": average only
        var spec = new[] { new ColumnSpec("Tier", "label"), new ColumnSpec("Score", "total", "count") };
        Assert.Contains("sum 40", ResultSummarizer.Summarize(rows, spec: spec));
    }

    [Fact]
    public void A_column_the_model_calls_a_rate_is_never_summed()
    {
        var rows = new List<object>
        {
            new Dictionary<string, object?> { ["Tier"] = "gold", ["Points"] = 30 },
            new Dictionary<string, object?> { ["Tier"] = "silver", ["Points"] = 10 },
        };
        var summary = ResultSummarizer.Summarize(rows, spec: [new ColumnSpec("points", "rate")]);
        Assert.Contains("average 20", summary);
        Assert.DoesNotContain("sum", summary);
    }

    [Fact]
    public void Column_descriptions_are_matched_to_real_columns_and_invented_ones_dropped()
    {
        var rows = new List<object> { new Dictionary<string, object?> { ["Tier"] = "gold", ["Points"] = 30 } };
        var aligned = ColumnSpecs.Align(rows, [new ColumnSpec("points", "rate"), new ColumnSpec("ghost", "total")]);
        Assert.Equal([new ColumnSpec("Points", "rate")], aligned);
        Assert.Empty(ColumnSpecs.Align(rows, null));
    }
}
