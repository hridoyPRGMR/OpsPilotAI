namespace OpsPilotAI.Features.Setup;

/// <summary>One line of the setup checklist. State: ok, warn (works, but fix it) or fail (blocks questions).</summary>
public sealed record SetupCheck(string Id, string Title, string State, string Detail, string? Fix = null, string? Sql = null);

/// <param name="AcceptsFiles">True when the engine takes uploaded CSV / Excel files into a data file it manages; the setup page then shows the upload box.</param>
public sealed record SetupReport(bool Ready, IReadOnlyList<SetupCheck> Checks, bool AcceptsFiles = false, string Dialect = "postgresql");

/// <summary>The parts of a database connection. The password is only ever held to test it: it is never stored or logged.</summary>
public sealed record ConnectionParts(string Host, int Port, string Database, string Username, string Password, string SslMode);

/// <summary>What the gateway found out about the database it is configured with (nothing secret).</summary>
public sealed record DatabaseInspection(
    bool Reachable, string? Error, string? Database, string? User, IReadOnlyList<string> PrivilegeFindings, int Tables = 0, string? ServerVersion = null);

public sealed record ConnectionTestRequest(string Connection, string? Schema = null);

public sealed record ConnectionTestResult(
    bool Reachable,
    string? Error,
    string? ServerVersion,
    string? User,
    int Tables,
    IReadOnlyList<string> PrivilegeFindings,
    IReadOnlyList<string> Notes,
    string? RoleSql,
    string EnvBlock);
