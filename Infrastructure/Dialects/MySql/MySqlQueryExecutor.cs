using System.Data;
using System.Diagnostics;
using Dapper;
using MySqlConnector;
using OpsPilotAI.Common.Exceptions;
using OpsPilotAI.Features.Query.Models;
using OpsPilotAI.Features.Query.Services;

namespace OpsPilotAI.Infrastructure.Dialects.MySql;

/// <summary>
/// Executes validated SQL against MySQL via Dapper.
///
/// Defence in depth for LLM-generated SQL, even if a query slipped past validation:
///   - the session is READ ONLY and the transaction is started READ ONLY: MySQL refuses any write (error 1792)
///   - sql_mode is pinned, so the server reads quotes and comments the way the validator did
///   - max_execution_time bounds a runaway SELECT
///   - the transaction is always rolled back, and the session state is reset when the connection returns to the pool
///   - at most MaxRows rows are materialised, whatever the query's LIMIT says
/// For full isolation, connect as a user that only has SELECT (checked at startup, see <see cref="MySqlPrivilegeProbe"/>).
/// MySQL roles do not narrow a login's own rights, so a client's <c>DbRole</c> is refused rather than silently ignored:
/// limit a client with its table list instead.
/// </summary>
public sealed class MySqlQueryExecutor(
    MySqlDataSource dataSource,
    IOptions<QueryExecutionOptions> options,
    ILogger<MySqlQueryExecutor> logger) : IQueryExecutionService
{
    /// <summary>The same value as SQL_MODE in the AI engine's MySQL dialect (the server's own default for MySQL 8).</summary>
    public const string SqlMode =
        "ONLY_FULL_GROUP_BY,STRICT_TRANS_TABLES,NO_ZERO_IN_DATE,NO_ZERO_DATE,ERROR_FOR_DIVISION_BY_ZERO,NO_ENGINE_SUBSTITUTION";

    private readonly QueryExecutionOptions _options = options.Value;

    // The model can write these again: a misspelt column, an unknown table, a type or grouping mistake, a bad value.
    private static readonly HashSet<int> Correctable =
    [
        1064, 1054, 1146, 1052, 1055, 1066, 1111, 1140, 1241, 1242, 1248, 1305, 1582, 1584, 1267, 1270, 1271, 1366, 1292,
        1525, 1690, 3105,
    ];

    // 3024: max_execution_time exceeded (MySQL); 1969: max_statement_time exceeded (MariaDB).
    private static readonly HashSet<int> Timeouts = [3024, 1969];

    // 1792: a write inside a READ ONLY transaction; the rest: the login may not read or run what the query asked for.
    private static readonly HashSet<int> Refused = [1792, 1142, 1143, 1044, 1370];

    public async Task<ExecutionResult> ExecuteAsync(
        string sql, string? dbRole = null, CancellationToken cancellationToken = default)
    {
        if (!string.IsNullOrEmpty(dbRole))
            throw new PipelineException(PipelineStage.SqlExecution,
                "MySQL does not use database roles here; limit this client with its table list instead.");

        try
        {
            return await ExecuteReadOnlyAsync(sql, cancellationToken);
        }
        catch (MySqlException ex) when (Classify(ex.Number, ex.Message, _options.StatementTimeoutSeconds) is not null)
        {
            var kind = Classify(ex.Number, ex.Message, _options.StatementTimeoutSeconds)!;
            // The query itself is at fault (bad column, type error, write attempt, timeout): a semantic failure for the
            // caller, not a server error. The message is MySQL's own and never contains result rows.
            logger.LogWarning("Query rejected by MySQL — error {Number}: {Message}", ex.Number, ex.Message);
            throw new PipelineException(PipelineStage.SqlExecution, kind.Message, ex)
            {
                DatabaseMessage = kind.Correctable ? ex.Message : null,
                CorrectableByModel = kind.Correctable,
            };
        }
    }

    /// <summary>How a MySQL error number is treated, or null when it is not about the query (the server is down, a
    /// network fault ...) and must surface as a real failure.</summary>
    public static QueryErrorKind? Classify(int number, string databaseMessage, int timeoutSeconds)
    {
        if (Correctable.Contains(number))
            return new QueryErrorKind(true, $"The query could not be executed: {databaseMessage}");
        if (Timeouts.Contains(number))
            return new QueryErrorKind(false, "The query ran longer than the time limit.");
        if (number == 1792)
            return new QueryErrorKind(false, "The database is read-only for this app: the query tried to change data.");
        if (Refused.Contains(number))
            return new QueryErrorKind(false, "The database user is not allowed to run this query.");
        return null;
    }

    private async Task<ExecutionResult> ExecuteReadOnlyAsync(string sql, CancellationToken cancellationToken)
    {
        var start = Stopwatch.GetTimestamp();

        await using var connection = await dataSource.OpenConnectionAsync(cancellationToken);
        await connection.ExecuteAsync(new CommandDefinition($"SET SESSION sql_mode = '{SqlMode}'", cancellationToken: cancellationToken));
        await connection.ExecuteAsync(new CommandDefinition("SET SESSION TRANSACTION READ ONLY", cancellationToken: cancellationToken));
        await SetTimeLimitAsync(connection, cancellationToken);

        await using var transaction = await connection.BeginTransactionAsync(IsolationLevel.RepeatableRead, isReadOnly: true, cancellationToken);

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
            Truncated       = truncated,
            ExecutionTimeMs = elapsedMs,
            Message         = truncated
                ? $"Query executed successfully; results truncated to {_options.MaxRows} rows."
                : "Query executed successfully."
        };
    }

    private async Task SetTimeLimitAsync(MySqlConnection connection, CancellationToken cancellationToken)
    {
        try
        {
            await connection.ExecuteAsync(new CommandDefinition(
                $"SET SESSION max_execution_time = {_options.StatementTimeoutSeconds * 1000}", cancellationToken: cancellationToken));
        }
        catch (MySqlException ex) when (ex.Number == 1193)
        {
            // MariaDB has no max_execution_time; its variable is in seconds.
            await connection.ExecuteAsync(new CommandDefinition(
                $"SET SESSION max_statement_time = {_options.StatementTimeoutSeconds}", cancellationToken: cancellationToken));
        }
    }
}

/// <summary>What the model should be told about a query MySQL refused.</summary>
public sealed record QueryErrorKind(bool Correctable, string Message);
