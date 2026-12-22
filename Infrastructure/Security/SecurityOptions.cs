namespace OpsPilotAI.Infrastructure.Security;

/// <summary>Data-protection settings. Bound from "Security".</summary>
public sealed class SecurityOptions
{
    public const string SectionName = "Security";

    /// <summary>
    /// Column-name glob patterns (comma-separated, case-insensitive) treated as personal data.
    /// Clients without CanViewPii get ***. Keep in sync with the engine's PII_COLUMNS (docker-compose
    /// passes the same value to both).
    /// </summary>
    public string PiiColumns { get; init; } = DefaultPiiColumns;

    /// <summary>
    /// Refuse to start when the database user is a superuser, can write, or can read server files.
    /// Off by default (a warning is logged and /healthz reports Degraded) so existing setups keep
    /// working; turn it on in production.
    /// </summary>
    public bool RequireLeastPrivilegeDbUser { get; init; }

    public const string DefaultPiiColumns =
        "*email*,*phone*,*mobile*,*password*,*passwd*,*secret*,*ssn*,*national_id*,*nationalid*," +
        "*passport*,*card_number*,*cardnumber*,*credit_card*,*creditcard*,*cvv*,*iban*," +
        "*api_key*,*apikey*,*token*";

    public IReadOnlyList<string> PiiPatterns() =>
        PiiColumns.Split(',', StringSplitOptions.RemoveEmptyEntries | StringSplitOptions.TrimEntries);
}
