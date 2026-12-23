using System.Diagnostics;
using Dapper;
using Microsoft.Data.Sqlite;
using OpsPilotAI.Common.Exceptions;
using OpsPilotAI.Features.Query.Models;
using OpsPilotAI.Features.Query.Services;
using SQLitePCL;

namespace OpsPilotAI.Infrastructure.Dialects.Sqlite;

/// <summary>
/// Executes validated SQL against a SQLite file.
///
/// Defence in depth for LLM-generated SQL, even if a query slipped past validation:
///   - the file is opened read-only (<c>Mode=ReadOnly</c>) and <c>PRAGMA query_only</c> is on: SQLite refuses any write
///   - an authorizer lets SQLite compile only SELECT, and refuses the dangerous functions, PRAGMA and ATTACH
///   - a progress handler stops a runaway query at the statement timeout
///   - at most MaxRows rows are materialised, whatever the query's LIMIT says
/// A SQLite file has no logins or roles, so there is nothing to scope: a client with a <c>DbRole</c> is refused rather
/// than silently given more than it was configured for.
/// </summary>
public sealed class SqliteQueryExecutor(
    SqliteConnectionFactory connections,
    IOptions<QueryExecutionOptions> options,
    ILogger<SqliteQueryExecutor> logger) : IQueryExecutionService
{
    private readonly QueryExecutionOptions _options = options.Value;

    // SQLite action codes the authorizer lets through; every other action (write, DDL, PRAGMA, ATTACH, ...) is refused.
    private const int ActionRead = 20, ActionSelect = 21, ActionFunction = 31, ActionRecursive = 33;
    private const int Ok = 0, Deny = 1;

    // Held in static fields: SQLite keeps only a pointer to a callback, so it must not be collected.
    private static readonly strdelegate_authorizer Authorizer = Authorize;

    public async Task<ExecutionResult> ExecuteAsync(
        string sql, string? dbRole = null, CancellationToken cancellationToken = default)
    {
        if (!string.IsNullOrEmpty(dbRole))
            throw new PipelineException(PipelineStage.SqlExecution,
                "A data file has no database roles. Remove DbRole from this API client.");

        try
        {
            return await Task.Run(() => ExecuteReadOnly(sql, cancellationToken), cancellationToken);
        }
        catch (SqliteException ex)
        {
            throw Translate(ex);
        }
    }

    private PipelineException Translate(SqliteException ex)
    {
        logger.LogWarning("Query rejected by SQLite — code {Code}: {Message}", ex.SqliteErrorCode, ex.Message);
        // The authorizer's refusal of a function or a table comes back as a plain error code 1 with this wording, not as
        // code 23, so it is recognised by its text: a refusal is final, whereas a misspelt name is worth a retry.
        var refused = ex.SqliteErrorCode == 23 ||
            ex.Message.Contains("not authorized", StringComparison.OrdinalIgnoreCase) ||
            ex.Message.Contains("prohibited", StringComparison.OrdinalIgnoreCase);
        return refused ? new PipelineException(PipelineStage.SqlExecution,
                "The query uses something that is not allowed on this data.", ex)
            : ex.SqliteErrorCode switch
        {
            // 1 = a misspelt column, an unknown table, a syntax or type error: the model can write it again.
            1 => new PipelineException(PipelineStage.SqlExecution, $"The query could not be executed: {ex.Message}", ex)
            {
                DatabaseMessage = ex.Message,
                CorrectableByModel = true,
            },
            9 => new PipelineException(PipelineStage.SqlExecution,
                $"The query took longer than {_options.StatementTimeoutSeconds} seconds and was stopped.", ex),
            8 => new PipelineException(PipelineStage.SqlExecution, "The data is read-only: the query tried to change it.", ex),
            14 => new PipelineException(PipelineStage.SqlExecution,
                "There is no data yet. Add a CSV or Excel file on the Setup page.", ex),
            _ => new PipelineException(PipelineStage.SqlExecution, "The data file could not be read.", ex),
        };
    }

    private ExecutionResult ExecuteReadOnly(string sql, CancellationToken cancellationToken)
    {
        var start = Stopwatch.GetTimestamp();
        var deadline = start + (long)(_options.StatementTimeoutSeconds * (double)Stopwatch.Frequency);

        using var connection = connections.Open();
        Lock(connection);
        var timedOut = false;
        var progress = new delegate_progress(_ =>
        {
            if (cancellationToken.IsCancellationRequested) return 1;
            if (Stopwatch.GetTimestamp() < deadline) return 0;
            timedOut = true;
            return 1;
        });
        raw.sqlite3_progress_handler(connection.Handle, 1000, progress, null);

        var rows = new List<object>();
        var truncated = false;
        try
        {
            foreach (var row in connection.Query<dynamic>(sql, buffered: false))
            {
                if (rows.Count == _options.MaxRows)
                {
                    truncated = true;
                    break;
                }
                rows.Add(row);
            }
        }
        catch (SqliteException) when (timedOut)
        {
            throw new PipelineException(PipelineStage.SqlExecution,
                $"The query took longer than {_options.StatementTimeoutSeconds} seconds and was stopped.");
        }
        finally
        {
            GC.KeepAlive(progress);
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

    /// <summary>Read-only twice over, then the authorizer, then double-quoted unknown names are errors, not strings.</summary>
    private static void Lock(SqliteConnection connection)
    {
        using (var pragma = connection.CreateCommand())
        {
            pragma.CommandText = "PRAGMA query_only = ON";
            pragma.ExecuteNonQuery();
        }
        // Set after the PRAGMA above, which the authorizer would refuse.
        raw.sqlite3_set_authorizer(connection.Handle, Authorizer, null);
        // SQLITE_DBCONFIG_DQS_DML / _DDL: "no such column" must reach the model as feedback, not become a text literal.
        raw.sqlite3_db_config(connection.Handle, 1013, 0, out _);
        raw.sqlite3_db_config(connection.Handle, 1014, 0, out _);
    }

    private static int Authorize(object? state, int action, string? p0, string? p1, string? db, string? source) =>
        action switch
        {
            ActionSelect or ActionRecursive => Ok,
            ActionRead => IsHiddenTable(p0) ? Deny : Ok,
            ActionFunction => p1 is not null && SqliteSqlValidator.IsDeniedFunction(p1) ? Deny : Ok,
            _ => Deny,
        };

    // The catalog and OpsPilot's own bookkeeping are not data; the engine's guard hides them from the model as well.
    private static bool IsHiddenTable(string? table) =>
        table is not null &&
        (table.StartsWith("sqlite_", StringComparison.OrdinalIgnoreCase) ||
         table.StartsWith("_opspilot", StringComparison.OrdinalIgnoreCase) ||
         table.StartsWith("pragma_", StringComparison.OrdinalIgnoreCase));
}

/// <summary>Opens the configured data file read-only. The path comes from configuration only, never from a request.</summary>
public sealed class SqliteConnectionFactory
{
    private readonly string _connectionString;

    public SqliteConnectionFactory(string connectionString)
    {
        // Whatever the configuration says, the gateway never opens the file for writing.
        var builder = new SqliteConnectionStringBuilder(connectionString)
        {
            Mode = SqliteOpenMode.ReadOnly,
            Cache = SqliteCacheMode.Private,
            Pooling = false,
        };
        _connectionString = builder.ConnectionString;
        DataSource = builder.DataSource;
    }

    public string DataSource { get; }

    public SqliteConnection Open()
    {
        var connection = new SqliteConnection(_connectionString);
        connection.Open();
        return connection;
    }
}
