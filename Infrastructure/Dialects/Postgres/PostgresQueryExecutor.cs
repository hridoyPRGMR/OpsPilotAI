using System.Diagnostics;
using System.Globalization;
using Dapper;
using Npgsql;
using OpsPilotAI.Common.Exceptions;
using OpsPilotAI.Features.Query.Models;
using OpsPilotAI.Features.Query.Services;
using OpsPilotAI.Infrastructure.Security;

namespace OpsPilotAI.Infrastructure.Dialects.Postgres;

/// <summary>
/// Executes validated SQL against PostgreSQL via Dapper.
///
/// Defence in depth for LLM-generated SQL — even if a query slipped past validation:
///   - runs inside a READ ONLY transaction (PostgreSQL rejects any write)
///   - a per-statement timeout bounds runaway queries
///   - the transaction is always rolled back
///   - at most MaxRows rows are materialised, whatever the query's LIMIT says
/// For full isolation, connect as a role that only has SELECT grants (checked at startup, see
/// DbPrivilegeCheck) and/or give each client a DbRole whose grants match what it may see.
/// </summary>
public sealed class PostgresQueryExecutor(
    NpgsqlDataSource dataSource,
    IOptions<QueryExecutionOptions> options,
    ILogger<PostgresQueryExecutor> logger) : IQueryExecutionService
{
    private readonly QueryExecutionOptions _options = options.Value;

    public async Task<ExecutionResult> ExecuteAsync(
        string sql, string? dbRole = null, CancellationToken cancellationToken = default)
    {
        try
        {
            return await ExecuteReadOnlyAsync(sql, dbRole, cancellationToken);
        }
        catch (PostgresException ex) when (IsQueryError(ex))
        {
            // The query itself is at fault (bad column, type error, write attempt, timeout):
            // a semantic failure for the caller, not a server error.
            logger.LogWarning("Query rejected by PostgreSQL — {SqlState}: {Message}", ex.SqlState, ex.MessageText);
            throw new PipelineException(PipelineStage.SqlExecution,
                $"The query could not be executed: {ex.MessageText}", ex)
            {
                DatabaseMessage = ex.MessageText,
                // 42xxx: a misspelt column, a wrong type, an unknown table. The model can write it again; a timeout or a
                // write attempt it cannot.
                CorrectableByModel = ex.SqlState.StartsWith("42", StringComparison.Ordinal),
            };
        }
    }

    // 42 = syntax error / undefined object, 22 = data exception,
    // 25006 = write attempted in read-only transaction, 57014 = statement_timeout hit.
    private static bool IsQueryError(PostgresException ex) =>
        ex.SqlState.StartsWith("42", StringComparison.Ordinal) ||
        ex.SqlState.StartsWith("22", StringComparison.Ordinal) ||
        ex.SqlState is PostgresErrorCodes.ReadOnlySqlTransaction or PostgresErrorCodes.QueryCanceled;

    /// <summary>
    /// A PostgreSQL interval arrives as a TimeSpan and would be shown as "550726.00:00:00". It is turned into a number of
    /// days, which is also what a price multiplied by a stay (interval) means, so it can be charted and summed.
    /// </summary>
    private static object NormalizeValues(object row)
    {
        if (row is not IDictionary<string, object?> values) return row;
        foreach (var key in values.Keys.ToList())
            if (values[key] is TimeSpan span)
                values[key] = Math.Round((decimal)span.TotalDays, 2);
        return row;
    }

    private async Task<ExecutionResult> ExecuteReadOnlyAsync(string sql, string? dbRole, CancellationToken cancellationToken)
    {
        var start = Stopwatch.GetTimestamp();

        await using var connection = await dataSource.OpenConnectionAsync(cancellationToken);
        await using var transaction = await connection.BeginTransactionAsync(cancellationToken);

        var timeoutMs = (_options.StatementTimeoutSeconds * 1000).ToString(CultureInfo.InvariantCulture);
        await connection.ExecuteAsync(new CommandDefinition(
            $"SET TRANSACTION READ ONLY; SET LOCAL statement_timeout = {timeoutMs};",
            transaction: transaction,
            cancellationToken: cancellationToken));

        if (!string.IsNullOrEmpty(dbRole))
        {
            // The role name was validated when the configuration was read; quote it regardless.
            // SET LOCAL ROLE lasts for this transaction only; the validators forbid SET/RESET/set_config,
            // so the query cannot switch back.
            if (!ApiClientKey.IsRoleName(dbRole))
                throw new InvalidOperationException($"'{dbRole}' is not a valid PostgreSQL role name.");
            await connection.ExecuteAsync(new CommandDefinition(
                $"SET LOCAL ROLE \"{dbRole}\";",
                transaction: transaction,
                cancellationToken: cancellationToken));
        }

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
            rows.Add(NormalizeValues(row));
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
            Truncated       = truncated,
            ExecutionTimeMs = elapsedMs,
            Message         = truncated
                ? $"Query executed successfully; results truncated to {_options.MaxRows} rows."
                : "Query executed successfully."
        };
    }
}
