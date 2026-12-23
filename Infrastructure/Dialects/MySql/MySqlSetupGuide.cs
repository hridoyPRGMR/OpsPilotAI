using MySqlConnector;
using OpsPilotAI.Features.Setup;

namespace OpsPilotAI.Infrastructure.Dialects.MySql;

/// <summary>
/// MySQL's side of the setup assistant: reading a pasted connection string, the SQL for a read-only login, the lines for
/// <c>.env</c>, and plain-words reasons for a failed connection. Only host, port, database, user, password and SSL mode are
/// ever taken from what the operator pastes, so no other connection keyword (a certificate path, LOAD DATA LOCAL INFILE,
/// multiple statements) can be smuggled into the test.
/// </summary>
public sealed class MySqlSetupGuide : ISetupGuide
{
    public string ReaderRole => "opspilot_reader";

    public bool HasLogins => true;

    /// <summary>In MySQL a schema and a database are the same thing.</summary>
    public string DefaultSchema(ConnectionParts? parts) => parts?.Database ?? "";

    public string Connected(DatabaseInspection db) => $"Connected to \"{db.Database}\" as \"{db.User}\".";

    public string ConnectFix =>
        "MySQL is set up with DB_DIALECT=mysql, DATABASE_URL (for the AI engine) and GATEWAY_DB_CONNECTION (for the app) in .env; TARGET_DB_* is not used for MySQL. "
        + "Check the host, port, database, user and password in both, then run: docker compose up -d. "
        + "A database on this computer is reached as host.docker.internal, not localhost.";

    public string EngineConnectFix =>
        "The engine reads DATABASE_URL (mysql://user:password@host:3306/database). Fix it in .env, make sure it names the same server as GATEWAY_DB_CONNECTION, and run: docker compose up -d.";

    public string NoTablesFix(string schema) =>
        "In MySQL the schema is the database named in DATABASE_URL; check that name, and ALLOWED_TABLES if you set it. The database user also needs SELECT on the tables.";

    public bool TryParse(string? input, out ConnectionParts parts, out string error)
    {
        parts = new("", 3306, "", "", "", "preferred");
        error = "";
        var text = (input ?? "").Trim();
        if (text.Length == 0) { error = "Paste a connection string first."; return false; }
        if (text.Length > 2000 || text.Contains('\n') || text.Contains('\r')) { error = "That does not look like a connection string."; return false; }

        var map = new Dictionary<string, string>(StringComparer.OrdinalIgnoreCase);
        if (text.StartsWith("mysql://", StringComparison.OrdinalIgnoreCase) || text.StartsWith("mariadb://", StringComparison.OrdinalIgnoreCase) ||
            text.StartsWith("mysql+aiomysql://", StringComparison.OrdinalIgnoreCase))
        {
            if (!Uri.TryCreate(text.Replace("mysql+aiomysql://", "mysql://", StringComparison.OrdinalIgnoreCase), UriKind.Absolute, out var uri)) { error = "That URL could not be read."; return false; }
            var user = uri.UserInfo.Split(':', 2);
            map["host"] = uri.Host;
            if (!uri.IsDefaultPort) map["port"] = uri.Port.ToString();
            map["database"] = Uri.UnescapeDataString(uri.AbsolutePath.TrimStart('/'));
            map["user"] = Uri.UnescapeDataString(user[0]);
            if (user.Length > 1) map["password"] = Uri.UnescapeDataString(user[1]);
            foreach (var pair in uri.Query.TrimStart('?').Split('&', StringSplitOptions.RemoveEmptyEntries))
            {
                var kv = pair.Split('=', 2);
                if (kv.Length == 2) map[Uri.UnescapeDataString(kv[0])] = Uri.UnescapeDataString(kv[1]);
            }
        }
        else
        {
            // "Server=a;Port=3306;Database=x;User ID=u;Password=p;SslMode=Required" (any keyword spelling Connector/NET knows).
            foreach (var segment in text.Split(';', StringSplitOptions.RemoveEmptyEntries))
            {
                var eq = segment.IndexOf('=');
                if (eq <= 0) continue;
                map[segment[..eq].Trim()] = segment[(eq + 1)..].Trim().Trim('\'', '"');
            }
        }

        string Get(params string[] names) => names.Select(n => map.GetValueOrDefault(n)).FirstOrDefault(v => !string.IsNullOrWhiteSpace(v)) ?? "";
        var host = Get("host", "server", "data source", "datasource", "address", "addr", "network address");
        var database = Get("database", "dbname", "initial catalog");
        var username = Get("user", "username", "user id", "userid", "uid", "user name");
        var password = Get("password", "pwd");
        var sslText = Get("sslmode", "ssl mode", "ssl", "ssl-mode");
        var portText = Get("port");

        if (host.Length == 0) { error = "The host is missing."; return false; }
        if (database.Length == 0) { error = "The database name is missing."; return false; }
        if (username.Length == 0) { error = "The user name is missing."; return false; }
        var port = 3306;
        if (portText.Length > 0 && (!int.TryParse(portText, out port) || port is < 1 or > 65535)) { error = "The port must be a number from 1 to 65535."; return false; }
        var ssl = sslText.Replace(" ", "").Replace("_", "").Replace("-", "").ToLowerInvariant() switch
        {
            "none" or "disabled" or "disable" or "false" or "0" => "none",
            "required" or "require" or "verifyca" or "verifyfull" or "verifyidentity" or "true" or "1" => "required",
            _ => "preferred",
        };

        parts = new ConnectionParts(host, port, database, username, password, ssl);
        return true;
    }

    /// <summary>A name safe to paste into SQL: always quoted, embedded backticks doubled.</summary>
    public static string QuoteIdent(string name) => "`" + name.Replace("`", "``") + "`";

    /// <summary>The statements that create a login which can only read. In MySQL the schema is the database, so it is ignored.</summary>
    public string ReadOnlyRoleSql(string database, string schema) => string.Join('\n',
        $"CREATE USER '{ReaderRole}'@'%' IDENTIFIED BY '<choose a password>';",
        $"GRANT SELECT ON {QuoteIdent(database)}.* TO '{ReaderRole}'@'%';");

    /// <summary>
    /// The <c>.env</c> lines for these parts. Compose cannot build MySQL's two connection strings from TARGET_DB_*, so both
    /// are written out. The password is never echoed back: a placeholder stands for it.
    /// </summary>
    public string EnvBlock(ConnectionParts p, bool useReaderRole)
    {
        // Inside Docker "localhost" is the container, so a database on this computer is reached as host.docker.internal.
        var host = ConnectionHints.IsLocalHost(p.Host) ? "host.docker.internal" : p.Host;
        var user = useReaderRole ? ReaderRole : p.Username;
        var password = useReaderRole ? "<the password you chose for " + ReaderRole + ">" : "<your password>";
        var urlSsl = p.SslMode switch { "none" => "", "required" => "?ssl=true", _ => "?ssl=preferred" };
        var gatewaySsl = p.SslMode switch { "none" => "None", "required" => "Required", _ => "Preferred" };
        return string.Join('\n',
            "DB_DIALECT=mysql",
            $"DATABASE_URL=mysql://{Uri.EscapeDataString(user)}:{password}@{host}:{p.Port}/{Uri.EscapeDataString(p.Database)}{urlSsl}",
            $"GATEWAY_DB_CONNECTION=Server={host};Port={p.Port};Database={p.Database};User ID={user};Password={password};SslMode={gatewaySsl}");
    }

    /// <summary>A reason in plain words. Driver messages can name the host and user, so only the kind of failure is used.</summary>
    public string Reason(Exception ex, string host, int port) => ex switch
    {
        MySqlException { Number: 1045 or 1698 } => "The database refused the user name or password.",
        MySqlException { Number: 1049 } => "The server answered, but it has no database with that name.",
        MySqlException { Number: 1044 or 1142 or 1143 } => "The user is not allowed to read what the check needs.",
        OperationCanceledException or TimeoutException => $"{host}:{port} did not answer within 5 seconds (wrong address, a firewall, or the server is down).",
        _ when HasSocketError(ex, System.Net.Sockets.SocketError.ConnectionRefused) => $"Nothing is listening on {host}:{port}. Check the port and that the server accepts network connections.",
        _ when HasSocketError(ex, System.Net.Sockets.SocketError.HostNotFound) || HasSocketError(ex, System.Net.Sockets.SocketError.TryAgain) => $"The host name \"{host}\" could not be found.",
        MySqlException m when m.Message.Contains("timeout", StringComparison.OrdinalIgnoreCase) || m.Message.Contains("timed out", StringComparison.OrdinalIgnoreCase)
            => $"{host}:{port} did not answer within 5 seconds (wrong address, a firewall, or the server is down).",
        _ when ex.ToString().Contains("SSL", StringComparison.OrdinalIgnoreCase) || ex.ToString().Contains("TLS", StringComparison.OrdinalIgnoreCase)
            => "The server and this app disagree about SSL. Try SslMode=Required, or SslMode=None for a local server.",
        MySqlException { Number: 1042 or 2003 } => $"Nothing is listening on {host}:{port}. Check the port and that the server accepts network connections.",
        _ => $"Could not connect ({ex.GetType().Name})."
    };

    private static bool HasSocketError(Exception ex, System.Net.Sockets.SocketError code)
    {
        for (var e = ex; e is not null; e = e.InnerException)
            if (e is System.Net.Sockets.SocketException s && s.SocketErrorCode == code) return true;
        return false;
    }
}
