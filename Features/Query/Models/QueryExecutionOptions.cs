using System.ComponentModel.DataAnnotations;

namespace OpsPilotAI.Features.Query.Models;

/// <summary>Guard rails for executing generated SQL. Bound from "QueryExecution".</summary>
public sealed class QueryExecutionOptions
{
    public const string SectionName = "QueryExecution";

    /// <summary>PostgreSQL statement_timeout applied inside the read-only transaction.</summary>
    [Range(1, 600)]
    public int StatementTimeoutSeconds { get; init; } = 30;

    /// <summary>Hard cap on rows returned, regardless of the query's own LIMIT.</summary>
    [Range(1, 10_000)]
    public int MaxRows { get; init; } = 100;
}
