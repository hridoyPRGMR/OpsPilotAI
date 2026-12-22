using System.Security.Claims;
using System.Security.Cryptography;
using System.Text;
using System.Text.Encodings.Web;
using Microsoft.AspNetCore.Authentication;

namespace OpsPilotAI.Infrastructure.Security;

/// <summary>
/// Authenticates requests carrying a known key in the X-Api-Key header.
/// The authenticated principal's name is the configured ClientId, which also serves as the
/// rate-limiting partition key.
/// </summary>
public sealed class ApiKeyAuthenticationHandler(
    IOptionsMonitor<AuthenticationSchemeOptions> options,
    ILoggerFactory loggerFactory,
    UrlEncoder encoder,
    IOptionsMonitor<ApiKeyAuthOptions> apiKeys) : AuthenticationHandler<AuthenticationSchemeOptions>(options, loggerFactory, encoder)
{
    public const string SchemeName = "ApiKey";
    public const string HeaderName = "X-Api-Key";

    protected override Task<AuthenticateResult> HandleAuthenticateAsync()
    {
        if (!Request.Headers.TryGetValue(HeaderName, out var values) || string.IsNullOrWhiteSpace(values))
            return Task.FromResult(AuthenticateResult.NoResult());

        // Compare fixed-length hashes in constant time so neither key content nor length leaks.
        var presented = SHA256.HashData(Encoding.UTF8.GetBytes(values.ToString()));

        foreach (var client in apiKeys.CurrentValue.ApiKeys)
        {
            var expected = client.KeySha256 is { Length: > 0 } hex
                ? Convert.FromHexString(hex)
                : SHA256.HashData(Encoding.UTF8.GetBytes(client.Key ?? string.Empty));
            if (expected.Length != presented.Length || !CryptographicOperations.FixedTimeEquals(presented, expected))
                continue;

            var identity = new ClaimsIdentity(
                [new Claim(ClaimTypes.Name, client.ClientId), new Claim(ClaimTypes.NameIdentifier, client.ClientId)],
                SchemeName);

            return Task.FromResult(AuthenticateResult.Success(
                new AuthenticationTicket(new ClaimsPrincipal(identity), SchemeName)));
        }

        return Task.FromResult(AuthenticateResult.Fail("Invalid API key."));
    }

    protected override async Task HandleChallengeAsync(AuthenticationProperties properties)
    {
        Response.StatusCode = StatusCodes.Status401Unauthorized;
        Response.Headers.WWWAuthenticate = $"{SchemeName} header=\"{HeaderName}\"";
        await Response.WriteAsJsonAsync(new
        {
            statusCode = StatusCodes.Status401Unauthorized,
            message = $"A valid API key is required in the {HeaderName} header."
        });
    }
}
