using Microsoft.Data.SqlClient;
using OpsPilotAI.Features.Setup;

namespace OpsPilotAI.Infrastructure.Dialects.SqlServer;

/// <summary>
/// SQL Server's side of the setup assistant: reading a pasted connection string, the SQL for a read-only login, the lines for
/// <c>.env</c>, and plain-words reasons for a failed connection. Only host, port, database, user, password and the encryption
/// setting are ever taken from what the operator pastes, so no other connection keyword (an attached database file,
/// a failover partner, a certificate path) can be smuggled into the test.
///
/// SslMode here is one of <c>required</c> (encrypted, the certificate must be trusted), <c>trust</c> (encrypted, any
/// certificate: a test server with a self-signed one) and <c>none</c>.
/// </summary>
public sealed class SqlServerSetupGuide : ISetupGuide
{
    public string ReaderRole => "opspilot_reader";

    public bool HasLogins => true;

    /// <summary>Unless DB_SCHEMA says otherwise, tables live in dbo.</summary>
    public string DefaultSchema(ConnectionParts? parts) => "dbo";

    public string Connected(DatabaseInspection db) => $"Connected to \"{db.Database}\" as \"{db.User}\".";

    public string ConnectFix =>
        "SQL Server is set up with DB_DIALECT=sqlserver, DATABASE_URL (for the AI engine) and GATEWAY_DB_CONNECTION (for the app) in .env; TARGET_DB_* is not used for SQL Server. "
        + "Check the host, port, database, user and password in both, then run: docker compose up -d. "
        + "A database on this computer is reached as host.docker.internal, not localhost.";

    public string EngineConnectFix =>
        "The engine reads DATABASE_URL (mssql://user:password@host:1433/database). Fix it in .env, make sure it names the same server as GATEWAY_DB_CONNECTION, and run: docker compose up -d.";

    public string NoTablesFix(string schema) =>
        "Check DB_SCHEMA (tables are looked for in the dbo schema unless it says otherwise), and ALLOWED_TABLES if you set it. The database user also needs SELECT on the tables.";

    public bool TryParse(string? input, out ConnectionParts parts, out string error)
    {
        parts = new("", 1433, "", "", "", "required");
        error = "";
        var text = (input ?? "").Trim();
        if (text.Length == 0) { error = "Paste a connection string first."; return false; }
        if (text.Length > 2000 || text.Contains('\n') || text.Contains('\r')) { error = "That does not look like a connection string."; return false; }

        var map = new Dictionary<string, string>(StringComparer.OrdinalIgnoreCase);
        if (text.StartsWith("mssql://", StringComparison.OrdinalIgnoreCase) || text.StartsWith("sqlserver://", StringComparison.OrdinalIgnoreCase) ||
            text.StartsWith("mssql+pymssql://", StringComparison.OrdinalIgnoreCase))
        {
            var normalised = "mssql://" + text[(text.IndexOf("://", StringComparison.Ordinal) + 3)..];
            if (!Uri.TryCreate(normalised, UriKind.Absolute, out var uri)) { error = "That URL could not be read."; return false; }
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
            // "Server=host,1433;Database=x;User Id=u;Password=p;Encrypt=True" (any keyword spelling SqlClient knows).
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
        var portText = Get("port");

        if (host.StartsWith("tcp:", StringComparison.OrdinalIgnoreCase)) host = host[4..];
        // "host,1433" (SQL Server's own spelling) or "host:1433".
        var separator = host.LastIndexOf(',');
        if (separator < 0 && host.Count(c => c == ':') == 1) separator = host.LastIndexOf(':');
        if (separator > 0)
        {
            portText = host[(separator + 1)..];
            host = host[..separator];
        }
        host = host.Trim();

        if (host.Length == 0) { error = "The host is missing."; return false; }
        if (host.Contains('\\')) { error = "A named instance (host\\instance) is not supported here: give the host and the port the instance listens on (host,port)."; return false; }
        if (database.Length == 0) { error = "The database name is missing."; return false; }
        if (username.Length == 0) { error = "The user name is missing (Windows authentication is not supported; use a SQL login)."; return false; }
        var port = 1433;
        if (portText.Length > 0 && (!int.TryParse(portText, out port) || port is < 1 or > 65535)) { error = "The port must be a number from 1 to 65535."; return false; }

        parts = new ConnectionParts(host, port, database, username, password, SslMode(map));
        return true;
    }

    /// <summary>Encrypt / TrustServerCertificate (or the URL's ssl / encrypt / trust options) → required, trust or none.
    /// Encryption is on unless it is switched off, which is SqlClient's own default.</summary>
    private static string SslMode(Dictionary<string, string> map)
    {
        static bool? Flag(string? value) => value?.Trim().ToLowerInvariant() switch
        {
            "true" or "yes" or "1" or "mandatory" or "strict" or "required" or "require" => true,
            "false" or "no" or "0" or "optional" or "none" or "disable" or "disabled" => false,
            _ => null,
        };
        var encrypt = Flag(map.GetValueOrDefault("encrypt")) ?? Flag(map.GetValueOrDefault("ssl")) ?? Flag(map.GetValueOrDefault("sslmode")) ?? true;
        var trust = Flag(map.GetValueOrDefault("trustservercertificate")) ?? Flag(map.GetValueOrDefault("trust server certificate"))
                    ?? Flag(map.GetValueOrDefault("trust_server_certificate")) ?? false;
        return !encrypt ? "none" : trust ? "trust" : "required";
    }

    /// <summary>A name safe to paste into SQL: always bracketed, an embedded ] doubled.</summary>
    public static string QuoteIdent(string name) => "[" + name.Replace("]", "]]") + "]";

    /// <summary>The statements that create a login which can only read.</summary>
    public string ReadOnlyRoleSql(string database, string schema) => string.Join('\n',
        $"CREATE LOGIN {ReaderRole} WITH PASSWORD = '<choose a password>';",
        $"USE {QuoteIdent(database)};",
        $"CREATE USER {ReaderRole} FOR LOGIN {ReaderRole};",
        $"ALTER ROLE db_datareader ADD MEMBER {ReaderRole};",
        $"-- optional: lets the app show how a query would run (estimates only, no data)",
        $"GRANT SHOWPLAN TO {ReaderRole};");

    /// <summary>
    /// The <c>.env</c> lines for these parts. Compose cannot build SQL Server's two connection strings from TARGET_DB_*, so both
    /// are written out. The password is never echoed back: a placeholder stands for it.
    /// </summary>
    public string EnvBlock(ConnectionParts p, bool useReaderRole)
    {
        // Inside Docker "localhost" is the container, so a database on this computer is reached as host.docker.internal.
        var host = ConnectionHints.IsLocalHost(p.Host) ? "host.docker.internal" : p.Host;
        var user = useReaderRole ? ReaderRole : p.Username;
        var password = useReaderRole ? "<the password you chose for " + ReaderRole + ">" : "<your password>";
        var urlSsl = p.SslMode == "none" ? "" : "?encrypt=true";
        var gatewaySsl = p.SslMode switch
        {
            "none" => "Encrypt=False",
            "trust" => "Encrypt=True;TrustServerCertificate=True",
            _ => "Encrypt=True",
        };
        return string.Join('\n',
            "DB_DIALECT=sqlserver",
            $"DATABASE_URL=mssql://{Uri.EscapeDataString(user)}:{password}@{host}:{p.Port}/{Uri.EscapeDataString(p.Database)}{urlSsl}",
            $"GATEWAY_DB_CONNECTION=Server={host},{p.Port};Database={p.Database};User Id={user};Password={password};{gatewaySsl}");
    }

    /// <summary>A reason in plain words. Driver messages can name the host and user, so only the kind of failure is used.</summary>
    public string Reason(Exception ex, string host, int port) => ex switch
    {
        SqlException { Number: 18456 } => "The database refused the user name or password.",
        SqlException { Number: 4060 } => "The server answered, but this user cannot open that database (it does not exist, or the user has no access).",
        SqlException { Number: 229 or 230 or 297 or 300 } => "The user is not allowed to read what the check needs.",
        OperationCanceledException or TimeoutException => $"{host}:{port} did not answer within 5 seconds (wrong address, a firewall, or the server is down).",
        _ when HasSocketError(ex, System.Net.Sockets.SocketError.ConnectionRefused) => $"Nothing is listening on {host}:{port}. Check the port and that the server accepts TCP connections.",
        _ when HasSocketError(ex, System.Net.Sockets.SocketError.HostNotFound) || HasSocketError(ex, System.Net.Sockets.SocketError.TryAgain) => $"The host name \"{host}\" could not be found.",
        SqlException { Number: -2 } => $"{host}:{port} did not answer within 5 seconds (wrong address, a firewall, or the server is down).",
        _ when ex.ToString().Contains("certificate", StringComparison.OrdinalIgnoreCase) || ex.ToString().Contains("SSL", StringComparison.OrdinalIgnoreCase) || ex.ToString().Contains("TLS", StringComparison.OrdinalIgnoreCase)
            => "The server and this app disagree about encryption. For a test server with its own certificate use Encrypt=True;TrustServerCertificate=True; for a plain local one Encrypt=False.",
        SqlException { Number: 53 or 40 or 10060 or 10061 or 11001 } => $"Nothing answered on {host}:{port}. Check the host, the port and that the server accepts TCP connections.",
        _ => $"Could not connect ({ex.GetType().Name})."
    };

    private static bool HasSocketError(Exception ex, System.Net.Sockets.SocketError code)
    {
        for (var e = ex; e is not null; e = e.InnerException)
            if (e is System.Net.Sockets.SocketException s && s.SocketErrorCode == code) return true;
        return false;
    }
}
