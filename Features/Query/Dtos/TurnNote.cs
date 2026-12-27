using OpsPilotAI.Features.Query.Models;

namespace OpsPilotAI.Features.Query.Dtos;

/// <summary>
/// What the conversation remembers of one answered request. It goes back to the model with later questions, so it
/// records what happened and never what was found: no row values, row counts, summary line or analysis figures.
/// The browser keeps it as it is and sends it in <see cref="QueryRequest.History"/>.
/// </summary>
public static class TurnNote
{
    // The limits of ConversationTurn (and of the engine): a note must never make the next request invalid.
    private const int MaxSql = 4000, MaxAsked = 2000, MaxNote = 1000, MaxAssumption = 300, MaxAssumptions = 4;

    public static ConversationTurn From(string question, TextToSqlResult result)
    {
        if (result.ClarificationNeeded)
            return new() { Question = question, Outcome = "asked", Asked = Clip(result.ClarificationQuestion ?? "Could you add more detail?", MaxAsked) };
        if (!string.IsNullOrWhiteSpace(result.Refusal))
            return new() { Question = question, Outcome = "refused", Note = Clip(result.Refusal, MaxNote) };
        if (!result.Success)
            return new() { Question = question, Outcome = "failed" };

        // SQL too long to send is left out whole: half a query would mislead.
        var sql = result.ValidatedSql is { Length: > 0 and <= MaxSql } s ? s : null;
        if (result.Analysis is { } analysis)
            return new() { Question = question, Outcome = "analysis", Sql = sql, Note = Clip(Advice(analysis, result.Findings), MaxNote) };
        return new()
        {
            Question    = question,
            Outcome     = "answered",
            Sql         = sql,
            Assumptions = result.Assumptions.Count > 0
                ? result.Assumptions.Take(MaxAssumptions).Select(a => Clip(a, MaxAssumption)).ToList()
                : null
        };
    }

    // Table names and suggested changes only. A finding's title and detail carry sizes and filter values.
    private static string Advice(string analysis, IReadOnlyList<HealthFinding> findings)
    {
        var advised = findings
            .Where(f => !string.IsNullOrWhiteSpace(f.Suggestion))
            .Take(3)
            .Select(f => f.Table is null ? f.Suggestion! : $"for \"{f.Table}\": {f.Suggestion}")
            .ToList();
        return advised.Count == 0
            ? $"Ran a {analysis} check; it suggested no change."
            : $"Ran a {analysis} check and advised {string.Join(" ; ", advised)}";
    }

    private static string Clip(string text, int length) => text.Length <= length ? text : text[..length];
}
