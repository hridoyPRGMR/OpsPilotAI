using OpsPilotAI.Common.Exceptions;
using OpsPilotAI.Features.Query.Models;
using OpsPilotAI.Infrastructure.AiEngine;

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
    IOptions<QueryExecutionOptions> executionOptions,
    ILogger<QueryOrchestrationService> logger) : IQueryOrchestrationService
{
    public async Task<TextToSqlResult> ExecuteAsync(
        string question,
        IProgress<QueryProgress>? progress = null,
        CancellationToken cancellationToken = default)
    {
        logger.LogInformation("Pipeline start — question: {Question}", question);

        // Stage 1: SQL generation (AI engine)
        progress?.Report(new QueryProgress(nameof(PipelineStage.SqlGeneration),
            "Finding the relevant tables and writing the SQL…"));
        var generation = await aiEngine.GenerateSqlAsync(question, cancellationToken);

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
                ClarificationQuestion = generation.ClarificationQuestion
            };
        }

        var generatedSql = generation.Sql;
        if (string.IsNullOrWhiteSpace(generatedSql))
            throw new PipelineException(PipelineStage.SqlGeneration, "The AI engine returned no SQL.");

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
        var executionResult = await execution.ExecuteAsync(safeSql, cancellationToken);

        logger.LogInformation(
            "Pipeline complete — {RowCount} rows in {Ms}ms",
            executionResult.RowCount,
            executionResult.ExecutionTimeMs);

        return new TextToSqlResult
        {
            Success         = true,
            Message         = executionResult.Message,
            RelevantTables  = generation.RelevantTables,
            GeneratedSql    = generatedSql,
            ValidatedSql    = safeSql,
            ConfidenceScore = generation.ConfidenceScore,
            Rows            = executionResult.Rows,
            RowCount        = executionResult.RowCount,
            ExecutionTimeMs = executionResult.ExecutionTimeMs
        };
    }
}
