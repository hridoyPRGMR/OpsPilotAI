using OpsPilotAI.Infrastructure.Security;

namespace OpsPilotAI.Infrastructure.Dialects.Sqlite;

/// <summary>
/// A data file has no logins to over-privilege: the gateway opens it read-only whatever the operating system would
/// allow, so there is never a finding. The remedy is the one hardening step left, mounting the file read-only.
/// </summary>
public sealed class SqlitePrivilegeProbe : IPrivilegeProbe
{
    public string Remedy =>
        "Mount the data file read-only for the gateway (in Docker: the :ro flag on the volume). Only the AI engine, which loads uploads, needs to write it.";

    public Task<PrivilegeReport> ReadAsync(CancellationToken cancellationToken) =>
        Task.FromResult(new PrivilegeReport("read-only file", []));
}
