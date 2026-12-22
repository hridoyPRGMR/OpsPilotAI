using OpsPilotAI.Features.Query.Dtos;
using OpsPilotAI.Features.Query.Models;
using OpsPilotAI.Infrastructure.Security;

namespace OpsPilotAI.Features.Query.Services;

public interface IQueryOrchestrationService
{
    /// <param name="client">Who is asking: sets the tables, PII masking and database role.</param>
    /// <param name="history">Earlier turns, oldest first, for follow-up questions.</param>
    /// <param name="progress">Optional. Receives a notification as each pipeline stage starts.</param>
    Task<TextToSqlResult> ExecuteAsync(
        string question,
        ClientProfile client,
        IProgress<QueryProgress>? progress = null,
        IReadOnlyList<ConversationTurn>? history = null,
        CancellationToken cancellationToken = default);
}
