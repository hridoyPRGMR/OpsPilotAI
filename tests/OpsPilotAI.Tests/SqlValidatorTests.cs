using OpsPilotAI.Infrastructure.Dialects.Postgres;
using OpsPilotAI.Features.Query.Services;
using Xunit;

namespace OpsPilotAI.Tests;

public class SqlValidatorTests
{
    private readonly PostgresSqlValidator _validator = new();

    [Theory]
    [InlineData("SELECT * FROM film LIMIT 5")]
    [InlineData("select title from film where last_update > now() limit 5;")]
    [InlineData("WITH t AS (SELECT 1 AS x) SELECT x FROM t")]
    [InlineData("SELECT * FROM film WHERE status = 'delete' OR note = 'DROP TABLE x'")]    // keywords in values are data
    [InlineData("SELECT \"Set\", \"Execute\" FROM t")]                                     // ...and in quoted identifiers
    [InlineData("SELECT 'a;b' AS x")]                                                      // semicolon inside a literal
    [InlineData("SELECT $$; DROP TABLE x$$ AS x")]                                         // dollar-quoted text
    [InlineData("SELECT 1 /* DELETE */ -- UPDATE\n, 2")]                                   // comments
    [InlineData("SELECT created_at, deleted_flag, reset_count FROM orders")]               // words that merely contain keywords
    [InlineData("VALUES (1), (2)")]
    [InlineData("(SELECT 1) UNION (SELECT 2)")]
    [InlineData("SELECT lower(name), now(), pg_size_pretty(pg_database_size(current_database())) FROM t")]
    public void Allows_read_only_queries(string sql) =>
        Assert.True(_validator.Validate(sql).IsValid, _validator.Validate(sql).Message);

    [Theory]
    [InlineData("", "empty")]
    [InlineData("   ", "empty")]
    [InlineData("DELETE FROM film", "DELETE")]
    [InlineData("INSERT INTO film VALUES (1)", "INSERT")]
    [InlineData("DROP TABLE film", "DROP")]
    [InlineData("SELECT 1; DROP TABLE film", "single")]
    [InlineData("SELECT * INTO t2 FROM film", "INTO")]
    [InlineData("SELECT * FROM film FOR UPDATE", "UPDATE")]
    [InlineData("WITH d AS (DELETE FROM film RETURNING *) SELECT * FROM d", "DELETE")]
    [InlineData("EXPLAIN SELECT 1", "Only SELECT")]
    [InlineData("SET statement_timeout = 0", "SET")]
    [InlineData("SELECT 1 /* x */; SELECT 2", "single")]
    public void Blocks_writes_and_multiple_statements(string sql, string expected)
    {
        var (valid, message) = _validator.Validate(sql);
        Assert.False(valid);
        Assert.Contains(expected, message, StringComparison.OrdinalIgnoreCase);
    }

    [Theory]
    [InlineData("SELECT pg_read_file('/etc/passwd')")]
    [InlineData("SELECT pg_catalog.pg_read_file('/etc/passwd')")]
    [InlineData("SELECT \"pg_read_file\"('/etc/passwd')")]
    [InlineData("SELECT PG_READ_BINARY_FILE ('/x')")]
    [InlineData("SELECT pg_ls_dir('/')")]
    [InlineData("SELECT pg_sleep(60)")]
    [InlineData("SELECT pg_terminate_backend(1)")]
    [InlineData("SELECT pg_advisory_lock(1)")]
    [InlineData("SELECT lo_import('/etc/passwd')")]
    [InlineData("SELECT * FROM dblink('host=x', 'select 1') AS t(a int)")]
    [InlineData("SELECT query_to_xml('select * from users', true, false, '')")]
    [InlineData("SELECT database_to_xml(true, false, '')")]
    [InlineData("SELECT set_config('statement_timeout', '0', false)")]
    [InlineData("SELECT current_setting('data_directory')")]
    [InlineData("SELECT nextval('s')")]
    [InlineData("SELECT (SELECT pg_read_file('/x'))")]
    public void Blocks_dangerous_functions(string sql)
    {
        var (valid, message) = _validator.Validate(sql);
        Assert.False(valid);
        Assert.Contains("not allowed", message);
    }

    [Fact]
    public void A_dangerous_name_inside_a_literal_is_just_text() =>
        Assert.True(_validator.Validate("SELECT 'pg_read_file(''/x'')' AS note").IsValid);

    [Theory]
    [InlineData("pg_read_file", true)]
    [InlineData("PG_SLEEP", true)]
    [InlineData("lo_get", true)]
    [InlineData("query_to_xml", true)]
    [InlineData("lower", false)]
    [InlineData("count", false)]
    [InlineData("pg_typeof", false)]
    [InlineData("pg_size_pretty", false)]
    public void Function_rules(string name, bool denied) =>
        Assert.Equal(denied, PostgresSqlValidator.IsDeniedFunction(name));

    [Fact]
    public void EnsureLimit_adds_a_limit_unless_the_query_has_one()
    {
        Assert.Equal("SELECT 1 LIMIT 100;", _validator.EnsureLimit("SELECT 1;"));
        Assert.Equal("SELECT 1 LIMIT 5;", _validator.EnsureLimit("SELECT 1 LIMIT 5"));
        Assert.Equal("SELECT 1 FETCH FIRST 1 ROWS WITH TIES;", _validator.EnsureLimit("SELECT 1 FETCH FIRST 1 ROWS WITH TIES"));
        Assert.Equal("SELECT 'limit' AS x LIMIT 7;", _validator.EnsureLimit("SELECT 'limit' AS x", 7));
    }
}

public class PostgresSqlLexerTests
{
    [Fact]
    public void Blanks_literals_and_comments_but_keeps_code()
    {
        var clean = PostgresSqlLexer.Sanitize("SELECT 'it''s' /* c */ FROM t -- tail", keepQuotedIdentifiers: false);
        Assert.DoesNotContain("it", clean.Replace("SELECT", "").Replace("FROM", ""));
        Assert.Contains("SELECT", clean);
        Assert.Contains("FROM t", clean);
        Assert.DoesNotContain("tail", clean);
    }

    [Fact]
    public void Quoted_identifiers_are_kept_or_blanked_on_request()
    {
        Assert.Contains("\"Delete\"", PostgresSqlLexer.Sanitize("SELECT \"Delete\" FROM t", keepQuotedIdentifiers: true));
        Assert.DoesNotContain("Delete", PostgresSqlLexer.Sanitize("SELECT \"Delete\" FROM t", keepQuotedIdentifiers: false));
    }

    [Fact]
    public void Handles_escape_strings_nested_comments_and_dollar_tags()
    {
        Assert.DoesNotContain("DROP", PostgresSqlLexer.Sanitize(@"SELECT E'it\'s DROP' AS x", false));
        Assert.DoesNotContain("DROP", PostgresSqlLexer.Sanitize("SELECT /* a /* DROP */ b */ 1", false));
        Assert.DoesNotContain("DROP", PostgresSqlLexer.Sanitize("SELECT $body$ DROP $body$ AS x", false));
    }

    [Fact]
    public void A_dollar_parameter_is_not_a_quote() =>
        Assert.Equal("SELECT $1", PostgresSqlLexer.Sanitize("SELECT $1", false));

    [Fact]
    public void Unterminated_literals_blank_to_the_end() =>
        Assert.DoesNotContain("DROP", PostgresSqlLexer.Sanitize("SELECT 'oops DROP", false));
}
