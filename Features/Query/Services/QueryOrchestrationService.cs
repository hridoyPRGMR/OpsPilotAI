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
///   3. Gateway (.NET):     read-only execution against PostgreSQL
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
    public async Task<TextToSqlResult> ExecuteAsync(
        string question,
        ClientProfile client,
        IProgress<QueryProgress>? progress = null,
        IReadOnlyList<ConversationTurn>? history = null,
        CancellationToken cancellationToken = default)
    {
        var started = Stopwatch.GetTimestamp();
        long Elapsed() => (long)Stopwatch.GetElapsedTime(started).TotalMilliseconds;
        string? sql = null;
        string? model = null;

        try
        {
            var result = await RunAsync(question, client, history, progress, s => sql = s, m => model = m, cancellationToken);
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
                ContextQuestion       = history is { Count: > 0 } ? history[^1].Question : null
            };
        }

        var generatedSql = generation.Sql;
        if (string.IsNullOrWhiteSpace(generatedSql))
            throw new PipelineException(PipelineStage.SqlGeneration, "The AI engine returned no SQL.");

        sqlSeen(generatedSql);
        logger.LogInformation("SQL generated: {Sql}", generatedSql);

        // Stage 2: Validation (never trust the upstream service blindly)
        progress?.Report(new QueryProgress(nameof(PipelineStage.SqlValidation),
            generation.RelevantTables.Count > 0
                ? $"Checking the query is safe (tables: {string.Join(", ", generation.RelevantTables)})…"
                : "Checking the query is safe…"));
        var (isValid, validationMessage) = sqlValidator.Validate(generatedSql);

        if (!isValid)
        {
            logger.LogWarning("SQL validation failed: {Message} — SQL: {Sql}", validationMessage, generatedSql);
            throw new PipelineException(PipelineStage.SqlValidation,
                $"Generated SQL failed safety validation: {validationMessage}");
        }

        var safeSql = sqlValidator.EnsureLimit(generatedSql, executionOptions.Value.MaxRows);

        // Stage 3: Read-only execution
        progress?.Report(new QueryProgress(nameof(PipelineStage.SqlExecution),
            "Running it read-only against your database…"));
        var executionResult = await execution.ExecuteAsync(safeSql, client.DbRole, cancellationToken);

        // Personal data is hidden by name here as well, whatever the SQL looked like.
        var masked = masker.Mask(executionResult.Rows, client.CanViewPii);
        var maskedColumns = (generation.MaskedColumns ?? [])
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
            RelevantTables  = generation.RelevantTables,
            TablesUsed      = generation.TablesUsed,
            GeneratedSql    = generatedSql,
            ValidatedSql    = safeSql,
            ConfidenceScore = generation.ConfidenceScore,
            Rows            = masked.Rows,
            RowCount        = executionResult.RowCount,
            ExecutionTimeMs = executionResult.ExecutionTimeMs,
            MaskedColumns   = maskedColumns,
            Summary         = ResultSummarizer.Summarize(masked.Rows, executionResult.Message.Contains("truncated")),
            ContextQuestion = history is { Count: > 0 } ? history[^1].Question : null,
            SchemaVersion   = generation.SchemaVersion,
            Model           = generation.Model
        };
    }
}
