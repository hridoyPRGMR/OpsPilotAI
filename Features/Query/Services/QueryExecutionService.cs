using System.Diagnostics;
using System.Globalization;
using Dapper;
using Npgsql;
using OpsPilotAI.Common.Exceptions;
using OpsPilotAI.Features.Query.Models;

namespace OpsPilotAI.Features.Query.Services;

/// <summary>
/// Executes validated SQL against PostgreSQL via Dapper.
///
/// Defence in depth for LLM-generated SQL — even if a query slipped past validation:
///   - runs inside a READ ONLY transaction (PostgreSQL rejects any write)
///   - a per-statement timeout bounds runaway queries
///   - the transaction is always rolled back
///   - at most MaxRows rows are materialised, whatever the query's LIMIT says
/// For full isolation, also point DefaultConnection at a role that only has SELECT grants.
/// </summary>
public sealed class QueryExecutionService(
    NpgsqlDataSource dataSource,
    IOptions<QueryExecutionOptions> options,
    ILogger<QueryExecutionService> logger) : IQueryExecutionService
{
    private readonly QueryExecutionOptions _options = options.Value;

    public async Task<ExecutionResult> ExecuteAsync(string sql, CancellationToken cancellationToken = default)
    {
        try
        {
            return await ExecuteReadOnlyAsync(sql, cancellationToken);
        }
        catch (PostgresException ex) when (IsQueryError(ex))
        {
            // The query itself is at fault (bad column, type error, write attempt, timeout):
            // a semantic failure for the caller, not a server error.
            logger.LogWarning("Query rejected by PostgreSQL — {SqlState}: {Message}", ex.SqlState, ex.MessageText);
            throw new PipelineException(PipelineStage.SqlExecution,
                $"The query could not be executed: {ex.MessageText}", ex);
        }
    }

    // 42 = syntax error / undefined object, 22 = data exception,
    // 25006 = write attempted in read-only transaction, 57014 = statement_timeout hit.
    private static bool IsQueryError(PostgresException ex) =>
        ex.SqlState.StartsWith("42", StringComparison.Ordinal) ||
        ex.SqlState.StartsWith("22", StringComparison.Ordinal) ||
        ex.SqlState is PostgresErrorCodes.ReadOnlySqlTransaction or PostgresErrorCodes.QueryCanceled;

    private async Task<ExecutionResult> ExecuteReadOnlyAsync(string sql, CancellationToken cancellationToken)
    {
        var start = Stopwatch.GetTimestamp();

        await using var connection = await dataSource.OpenConnectionAsync(cancellationToken);
        await using var transaction = await connection.BeginTransactionAsync(cancellationToken);

        var timeoutMs = (_options.StatementTimeoutSeconds * 1000).ToString(CultureInfo.InvariantCulture);
        await connection.ExecuteAsync(new CommandDefinition(
            $"SET TRANSACTION READ ONLY; SET LOCAL statement_timeout = {timeoutMs};",
            transaction: transaction,
            cancellationToken: cancellationToken));

        var rows = new List<object>();
        var truncated = false;

        await foreach (var row in connection.QueryUnbufferedAsync<dynamic>(
                               sql,
                               transaction: transaction,
                               commandTimeout: _options.StatementTimeoutSeconds + 5)
                           .WithCancellation(cancellationToken))
        {
            if (rows.Count == _options.MaxRows)
            {
                truncated = true;
                break;
            }
            rows.Add(row);
        }

        await transaction.RollbackAsync(cancellationToken);

        var elapsedMs = (long)Stopwatch.GetElapsedTime(start).TotalMilliseconds;

        logger.LogInformation("Query executed in {ElapsedMs}ms — {RowCount} rows returned{Truncated}",
            elapsedMs, rows.Count, truncated ? $" (truncated at {_options.MaxRows})" : string.Empty);

        return new ExecutionResult
        {
            Success         = true,
            Rows            = rows,
            RowCount        = rows.Count,
            ExecutionTimeMs = elapsedMs,
            Message         = truncated
                ? $"Query executed successfully; results truncated to {_options.MaxRows} rows."
                : "Query executed successfully."
        };
    }
}
