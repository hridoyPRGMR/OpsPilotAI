using OpsPilotAI.Features.Query.Models;

namespace OpsPilotAI.Features.Query.Services;

public interface IQueryOrchestrationService
{
    /// <param name="progress">Optional. Receives a notification as each pipeline stage starts.</param>
    Task<TextToSqlResult> ExecuteAsync(
        string question,
        IProgress<QueryProgress>? progress = null,
        CancellationToken cancellationToken = default);
}
