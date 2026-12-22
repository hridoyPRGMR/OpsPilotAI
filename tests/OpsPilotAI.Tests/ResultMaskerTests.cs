using OpsPilotAI.Features.Query.Services;
using Xunit;

namespace OpsPilotAI.Tests;

public class ResultMaskerTests
{
    private static readonly ResultMasker Masker = new(["*email*", "*phone*", "users.dob"]);

    private static Dictionary<string, object?> Row(params (string, object?)[] cells) =>
        cells.ToDictionary(c => c.Item1, c => c.Item2);

    [Fact]
    public void Masks_protected_columns_by_name_for_clients_without_permission()
    {
        IReadOnlyList<object> rows =
        [
            Row(("Id", 1), ("Name", "Ana"), ("Email", "a@x.io"), ("PhoneNumber", "555")),
            Row(("Id", 2), ("Name", "Bo"), ("Email", null), ("PhoneNumber", "777")),
        ];

        var outcome = Masker.Mask(rows, canViewPii: false);

        Assert.Equal(["Email", "PhoneNumber"], outcome.MaskedColumns);
        var first = (IDictionary<string, object?>)outcome.Rows[0];
        Assert.Equal("Ana", first["Name"]);
        Assert.Equal("***", first["Email"]);
        Assert.Equal("***", first["PhoneNumber"]);
        Assert.Null(((IDictionary<string, object?>)outcome.Rows[1])["Email"]);   // null stays null
        Assert.Equal(["Id", "Name", "Email", "PhoneNumber"], first.Keys);         // column order kept
    }

    [Fact]
    public void Leaves_rows_alone_for_clients_that_may_see_pii()
    {
        IReadOnlyList<object> rows = [Row(("Email", "a@x.io"))];
        var outcome = Masker.Mask(rows, canViewPii: true);
        Assert.Same(rows, outcome.Rows);
        Assert.Empty(outcome.MaskedColumns);
    }

    [Fact]
    public void Does_not_touch_a_result_without_protected_columns()
    {
        IReadOnlyList<object> rows = [Row(("Id", 1), ("Total", 9.5))];
        Assert.Same(rows, Masker.Mask(rows, canViewPii: false).Rows);
    }

    [Fact]
    public void Empty_results_pass_through() =>
        Assert.Empty(Masker.Mask([], canViewPii: false).Rows);

    [Theory]
    [InlineData("email", true)]
    [InlineData("EMAIL", true)]
    [InlineData("user_email_address", true)]
    [InlineData("dob", true)]            // table-qualified pattern matches the column part
    [InlineData("name", false)]
    [InlineData("UserId", false)]
    public void Pattern_matching(string column, bool expected) =>
        Assert.Equal(expected, Masker.IsProtected(column));

    [Fact]
    public void Default_patterns_cover_common_personal_data_without_catching_ids()
    {
        var masker = new ResultMasker(OpsPilotAI.Infrastructure.Security.SecurityOptions.DefaultPiiColumns.Split(','));
        foreach (var protectedName in new[] { "Email", "phone_number", "Password", "PasswordHash", "ssn", "CardNumber", "api_key", "AccessToken", "IBAN" })
            Assert.True(masker.IsProtected(protectedName), protectedName);
        foreach (var open in new[] { "Id", "UserId", "RoomId", "Name", "Total", "CreatedAt", "Status" })
            Assert.False(masker.IsProtected(open), open);
    }
}
