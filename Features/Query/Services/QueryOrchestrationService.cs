using System.Diagnostics;
using OpsPilotAI.Common.Exceptions;
using OpsPilotAI.Features.Query.Dtos;
using OpsPilotAI.Features.Query.Models;
using OpsPilotAI.Infrastructure.AiEngine;
using OpsPilotAI.Infrastructure.Security;

namespace OpsPilotAI.Features.Query.Services;

/// <summary>
/// Orchestrates the text-to-SQL request across the two services:
///   1. AI engine (Python): schema retrieval + prompt + LLM generation → SQL or a clarification
///   2. Gateway (.NET):     independent SQL validation + LIMIT enforcement
///   3. Gateway (.NET):     read-only execution against your database (through its dialect)
///
/// The intelligence layer never touches user data; the gateway never talks to an LLM.
/// </summary>
public sealed class QueryOrchestrationService(
    IAiEngineClient aiEngine,
    ISqlValidatorService sqlValidator,
    IQueryExecutionService execution,
    IResultMasker masker,
    IQueryAudit audit,
    IOptions<QueryExecutionOptions> executionOptions,
    ILogger<QueryOrchestrationService> logger) : IQueryOrchestrationService
{
    public Task<TextToSqlResult> ExecuteAsync(
        string question,
        ClientProfile client,
        IProgress<QueryProgress>? progress = null,
        IReadOnlyList<ConversationTurn>? history = null,
        CancellationToken cancellationToken = default) =>
        AuditedAsync(question, client, (sqlSeen, modelSeen) =>
            RunAsync(question, client, history, progress, sqlSeen, modelSeen, cancellationToken));

    public Task<TextToSqlResult> ExecuteSqlAsync(
        string title, string sql, ClientProfile client, CancellationToken cancellationToken = default) =>
        AuditedAsync(title, client, async (sqlSeen, modelSeen) =>
        {
            modelSeen("saved");
            sqlSeen(sql);
            // Saved SQL gets the same guard as anything the model writes, under the caller's *current* profile.
            var check = await aiEngine.CheckSqlAsync(sql, client, cancellationToken);
            return await ValidateAndRunAsync(
                check.Sql, client, relevant: check.TablesUsed, tablesUsed: check.TablesUsed, confidence: 1.0,
                engineMasked: check.MaskedColumns, schemaVersion: null, model: "saved", contextQuestion: null,
                presentation: null, columns: null, progress: null, cancellationToken);
        });

    private async Task<TextToSqlResult> AuditedAsync(
        string question,
        ClientProfile client,
        Func<Action<string>, Action<string>, Task<TextToSqlResult>> run)
    {
        var started = Stopwatch.GetTimestamp();
        long Elapsed() => (long)Stopwatch.GetElapsedTime(started).TotalMilliseconds;
        string? sql = null;
        string? model = null;

        try
        {
            var result = await run(s => sql = s, m => model = m);
            audit.Record(new AuditEntry(
                client.ClientId, question,
                Outcome: result.ClarificationNeeded ? "clarification" : "ok",
                Sql: result.ValidatedSql is { Length: > 0 } validated ? validated : null,
                RowCount: result.RowCount, MaskedColumns: result.MaskedColumns,
                Tables: result.TablesUsed, Model: model, ElapsedMs: Elapsed()));
            return result;
        }
        catch (OperationCanceledException)
        {
            audit.Record(new AuditEntry(client.ClientId, question, "cancelled", Sql: sql, Model: model, ElapsedMs: Elapsed()));
            throw;
        }
        catch (PipelineException ex)
        {
            audit.Record(new AuditEntry(
                client.ClientId, question,
                Outcome: ex.Stage == PipelineStage.SqlValidation ? "blocked" : "failed",
                Stage: ex.Stage.ToString(), Sql: sql, Model: model, Error: ex.Message, ElapsedMs: Elapsed()));
            throw;
        }
        catch (Exception ex)
        {
            audit.Record(new AuditEntry(
                client.ClientId, question, "error", Sql: sql, Model: model, Error: ex.GetType().Name, ElapsedMs: Elapsed()));
            throw;
        }
    }

    private async Task<TextToSqlResult> RunAsync(
        string question,
        ClientProfile client,
        IReadOnlyList<ConversationTurn>? history,
        IProgress<QueryProgress>? progress,
        Action<string> sqlSeen,
        Action<string> modelSeen,
        CancellationToken cancellationToken)
    {
        logger.LogInformation("Pipeline start for {Client} — question: {Question}", client.ClientId, question);

        // Stage 1: SQL generation (AI engine)
        progress?.Report(new QueryProgress(nameof(PipelineStage.SqlGeneration),
            "Finding the relevant tables and writing the SQL…"));
        var generation = await aiEngine.GenerateSqlAsync(question, client, history, cancellationToken);
        modelSeen(generation.Model);

        logger.LogInformation(
            "AI engine responded — model {Model}, attempts {Attempts}, confidence {Confidence:F2}, tables [{Tables}]",
            generation.Model, generation.Attempts, generation.ConfidenceScore,
            string.Join(", ", generation.RelevantTables));

        if (!string.IsNullOrWhiteSpace(generation.RefusalReason))
        {
            logger.LogInformation("Request refused by the model: {Reason}", generation.RefusalReason);
            return new TextToSqlResult
            {
                Success    = false,
                Message    = "The request was refused.",
                Refusal    = generation.RefusalReason,
                Model      = generation.Model
            };
        }

        if (generation.ClarificationNeeded)
        {
            logger.LogInformation("Clarification requested: {Clarification}", generation.ClarificationQuestion);
            return new TextToSqlResult
            {
                Success               = false,
                Message               = "The question needs clarification before SQL can be generated.",
                RelevantTables        = generation.RelevantTables,
                ConfidenceScore       = generation.ConfidenceScore,
                ClarificationNeeded   = true,
                ClarificationQuestion = generation.ClarificationQuestion,
                ContextQuestion       = ContextOf(generation, history)
            };
        }

        // "Is this search optimized?": read the plan of the latest query in the conversation (planned, never executed).
        if (string.Equals(generation.Intent, "performance", StringComparison.OrdinalIgnoreCase))
        {
            // A search the user described is checked as described; only a bare reference ("is this fast?") uses the latest query.
            var last = string.IsNullOrWhiteSpace(generation.Sql)
                ? history?.LastOrDefault(t => !string.IsNullOrWhiteSpace(t.Sql))
                : null;
            var fromHistory = last is not null;
            if (last is null)
            {
                // No earlier query: the user describes a search they have in mind ("if I search users by room, is it
                // optimized?"). Draft that search as a normal data question; only its plan is read, it is never run.
                var drafted = generation;
                if (string.IsNullOrWhiteSpace(drafted.Sql))
                    return new TextToSqlResult
                    {
                        Success = false,
                        Message = "Nothing to analyse yet.",
                        ClarificationNeeded = true,
                        ClarificationQuestion = drafted.ClarificationNeeded && !string.IsNullOrWhiteSpace(drafted.ClarificationQuestion)
                            ? drafted.ClarificationQuestion
                            : "Describe the search (for example: users who booked a given room), or run it first, then ask me whether it is optimized."
                    };
                last = new ConversationTurn { Question = question, Sql = drafted.Sql };
                fromHistory = false;
            }
            progress?.Report(new QueryProgress(nameof(PipelineStage.SqlExecution), "Reading the query plan…"));
            var started = Stopwatch.GetTimestamp();
            var plan = await aiEngine.QueryPlanAsync(last.Sql!, client, cancellationToken);
            return new TextToSqlResult
            {
                Success         = true,
                Message         = "Query plan analysis.",
                Analysis        = "query plan",
                ConfidenceScore = generation.ConfidenceScore,
                Rows            = plan.Tables.Cast<object>().ToList(),
                RowCount        = plan.Tables.Count,
                ExecutionTimeMs = (long)Stopwatch.GetElapsedTime(started).TotalMilliseconds,
                Summary         = plan.Summary,
                Findings        = plan.Findings.Select(f => new HealthFinding(f.Severity, f.Table, f.Title, f.Detail, f.Suggestion)).ToList(),
                ValidatedSql    = last.Sql!,
                ContextQuestion = fromHistory ? last.Question : null,
                Model           = generation.Model,
                Presentation    = "ranking"
            };
        }

        // A question about the database itself: a fixed analysis of its own statistics, no SQL and no model.
        if (string.Equals(generation.Intent, "database", StringComparison.OrdinalIgnoreCase))
        {
            progress?.Report(new QueryProgress(nameof(PipelineStage.SqlExecution), "Reading the database's own statistics…"));
            var started = Stopwatch.GetTimestamp();
            var report = await aiEngine.DatabaseHealthAsync(client, cancellationToken, generation.GrowthFactor);
            return new TextToSqlResult
            {
                Success         = true,
                Message         = "Database health analysis.",
                Analysis        = "database health",
                RelevantTables  = report.Tables.Select(t => t.GetValueOrDefault("table")?.ToString() ?? "").Where(n => n.Length > 0).ToList(),
                ConfidenceScore = generation.ConfidenceScore,
                Rows            = report.Tables.Cast<object>().ToList(),
                RowCount        = report.Tables.Count,
                ExecutionTimeMs = (long)Stopwatch.GetElapsedTime(started).TotalMilliseconds,
                Summary         = report.Summary,
                Findings        = report.Findings.Select(f => new HealthFinding(f.Severity, f.Table, f.Title, f.Detail, f.Suggestion)).ToList(),
                Model           = generation.Model,
                Presentation    = "ranking"
            };
        }

        var generatedSql = generation.Sql;
        if (string.IsNullOrWhiteSpace(generatedSql))
            throw new PipelineException(PipelineStage.SqlGeneration, "The AI engine returned no SQL.");

        sqlSeen(generatedSql);
        logger.LogInformation("SQL generated: {Sql}", generatedSql);

        var context = ContextOf(generation, history);
        Task<TextToSqlResult> Run(string sql, EngineGenerateSqlResponse g) => ValidateAndRunAsync(
            sql, client, g.RelevantTables, g.TablesUsed, g.ConfidenceScore,
            g.MaskedColumns, g.SchemaVersion, g.Model, context, g.Presentation, g.Columns, progress, cancellationToken);

        TextToSqlResult result;
        try
        {
            result = await Run(generatedSql, generation);
        }
        catch (PipelineException ex) when (ex.Stage == PipelineStage.SqlExecution
                                           && ex is { CorrectableByModel: true, DatabaseMessage: { } databaseMessage })
        {
            // The database rejected the query itself (a misspelt column, a wrong type): show the model its own SQL and
            // the database's message once. Schema-level errors only; no row data is involved.
            logger.LogInformation("Query rejected ({Message}); asking the model to correct it once", databaseMessage);
            progress?.Report(new QueryProgress(nameof(PipelineStage.SqlGeneration), "The database rejected the first attempt; correcting it…"));
            var retry = await aiEngine.GenerateSqlAsync(question, client, history, cancellationToken, generatedSql, databaseMessage);
            if (string.IsNullOrWhiteSpace(retry.Sql) || retry.ClarificationNeeded)
                throw;
            sqlSeen(retry.Sql);
            generation = retry;
            result = await Run(retry.Sql, retry);
        }
        return result with { Assumptions = generation.Assumptions ?? [], Ordered = generation.Ordered };
    }

    /// <summary>Stage 2 and 3 for any SQL: validate again, cap the rows, run it read-only, mask, summarise.</summary>
    private async Task<TextToSqlResult> ValidateAndRunAsync(
        string generatedSql,
        ClientProfile client,
        IReadOnlyList<string> relevant,
        IReadOnlyList<string> tablesUsed,
        double confidence,
        IReadOnlyList<string>? engineMasked,
        string? schemaVersion,
        string? model,
        string? contextQuestion,
        string? presentation,
        IReadOnlyList<ColumnSpec>? columns,
        IProgress<QueryProgress>? progress,
        CancellationToken cancellationToken)
    {
        // Stage 2: Validation (never trust the upstream service blindly)
        progress?.Report(new QueryProgress(nameof(PipelineStage.SqlValidation),
            relevant.Count > 0
                ? $"Checking the query is safe (tables: {string.Join(", ", relevant)})…"
                : "Checking the query is safe…"));
        var (isValid, validationMessage) = sqlValidator.Validate(generatedSql);

        if (!isValid)
        {
            logger.LogWarning("SQL validation failed: {Message} — SQL: {Sql}", validationMessage, generatedSql);
            throw new PipelineException(PipelineStage.SqlValidation,
                $"Generated SQL failed safety validation: {validationMessage}");
        }

        // One row more than the cap is fetched, so the executor can tell "exactly the cap" from "more exist".
        var safeSql = sqlValidator.EnsureLimit(generatedSql, executionOptions.Value.MaxRows + 1);

        // Stage 3: Read-only execution
        progress?.Report(new QueryProgress(nameof(PipelineStage.SqlExecution),
            "Running it read-only against your database…"));
        var executionResult = await execution.ExecuteAsync(safeSql, client.DbRole, cancellationToken);

        // When the cap cut the result, count what really exists so no figure is presented as a total of a part.
        long? totalRows = null;
        if (executionResult.Truncated)
        {
            try
            {
                var counted = await execution.ExecuteAsync(
                    $"SELECT count(*) AS n FROM ({generatedSql.Trim().TrimEnd(';').TrimEnd()}) AS q", client.DbRole, cancellationToken);
                if (counted.Rows.OfType<IDictionary<string, object?>>().FirstOrDefault()?.Values.FirstOrDefault() is { } n)
                    totalRows = Convert.ToInt64(n, System.Globalization.CultureInfo.InvariantCulture);
            }
            catch (Exception ex) when (ex is not OperationCanceledException)
            {
                logger.LogInformation(ex, "Counting the full result failed; the answer will say only that more rows exist");
            }
        }

        // Personal data is hidden by name here as well, whatever the SQL looked like.
        var masked = masker.Mask(executionResult.Rows, client.CanViewPii);
        var aligned = ColumnSpecs.Align(masked.Rows, columns);
        var maskedColumns = (engineMasked ?? [])
            .Concat(masked.MaskedColumns)
            .Distinct(StringComparer.OrdinalIgnoreCase)
            .ToList();

        logger.LogInformation(
            "Pipeline complete — {RowCount} rows in {Ms}ms",
            executionResult.RowCount,
            executionResult.ExecutionTimeMs);

        return new TextToSqlResult
        {
            Success         = true,
            Message         = executionResult.Message,
            RelevantTables  = relevant,
            TablesUsed      = tablesUsed,
            GeneratedSql    = generatedSql,
            ValidatedSql    = generatedSql.Trim().TrimEnd(';').TrimEnd() + ";",
            ConfidenceScore = confidence,
            Rows            = masked.Rows,
            RowCount        = executionResult.RowCount,
            ExecutionTimeMs = executionResult.ExecutionTimeMs,
            MaskedColumns   = maskedColumns,
            Truncated       = executionResult.Truncated,
            TotalRows       = totalRows,
            Summary         = ResultSummarizer.Summarize(masked.Rows, executionResult.Truncated, totalRows, aligned),
            Columns         = aligned,
            ContextQuestion = contextQuestion,
            SchemaVersion   = schemaVersion,
            Model           = model,
            Presentation    = presentation
        };
    }

    /// <summary>The earlier question the model says this answer builds on, if it names one that was sent.</summary>
    private static string? ContextOf(EngineGenerateSqlResponse generation, IReadOnlyList<ConversationTurn>? history) =>
        history is not null && generation.BasedOnTurn >= 1 && generation.BasedOnTurn <= history.Count
            ? history[generation.BasedOnTurn - 1].Question
            : null;
}
