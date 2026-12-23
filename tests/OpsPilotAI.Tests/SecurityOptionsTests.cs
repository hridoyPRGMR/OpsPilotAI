using OpsPilotAI.Infrastructure.Dialects.Postgres;
using System.Security.Claims;
using Microsoft.Extensions.Options;
using OpsPilotAI.Infrastructure.Security;
using Xunit;

namespace OpsPilotAI.Tests;

public class ApiKeyAuthOptionsTests
{
    private const string Key = "0123456789abcdef-long-enough";

    private static ApiKeyAuthOptions Options(params ApiClientKey[] keys) => new() { ApiKeys = [.. keys] };

    [Fact]
    public void A_plain_key_or_a_hash_is_valid() =>
        Assert.Null(Options(
            new ApiClientKey { ClientId = "a", Key = Key },
            new ApiClientKey { ClientId = "b", KeySha256 = new string('a', 64) }).Validate());

    [Theory]
    [InlineData(null, null, "exactly one")]
    [InlineData("0123456789abcdef-long-enough", "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", "exactly one")]
    [InlineData("short", null, "16 characters")]
    [InlineData(null, "not-hex", "64 hex")]
    public void Rejects_unusable_key_settings(string? key, string? hash, string expected)
    {
        var problem = Options(new ApiClientKey { ClientId = "a", Key = key, KeySha256 = hash }).Validate();
        Assert.NotNull(problem);
        Assert.Contains(expected, problem);
    }

    [Fact]
    public void Rejects_duplicate_client_ids_and_bad_role_names()
    {
        Assert.Contains("two entries", Options(
            new ApiClientKey { ClientId = "a", Key = Key },
            new ApiClientKey { ClientId = "A", Key = Key + "x" }).Validate());
        Assert.Contains("valid PostgreSQL role", Options(
            new ApiClientKey { ClientId = "a", Key = Key, DbRole = "x\"; DROP ROLE y; --" }).Validate());
    }

    [Fact]
    public void Table_lists_merge_the_list_and_the_comma_separated_form()
    {
        var client = new ApiClientKey { ClientId = "a", Key = Key, AllowedTables = ["Rooms"], AllowedTablesCsv = "Bookings, Rooms ,Users" };
        Assert.Equal(["Rooms", "Bookings", "Users"], client.EffectiveAllowedTables());
        Assert.Null(new ApiClientKey { ClientId = "a", Key = Key }.EffectiveAllowedTables());
        Assert.Empty(new ApiClientKey { ClientId = "a", Key = Key, AllowedTables = [] }.EffectiveAllowedTables()!);
    }
}

public class ClientProfileTests
{
    private static ClaimsPrincipal User(string? name) =>
        name is null
            ? new ClaimsPrincipal(new ClaimsIdentity())
            : new ClaimsPrincipal(new ClaimsIdentity([new Claim(ClaimTypes.Name, name)], "ApiKey"));

    private static ClientProfileProvider Provider() => new(new StaticMonitor(new ApiKeyAuthOptions
    {
        ApiKeys =
        [
            new ApiClientKey { ClientId = "admin", Key = new string('k', 20), CanViewPii = true },
            new ApiClientKey { ClientId = "analyst", Key = new string('j', 20), AllowedTablesCsv = "Bookings,Rooms", DbRole = "analyst_ro" },
        ]
    }));

    [Fact]
    public void Operators_are_unrestricted()
    {
        var profile = Provider().For(User("admin"));
        Assert.True(profile.IsUnrestricted);
        Assert.True(profile.MaySee("Anything"));
    }

    [Fact]
    public void Analysts_are_limited_and_masked()
    {
        var profile = Provider().For(User("ANALYST"));
        Assert.False(profile.IsUnrestricted);
        Assert.False(profile.CanViewPii);
        Assert.Equal("analyst_ro", profile.DbRole);
        Assert.True(profile.MaySee("bookings"));
        Assert.False(profile.MaySee("Users"));
    }

    [Fact]
    public void Unknown_and_anonymous_callers_get_nothing()
    {
        foreach (var user in new[] { User("ghost"), User(null) })
        {
            var profile = Provider().For(user);
            Assert.Empty(profile.AllowedTables!);
            Assert.False(profile.CanViewPii);
            Assert.False(profile.MaySee("Bookings"));
        }
    }

    private sealed class StaticMonitor(ApiKeyAuthOptions value) : IOptionsMonitor<ApiKeyAuthOptions>
    {
        public ApiKeyAuthOptions CurrentValue => value;
        public ApiKeyAuthOptions Get(string? name) => value;
        public IDisposable? OnChange(Action<ApiKeyAuthOptions, string?> listener) => null;
    }
}

public class DbPrivilegeRulesTests
{
    private static DbPrivilegeFacts Facts(
        bool superuser = false, bool read = false, bool write = false, bool program = false,
        bool roles = false, bool dbs = false, bool rls = false, int writable = 0) =>
        new("app", superuser, roles, dbs, rls, read, write, program, writable);

    [Fact]
    public void A_read_only_user_has_no_findings() => Assert.Empty(DbPrivilegeRules.Findings(Facts()));

    [Fact]
    public void Each_risky_capability_is_reported()
    {
        var findings = DbPrivilegeRules.Findings(Facts(true, true, true, true, true, true, true, 3));
        Assert.Equal(8, findings.Count);
        Assert.Contains(findings, f => f.Contains("SUPERUSER"));
        Assert.Contains(findings, f => f.Contains("3 table"));
    }

    [Fact]
    public void Write_access_alone_is_a_finding() =>
        Assert.Single(DbPrivilegeRules.Findings(Facts(writable: 1)));
}
