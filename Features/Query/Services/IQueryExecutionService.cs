using OpsPilotAI.Features.Query.Models;

namespace OpsPilotAI.Features.Query.Services;

public interface IQueryExecutionService
{
    /// <param name="dbRole">Optional PostgreSQL role to run the query under (SET LOCAL ROLE).</param>
    Task<ExecutionResult> ExecuteAsync(string sql, string? dbRole = null, CancellationToken cancellationToken = default);
}
