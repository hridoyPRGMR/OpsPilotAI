using Microsoft.Extensions.Diagnostics.HealthChecks;
using Microsoft.Extensions.Options;

namespace OpsPilotAI.Infrastructure.Security;

/// <summary>What the gateway's database login is allowed to do beyond reading, in plain words. Empty means least-privilege.</summary>
public sealed record PrivilegeReport(string UserName, IReadOnlyList<string> Findings);

/// <summary>
/// Reads the gateway's database login and says what it can do beyond reading. How that is found out is the dialect's
/// business (each database keeps roles and rights in its own catalog).
/// </summary>
public interface IPrivilegeProbe
{
    Task<PrivilegeReport> ReadAsync(CancellationToken cancellationToken);

    /// <summary>What to do about a login that can do more than read, for this database.</summary>
    string Remedy { get; }
}

/// <summary>Reports an over-privileged database user as Degraded in /healthz.</summary>
public sealed class DbPrivilegeHealthCheck(IPrivilegeProbe probe) : IHealthCheck
{
    public async Task<HealthCheckResult> CheckHealthAsync(
        HealthCheckContext context, CancellationToken cancellationToken = default)
    {
        try
        {
            var report = await probe.ReadAsync(cancellationToken);
            return report.Findings.Count == 0
                ? HealthCheckResult.Healthy($"Database user '{report.UserName}' is least-privilege.")
                : HealthCheckResult.Degraded(
                    $"Database user '{report.UserName}' {string.Join("; ", report.Findings)}.");
        }
        catch (Exception ex) when (ex is not OperationCanceledException)
        {
            // The database being down is reported by the connection check, not here.
            return HealthCheckResult.Healthy("Not checked: database unavailable.");
        }
    }
}

/// <summary>
/// Logs the same findings at startup and, when Security:RequireLeastPrivilegeDbUser is on, refuses
/// to start. A database that is not reachable yet never blocks startup.
/// </summary>
public sealed class DbPrivilegeStartupCheck(
    IPrivilegeProbe probe,
    IOptions<SecurityOptions> options,
    ILogger<DbPrivilegeStartupCheck> logger) : IHostedService
{
    public async Task StartAsync(CancellationToken cancellationToken)
    {
        PrivilegeReport report;
        try
        {
            report = await probe.ReadAsync(cancellationToken);
        }
        catch (Exception ex) when (ex is not OperationCanceledException)
        {
            logger.LogWarning("Could not check the database user's privileges (database unavailable?): {Message}", ex.Message);
            return;
        }

        if (report.Findings.Count == 0)
        {
            logger.LogInformation("Database user '{User}' is least-privilege.", report.UserName);
            return;
        }

        var summary = $"Database user '{report.UserName}' {string.Join("; ", report.Findings)}.";
        if (options.Value.RequireLeastPrivilegeDbUser)
            throw new InvalidOperationException(
                $"{summary} Security:RequireLeastPrivilegeDbUser is on. {probe.Remedy}");

        logger.LogWarning("{Summary} Generated SQL is still limited to a READ ONLY transaction and validated, " +
                          "but a least-privilege user is the strongest protection. {Remedy}",
            summary, probe.Remedy);
    }

    public Task StopAsync(CancellationToken cancellationToken) => Task.CompletedTask;
}
