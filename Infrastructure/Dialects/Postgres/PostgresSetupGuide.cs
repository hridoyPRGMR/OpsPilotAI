using OpsPilotAI.Features.Setup;

namespace OpsPilotAI.Infrastructure.Dialects.Postgres;

/// <summary>
/// PostgreSQL's side of the setup assistant, everything it says that does not need a database: reading a connection string in any of the usual
/// shapes, the SQL for a read-only login, the lines for <c>.env</c>, and plain-words reasons for a failed connection.
/// Only host, port, database, user, password and SSL mode are ever taken from what the operator pastes, so no other
/// connection keyword (a certificate path, a password file) can be smuggled into the test.
/// </summary>
public sealed class PostgresSetupGuide : ISetupGuide
{
    public string ReaderRole => "opspilot_reader";

    public bool HasLogins => true;

    public string DefaultSchema(ConnectionParts? parts) => "public";

    public string Connected(DatabaseInspection db) => $"Connected to \"{db.Database}\" as \"{db.User}\".";

    public string ConnectFix =>
        "Check TARGET_DB_HOST, TARGET_DB_PORT, TARGET_DB_NAME, TARGET_DB_USER and TARGET_DB_PASSWORD in .env, then run: docker compose up -d. "
        + "A database on this computer is reached as host.docker.internal, not localhost.";

    public string EngineConnectFix => "The engine reads the same TARGET_DB_* settings. Fix them in .env and run: docker compose up -d.";

    public string NoTablesFix(string schema) =>
        "Check TARGET_DB_SCHEMA, and ALLOWED_TABLES if you set it. The database user also needs SELECT on the tables.";

    public bool TryParse(string? input, out ConnectionParts parts, out string error)
    {
        parts = new("", 5432, "", "", "", "prefer");
        error = "";
        var text = (input ?? "").Trim();
        if (text.Length == 0) { error = "Paste a connection string first."; return false; }
        if (text.Length > 2000 || text.Contains('\n') || text.Contains('\r')) { error = "That does not look like a connection string."; return false; }

        var map = new Dictionary<string, string>(StringComparer.OrdinalIgnoreCase);
        if (text.StartsWith("postgres://", StringComparison.OrdinalIgnoreCase) || text.StartsWith("postgresql://", StringComparison.OrdinalIgnoreCase))
        {
            if (!Uri.TryCreate(text, UriKind.Absolute, out var uri)) { error = "That URL could not be read."; return false; }
            var user = uri.UserInfo.Split(':', 2);
            map["host"] = uri.Host;
            if (!uri.IsDefaultPort) map["port"] = uri.Port.ToString();
            map["database"] = Uri.UnescapeDataString(uri.AbsolutePath.TrimStart('/'));
            map["username"] = Uri.UnescapeDataString(user[0]);
            if (user.Length > 1) map["password"] = Uri.UnescapeDataString(user[1]);
            foreach (var pair in uri.Query.TrimStart('?').Split('&', StringSplitOptions.RemoveEmptyEntries))
            {
                var kv = pair.Split('=', 2);
                if (kv.Length == 2) map[Uri.UnescapeDataString(kv[0])] = Uri.UnescapeDataString(kv[1]);
            }
        }
        else
        {
            // "Host=a;Port=5432;..." (Npgsql) or "host=a port=5432 dbname=x" (libpq, values may be 'quoted').
            foreach (var (key, value) in Pairs(text)) map[key] = value;
        }

        string Get(params string[] names) => names.Select(n => map.GetValueOrDefault(n)).FirstOrDefault(v => !string.IsNullOrWhiteSpace(v)) ?? "";
        var host = Get("host", "server");
        var database = Get("database", "dbname", "initial catalog");
        var username = Get("username", "user", "user id", "uid");
        var password = Get("password", "pwd");
        var sslText = Get("sslmode", "ssl mode");
        var portText = Get("port");

        if (host.Length == 0) { error = "The host is missing."; return false; }
        if (database.Length == 0) { error = "The database name is missing."; return false; }
        if (username.Length == 0) { error = "The user name is missing."; return false; }
        var port = 5432;
        if (portText.Length > 0 && (!int.TryParse(portText, out port) || port is < 1 or > 65535)) { error = "The port must be a number from 1 to 65535."; return false; }
        var ssl = sslText.Replace(" ", "").ToLowerInvariant() switch
        {
            "" => "prefer",
            "disable" or "allow" or "prefer" or "require" => sslText.Replace(" ", "").ToLowerInvariant(),
            _ => "prefer"
        };

        parts = new ConnectionParts(host, port, database, username, password, ssl);
        return true;
    }

    private static IEnumerable<(string Key, string Value)> Pairs(string text)
    {
        var separator = text.Contains(';') ? ';' : ' ';
        var i = 0;
        while (i < text.Length)
        {
            while (i < text.Length && (text[i] == separator || char.IsWhiteSpace(text[i]) && separator == ' ')) i++;
            var eq = text.IndexOf('=', i);
            if (eq < 0) yield break;
            var key = text[i..eq].Trim();
            i = eq + 1;
            string value;
            if (i < text.Length && (text[i] == '\'' || text[i] == '"'))
            {
                var quote = text[i++];
                var end = text.IndexOf(quote, i);
                if (end < 0) end = text.Length;
                value = text[i..end];
                i = Math.Min(end + 1, text.Length);
            }
            else
            {
                var end = separator == ';' ? text.IndexOf(';', i) : IndexOfWhitespace(text, i);
                if (end < 0) end = text.Length;
                value = text[i..end].Trim();
                i = end;
            }
            if (key.Length > 0) yield return (key, value);
        }
    }

    private static int IndexOfWhitespace(string text, int from)
    {
        for (var i = from; i < text.Length; i++) if (char.IsWhiteSpace(text[i])) return i;
        return -1;
    }

    /// <summary>A name safe to paste into SQL: always quoted, embedded quotes doubled.</summary>
    public static string QuoteIdent(string name) => "\"" + name.Replace("\"", "\"\"") + "\"";

    /// <summary>The statements that create a login which can only read, for this database and schema.</summary>
    public string ReadOnlyRoleSql(string database, string schema)
    {
        var db = QuoteIdent(database);
        var sch = QuoteIdent(schema);
        return string.Join('\n',
            $"CREATE ROLE {ReaderRole} LOGIN PASSWORD '<choose a password>' NOSUPERUSER NOCREATEDB NOCREATEROLE;",
            $"GRANT CONNECT ON DATABASE {db} TO {ReaderRole};",
            $"GRANT USAGE ON SCHEMA {sch} TO {ReaderRole};",
            $"GRANT SELECT ON ALL TABLES IN SCHEMA {sch} TO {ReaderRole};",
            $"ALTER DEFAULT PRIVILEGES IN SCHEMA {sch} GRANT SELECT ON TABLES TO {ReaderRole};");
    }

    /// <summary>The <c>.env</c> lines for these parts. The password is never echoed back: a placeholder stands for it.</summary>
    public string EnvBlock(ConnectionParts p, bool useReaderRole)
    {
        // Inside Docker "localhost" is the container, so a database on this computer is reached as host.docker.internal.
        var host = ConnectionHints.IsLocalHost(p.Host) ? "host.docker.internal" : p.Host;
        return string.Join('\n',
            $"TARGET_DB_HOST={host}",
            $"TARGET_DB_PORT={p.Port}",
            $"TARGET_DB_NAME={p.Database}",
            $"TARGET_DB_USER={(useReaderRole ? ReaderRole : p.Username)}",
            $"TARGET_DB_PASSWORD={(useReaderRole ? "<the password you chose for " + ReaderRole + ">" : "<your password>")}",
            $"TARGET_DB_SSLMODE={p.SslMode}");
    }

    /// <summary>A reason in plain words. Driver messages can name the host and user, so only the kind of failure is used.</summary>
    public string Reason(Exception ex, string host, int port) => ex switch
    {
        Npgsql.PostgresException { SqlState: "28P01" or "28000" } => "The database refused the user name or password.",
        Npgsql.PostgresException { SqlState: "3D000" } => "The server answered, but it has no database with that name.",
        Npgsql.PostgresException { SqlState: "42501" } => "The user is not allowed to read what the check needs.",
        OperationCanceledException or TimeoutException => $"{host}:{port} did not answer within 5 seconds (wrong address, a firewall, or the server is down).",
        _ when HasSocketError(ex, System.Net.Sockets.SocketError.ConnectionRefused) => $"Nothing is listening on {host}:{port}. Check the port and that the server accepts network connections.",
        _ when HasSocketError(ex, System.Net.Sockets.SocketError.HostNotFound) || HasSocketError(ex, System.Net.Sockets.SocketError.TryAgain) => $"The host name \"{host}\" could not be found.",
        _ when ex.ToString().Contains("SSL", StringComparison.OrdinalIgnoreCase) => "The server and this app disagree about SSL. Try sslmode=require, or sslmode=disable for a local server.",
        _ => $"Could not connect ({ex.GetType().Name})."
    };

    private static bool HasSocketError(Exception ex, System.Net.Sockets.SocketError code)
    {
        for (var e = ex; e is not null; e = e.InnerException)
            if (e is System.Net.Sockets.SocketException s && s.SocketErrorCode == code) return true;
        return false;
    }
}
