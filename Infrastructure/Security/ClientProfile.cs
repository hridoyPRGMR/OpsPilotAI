using System.Security.Claims;
using Microsoft.Extensions.Options;

namespace OpsPilotAI.Infrastructure.Security;

/// <summary>What an authenticated API client is allowed to do. Built from its configuration entry.</summary>
/// <param name="ClientId">The caller, as recorded in the audit log.</param>
/// <param name="AllowedTables">Null = no table restriction beyond what the engine shows.</param>
/// <param name="CanViewPii">False = personal-data columns are masked.</param>
/// <param name="DbRole">Optional PostgreSQL role the queries run under.</param>
/// <param name="CanCurate">May teach the engine: confirmed answers become examples, definitions are saved.</param>
public sealed record ClientProfile(
    string ClientId,
    IReadOnlyList<string>? AllowedTables,
    bool CanViewPii,
    string? DbRole,
    bool CanCurate = false)
{
    /// <summary>True when the client has no table list and may see personal data: an operator.</summary>
    public bool IsUnrestricted => AllowedTables is null && CanViewPii;

    public bool MaySee(string table) =>
        AllowedTables is null || AllowedTables.Contains(table, StringComparer.OrdinalIgnoreCase);

    /// <summary>The most restrictive profile: nothing visible, everything masked.</summary>
    public static ClientProfile Anonymous { get; } = new("anonymous", [], false, null);
}

public interface IClientProfileProvider
{
    ClientProfile For(ClaimsPrincipal user);
}

public sealed class ClientProfileProvider(IOptionsMonitor<ApiKeyAuthOptions> options) : IClientProfileProvider
{
    public ClientProfile For(ClaimsPrincipal user)
    {
        var name = user.Identity is { IsAuthenticated: true, Name: { } n } ? n : null;
        var client = name is null
            ? null
            : options.CurrentValue.ApiKeys.FirstOrDefault(k =>
                string.Equals(k.ClientId, name, StringComparison.OrdinalIgnoreCase));

        return client is null
            ? ClientProfile.Anonymous
            : new ClientProfile(client.ClientId, client.EffectiveAllowedTables(), client.CanViewPii, client.DbRole, client.CanCurate);
    }
}
