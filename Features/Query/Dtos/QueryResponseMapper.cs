using OpsPilotAI.Features.Query.Models;

namespace OpsPilotAI.Features.Query.Dtos;

public static class QueryResponseMapper
{
    public static QueryResponse From(string question, TextToSqlResult result) => new(
        Success:               result.Success,
        Question:              question,
        Sql:                   result.ValidatedSql,
        Results:               result.Rows,
        RowCount:              result.RowCount,
        ExecutionTimeMs:       result.ExecutionTimeMs,
        ClarificationNeeded:   result.ClarificationNeeded,
        ClarificationQuestion: result.ClarificationQuestion,
        MaskedColumns:         result.MaskedColumns,
        Summary:               result.Summary,
        ContextQuestion:       result.ContextQuestion,
        SchemaVersion:         result.SchemaVersion,
        Model:                 result.Model,
        Presentation:          result.Presentation,
        Findings:              result.Findings.Count > 0 ? result.Findings : null,
        Truncated:             result.Truncated,
        TotalRows:             result.TotalRows,
        Assumptions:           result.Assumptions.Count > 0 ? result.Assumptions : null,
        Refusal:               result.Refusal,
        Ordered:               result.Ordered,
        Columns:               result.Columns.Count > 0 ? result.Columns : null,
        Turn:                  TurnNote.From(question, result));
}
