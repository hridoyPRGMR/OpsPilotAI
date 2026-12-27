using System.Text.Json;
using Xunit;
using OpsPilotAI.Features.Query.Dtos;
using OpsPilotAI.Features.Query.Models;

namespace OpsPilotAI.Tests;

public sealed class TurnNoteTests
{
    private static TextToSqlResult Result(bool success = true) => new() { Success = success, Message = "m" };

    [Fact]
    public void An_answer_keeps_the_query_and_assumptions_but_nothing_that_was_found()
    {
        var turn = TurnNote.From("who booked?", Result() with
        {
            ValidatedSql = "SELECT 1;",
            Rows = [new Dictionary<string, object?> { ["Email"] = "ana@example.com" }],
            RowCount = 4321,
            Summary = "4321 rows. Total: 98765.",
            Assumptions = ["booked means any status"]
        });

        Assert.Equal(("answered", "SELECT 1;"), (turn.Outcome, turn.Sql));
        Assert.Equal(["booked means any status"], turn.Assumptions);
        var sent = JsonSerializer.Serialize(turn);
        Assert.DoesNotContain("ana@example.com", sent);
        Assert.DoesNotContain("4321", sent);
        Assert.DoesNotContain("98765", sent);
    }

    [Fact]
    public void A_question_back_a_refusal_and_a_failure_are_each_remembered()
    {
        var asked = TurnNote.From("q one", Result(false) with { ClarificationNeeded = true, ClarificationQuestion = "Which status?" });
        Assert.Equal(("asked", "Which status?", null), (asked.Outcome, asked.Asked, asked.Sql));
        var refused = TurnNote.From("q two", Result(false) with { Refusal = "Passwords are never shown." });
        Assert.Equal(("refused", "Passwords are never shown."), (refused.Outcome, refused.Note));
        Assert.Equal("failed", TurnNote.From("q three", Result(false)).Outcome);
    }

    [Fact]
    public void An_analysis_keeps_the_advice_without_its_figures()
    {
        var turn = TurnNote.From("is it fast?", Result() with
        {
            Analysis = "query plan",
            ValidatedSql = "SELECT 1",
            Findings = [new HealthFinding("high", "Bookings", "read in full to find about 833 rows", "The filter (x = '2025') reads 400,000 rows", "CREATE INDEX ON \"Bookings\" (\"CheckIn\");")]
        });

        Assert.Equal(("analysis", "SELECT 1"), (turn.Outcome, turn.Sql));
        Assert.Contains("CREATE INDEX ON", turn.Note);
        Assert.DoesNotContain("833", turn.Note);
        Assert.DoesNotContain("2025", turn.Note);
    }

    [Fact]
    public void A_note_always_fits_the_limits_of_the_next_request()
    {
        var turn = TurnNote.From("long one", Result() with
        {
            ValidatedSql = new string('x', 4001),
            Assumptions = Enumerable.Repeat(new string('a', 400), 9).ToList()
        });

        Assert.Null(turn.Sql);
        Assert.Equal(4, turn.Assumptions!.Count);
        Assert.All(turn.Assumptions, a => Assert.Equal(300, a.Length));
    }
}
