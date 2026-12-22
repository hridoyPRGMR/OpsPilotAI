namespace OpsPilotAI.Infrastructure.Security;

/// <summary>One line of the audit trail: who asked what, which SQL ran, and what came back.</summary>
public sealed record AuditEntry(
    string ClientId,
    string Question,
    string Outcome,
    string? Stage = null,
    string? Sql = null,
    int RowCount = 0,
    IReadOnlyList<string>? MaskedColumns = null,
    IReadOnlyList<string>? Tables = null,
    string? Model = null,
    string? Error = null,
    long ElapsedMs = 0);

public interface IQueryAudit
{
    void Record(AuditEntry entry);
}

/// <summary>
/// Writes audit entries through a dedicated logger category so Serilog can route them to their
/// own file (logs/audit-*.log, see Program.cs). Result data is never logged, only counts and
/// column names.
/// </summary>
public sealed class QueryAudit(ILoggerFactory loggerFactory) : IQueryAudit
{
    public const string Category = "OpsPilotAI.Audit";

    private readonly ILogger _logger = loggerFactory.CreateLogger(Category);

    public void Record(AuditEntry e) =>
        _logger.LogInformation(
            "AUDIT client={ClientId} outcome={Outcome} stage={Stage} rows={RowCount} elapsedMs={ElapsedMs} " +
            "tables={Tables} masked={MaskedColumns} model={Model} question={Question} sql={Sql} error={Error}",
            e.ClientId, e.Outcome, e.Stage, e.RowCount, e.ElapsedMs,
            e.Tables ?? [], e.MaskedColumns ?? [], e.Model, e.Question, e.Sql, e.Error);
}
