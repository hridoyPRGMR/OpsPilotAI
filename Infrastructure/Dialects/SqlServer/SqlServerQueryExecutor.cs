using System.Data;
using System.Diagnostics;
using Microsoft.Data.SqlClient;
using OpsPilotAI.Common.Exceptions;
using OpsPilotAI.Features.Query.Models;
using OpsPilotAI.Features.Query.Services;

namespace OpsPilotAI.Infrastructure.Dialects.SqlServer;

/// <summary>
/// Executes validated SQL against SQL Server.
///
/// SQL Server has no READ ONLY transaction (PostgreSQL and MySQL do), so the defence in depth is different, and weaker
/// in one respect that is better said plainly:
///   - the query always runs inside a transaction that is ROLLED BACK, never committed, so even a write that slipped
///     past both validators is undone (a few things, such as a sequence draw, cannot be undone: the validators refuse them)
///   - the login is meant to be a plain <c>db_datareader</c>: it cannot write at all (checked at startup, see
///     <see cref="SqlServerPrivilegeProbe"/>); this, not the transaction, is the real barrier
///   - the session options are pinned, so the server reads names and dates the way the validator did
///   - the command timeout cancels a runaway SELECT, and the lock timeout stops it waiting for another session's locks
///   - at most MaxRows rows are read; when there are more, the command is cancelled instead of reading on
/// SQL Server logins have no <c>SET ROLE</c>, so a client's <c>DbRole</c> is refused rather than silently ignored: limit
/// a client with its table list instead.
/// </summary>
public sealed class SqlServerQueryExecutor(
    SqlServerConnections connections,
    IOptions<QueryExecutionOptions> options,
    ILogger<SqlServerQueryExecutor> logger) : IQueryExecutionService
{
    /// <summary>The same options as SESSION_SETUP in the AI engine's SQL Server dialect.</summary>
    public const string SessionSetup =
        "SET NOCOUNT ON; SET QUOTED_IDENTIFIER ON; SET ANSI_NULLS ON; SET ARITHABORT ON; SET LANGUAGE us_english; " +
        "SET DATEFIRST 7; SET LOCK_TIMEOUT 5000;";

    private readonly QueryExecutionOptions _options = options.Value;

    // The model can write these again: a syntax error, an unknown column or table, a type or grouping mistake, a bad value.
    private static readonly HashSet<int> Correctable =
    [
        102, 105, 156, 174, 195, 207, 208, 209, 245, 241, 242, 4104, 8114, 8115, 8120, 8121, 8134, 1033,
    ];

    // -2: the command timeout; 1222: waited too long for a lock.
    private static readonly HashSet<int> Timeouts = [-2, 1222];

    // The login may not read or run what the query asked for (a write by a reader lands here too: 229).
    private static readonly HashSet<int> Refused = [229, 230, 262, 297, 300];

    public async Task<ExecutionResult> ExecuteAsync(
        string sql, string? dbRole = null, CancellationToken cancellationToken = default)
    {
        if (!string.IsNullOrEmpty(dbRole))
            throw new PipelineException(PipelineStage.SqlExecution,
                "SQL Server does not use database roles here; limit this client with its table list instead.");

        try
        {
            return await ExecuteRolledBackAsync(sql, cancellationToken);
        }
        catch (SqlException ex) when (Classify(ex.Number, ex.Message, _options.StatementTimeoutSeconds) is not null)
        {
            var kind = Classify(ex.Number, ex.Message, _options.StatementTimeoutSeconds)!;
            // The query itself is at fault (bad column, type error, denied, timeout): a semantic failure for the
            // caller, not a server error. The message is SQL Server's own and never contains result rows.
            logger.LogWarning("Query rejected by SQL Server — error {Number}: {Message}", ex.Number, ex.Message);
            throw new PipelineException(PipelineStage.SqlExecution, kind.Message, ex)
            {
                DatabaseMessage = kind.Correctable ? ex.Message : null,
                CorrectableByModel = kind.Correctable,
            };
        }
    }

    /// <summary>How a SQL Server error number is treated, or null when it is not about the query (the server is down, a
    /// network fault, a deadlock ...) and must surface as a real failure.</summary>
    public static SqlServerErrorKind? Classify(int number, string databaseMessage, int timeoutSeconds)
    {
        if (Correctable.Contains(number))
            return new SqlServerErrorKind(true, $"The query could not be executed: {databaseMessage}");
        if (Timeouts.Contains(number))
            return new SqlServerErrorKind(false, "The query ran longer than the time limit.");
        if (Refused.Contains(number))
            return new SqlServerErrorKind(false, "The database user is not allowed to run this query.");
        return null;
    }

    private async Task<ExecutionResult> ExecuteRolledBackAsync(string sql, CancellationToken cancellationToken)
    {
        var start = Stopwatch.GetTimestamp();

        await using var connection = connections.Create();
        await connection.OpenAsync(cancellationToken);
        await RunAsync(connection, null, SessionSetup, cancellationToken);

        await using var transaction = (SqlTransaction)await connection.BeginTransactionAsync(IsolationLevel.ReadCommitted, cancellationToken);

        var rows = new List<object>();
        var truncated = false;
        try
        {
            await using var command = connection.CreateCommand();
            command.Transaction = transaction;
            command.CommandText = sql;
            command.CommandTimeout = _options.StatementTimeoutSeconds;

            await using var reader = await command.ExecuteReaderAsync(cancellationToken);
            while (await reader.ReadAsync(cancellationToken))
            {
                if (rows.Count == _options.MaxRows)
                {
                    truncated = true;
                    // Disposing a reader reads the rest of the result; cancelling first stops the server instead.
                    command.Cancel();
                    break;
                }
                rows.Add(ReadRow(reader));
            }
        }
        finally
        {
            await RollBackAsync(transaction);
        }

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

    /// <summary>Always rolls back. If the connection is already broken there is nothing left to undo.</summary>
    private static async Task RollBackAsync(SqlTransaction transaction)
    {
        try { await transaction.RollbackAsync(CancellationToken.None); }
        catch (Exception ex) when (ex is InvalidOperationException or SqlException) { }
    }

    private static async Task RunAsync(SqlConnection connection, SqlTransaction? transaction, string text, CancellationToken cancellationToken)
    {
        await using var command = connection.CreateCommand();
        command.Transaction = transaction;
        command.CommandText = text;
        await command.ExecuteNonQueryAsync(cancellationToken);
    }

    /// <summary>One row as a name → value map, the shape every other dialect hands to the masker and summariser.</summary>
    private static Dictionary<string, object?> ReadRow(SqlDataReader reader)
    {
        var row = new Dictionary<string, object?>(reader.FieldCount);
        for (var i = 0; i < reader.FieldCount; i++)
        {
            var name = reader.GetName(i);
            if (name.Length == 0) name = $"Column{i + 1}";
            var unique = name;
            for (var n = 2; row.ContainsKey(unique); n++) unique = $"{name}_{n}";
            row[unique] = ReadValue(reader, i);
        }
        return row;
    }

    private static object? ReadValue(SqlDataReader reader, int index)
    {
        if (reader.IsDBNull(index)) return null;
        try
        {
            return reader.GetValue(index);
        }
        catch (Exception ex) when (ex is InvalidCastException or FileNotFoundException or FileLoadException or NotSupportedException)
        {
            // A spatial or CLR type the driver cannot hand over without an extra package.
            return $"[a value of type {reader.GetDataTypeName(index)}]";
        }
    }
}

/// <summary>What the model should be told about a query SQL Server refused.</summary>
public sealed record SqlServerErrorKind(bool Correctable, string Message);
