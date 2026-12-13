using System.ComponentModel.DataAnnotations;

namespace OpsPilotAI.Infrastructure.Security;

/// <summary>
/// API clients allowed to call OpsPilotAI. Bound from "Authentication:ApiKeys".
/// In production supply keys via environment variables / a secret store, e.g.
/// Authentication__ApiKeys__0__ClientId and Authentication__ApiKeys__0__Key.
/// </summary>
public sealed class ApiKeyAuthOptions
{
    public const string SectionName = "Authentication";

    [MinLength(1, ErrorMessage = "Configure at least one API client under Authentication:ApiKeys.")]
    public List<ApiClientKey> ApiKeys { get; init; } = [];
}

public sealed class ApiClientKey
{
    [Required]
    public required string ClientId { get; init; }

    [Required, MinLength(16)]
    public required string Key { get; init; }
}
