using System.ComponentModel.DataAnnotations;
using System.Text.RegularExpressions;

namespace OpsPilotAI.Infrastructure.Security;

/// <summary>
/// API clients allowed to call OpsPilotAI. Bound from "Authentication:ApiKeys".
/// In production supply keys via environment variables / a secret store, e.g.
/// Authentication__ApiKeys__0__ClientId and Authentication__ApiKeys__0__Key.
///
/// Each entry is also a *profile*: it decides which tables the client may query, whether it may
/// see personal data unmasked, and (optionally) which PostgreSQL role its queries run under.
/// Create one entry per person or per application so the audit log says who asked what.
/// </summary>
public sealed class ApiKeyAuthOptions
{
    public const string SectionName = "Authentication";

    [MinLength(1, ErrorMessage = "Configure at least one API client under Authentication:ApiKeys.")]
    public List<ApiClientKey> ApiKeys { get; init; } = [];

    /// <summary>Returns a problem description, or null when the configuration is usable.</summary>
    public string? Validate()
    {
        var seen = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
        foreach (var client in ApiKeys)
        {
            if (string.IsNullOrWhiteSpace(client.ClientId))
                return "Every Authentication:ApiKeys entry needs a ClientId.";
            if (!seen.Add(client.ClientId))
                return $"Authentication:ApiKeys has two entries with ClientId '{client.ClientId}'.";
            if (client.Key is { Length: < 16 })
                return $"Client '{client.ClientId}': Key must be at least 16 characters.";
            if (string.IsNullOrEmpty(client.Key) == string.IsNullOrEmpty(client.KeySha256))
                return $"Client '{client.ClientId}': set exactly one of Key or KeySha256.";
            if (client.KeySha256 is { Length: > 0 } hash && !ApiClientKey.IsSha256Hex(hash))
                return $"Client '{client.ClientId}': KeySha256 must be 64 hex characters.";
            if (client.DbRole is { Length: > 0 } role && !ApiClientKey.IsRoleName(role))
                return $"Client '{client.ClientId}': DbRole '{role}' is not a valid PostgreSQL role name.";
        }
        return null;
    }
}

public sealed partial class ApiClientKey
{
    [Required]
    public required string ClientId { get; init; }

    /// <summary>The key in clear text (min 16 chars). Prefer <see cref="KeySha256"/> outside local use.</summary>
    public string? Key { get; init; }

    /// <summary>SHA-256 of the key, hex. Lets the configuration hold no secret: `printf %s "$KEY" | sha256sum`.</summary>
    public string? KeySha256 { get; init; }

    /// <summary>Tables this client may query. Null = every table the engine shows. Empty = none.</summary>
    public List<string>? AllowedTables { get; init; }

    /// <summary>Same as <see cref="AllowedTables"/> as one comma-separated value (convenient for env vars).</summary>
    public string? AllowedTablesCsv { get; init; }

    /// <summary>
    /// May see personal data (columns matching Security:PiiColumns) unmasked. Default false:
    /// those values come back as ***.
    /// </summary>
    public bool CanViewPii { get; init; }

    /// <summary>May teach the engine (verified examples from 👍 ratings and corrections, glossary terms). Default false.</summary>
    public bool CanCurate { get; init; }

    /// <summary>
    /// PostgreSQL role the client's queries run under (SET LOCAL ROLE). The connection user must be
    /// a member of it. Gives a database-enforced limit on top of <see cref="AllowedTables"/>.
    /// </summary>
    public string? DbRole { get; init; }

    public IReadOnlyList<string>? EffectiveAllowedTables()
    {
        var csv = (AllowedTablesCsv ?? string.Empty)
            .Split(',', StringSplitOptions.RemoveEmptyEntries | StringSplitOptions.TrimEntries);
        if (csv.Length == 0)
            return AllowedTables;
        return [.. (AllowedTables ?? []).Concat(csv).Distinct(StringComparer.Ordinal)];
    }

    public static bool IsSha256Hex(string value) => Sha256Hex().IsMatch(value);

    public static bool IsRoleName(string value) => RoleName().IsMatch(value);

    [GeneratedRegex("^[0-9a-fA-F]{64}$")]
    private static partial Regex Sha256Hex();

    [GeneratedRegex(@"^[A-Za-z_][A-Za-z0-9_$]{0,62}$")]
    private static partial Regex RoleName();
}
