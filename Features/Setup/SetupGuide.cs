namespace OpsPilotAI.Features.Setup;

/// <summary>
/// What the setup assistant needs to say about one kind of database. The words differ between databases (how a login
/// is created, how a connection string looks, what a failure means); the assistant itself does not.
/// </summary>
public interface ISetupGuide
{
    /// <summary>The name of the read-only login the assistant proposes.</summary>
    string ReaderRole { get; }

    /// <summary>Whether this database has logins whose rights can be checked. A data file does not, so the checklist
    /// leaves out the privilege line instead of saying something meaningless about it.</summary>
    bool HasLogins { get; }

    /// <summary>The schema the checklist and the connection test assume when none is given: "public" for PostgreSQL, the
    /// database itself for MySQL (where the two are the same thing). <paramref name="parts"/> is null when no connection was pasted.</summary>
    string DefaultSchema(ConnectionParts? parts);

    /// <summary>The checklist line for a database that answered.</summary>
    string Connected(DatabaseInspection db);

    /// <summary>What to do when the app cannot reach the database.</summary>
    string ConnectFix { get; }

    /// <summary>What to do when only the AI engine cannot reach it.</summary>
    string EngineConnectFix { get; }

    /// <summary>What to do when the database is reachable but the assistant sees no table.</summary>
    string NoTablesFix(string schema);

    /// <summary>Reads a pasted connection string in any of the shapes this database uses. Only host, port, database, user,
    /// password and SSL mode may be taken from it, so no other connection keyword can be smuggled into a test.</summary>
    bool TryParse(string? input, out ConnectionParts parts, out string error);

    /// <summary>The statements that create a login which can only read, for this database and schema.</summary>
    string ReadOnlyRoleSql(string database, string schema);

    /// <summary>The <c>.env</c> lines for these parts. The password is never echoed back: a placeholder stands for it.</summary>
    string EnvBlock(ConnectionParts parts, bool useReaderRole);

    /// <summary>A failure in plain words. Driver messages can name the host and user, so only the kind of failure is used.</summary>
    string Reason(Exception ex, string host, int port);
}

/// <summary>Advice that holds for every database reached over the network.</summary>
public static class ConnectionHints
{
    public static bool IsLocalHost(string host) =>
        host.Equals("localhost", StringComparison.OrdinalIgnoreCase) || host is "127.0.0.1" or "::1" or "0.0.0.0";

    public const string LocalHostNote =
        "Inside Docker, \"localhost\" is the container itself, not your computer. Use host.docker.internal (and the port the database publishes) as TARGET_DB_HOST.";
}
