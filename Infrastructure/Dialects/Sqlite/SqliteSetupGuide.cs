using Microsoft.Data.Sqlite;
using OpsPilotAI.Features.Setup;

namespace OpsPilotAI.Infrastructure.Dialects.Sqlite;

/// <summary>
/// SQLite's side of the setup assistant. A data file has no server, host or login, so most of what the assistant says
/// for a server database does not apply: there is no connection string to paste, no read-only role to create.
/// </summary>
public sealed class SqliteSetupGuide : ISetupGuide
{
    public string ReaderRole => "";

    public bool HasLogins => false;

    public string DefaultSchema(ConnectionParts? parts) => "main";

    public bool TryParse(string? input, out ConnectionParts parts, out string error)
    {
        parts = new("", 0, "", "", "", "");
        error = "This setup reads a data file, not a database server, so there is no connection to test. Add your data with the upload box instead.";
        return false;
    }

    public string ReadOnlyRoleSql(string database, string schema) => "";

    public string EnvBlock(ConnectionParts parts, bool useReaderRole) => "";

    public string Connected(DatabaseInspection db) => $"The data file \"{db.Database}\" opens, read-only.";

    public string ConnectFix =>
        "Add a CSV or Excel file with the upload box on this page. If you use your own SQLite file instead, check that it is mounted at the path in ConnectionStrings__DefaultConnection and that DATABASE_URL points at the same file.";

    public string EngineConnectFix =>
        "The AI engine reads the file named by DATABASE_URL. Check that it is the same file the app opens, then run: docker compose up -d.";

    public string NoTablesFix(string schema) =>
        "The file has no tables yet. Add a CSV or Excel file with the upload box on this page, or point DATABASE_URL at a SQLite file that has some.";

    public string Reason(Exception ex, string host, int port) => ex switch
    {
        SqliteException { SqliteErrorCode: 14 } => $"The file \"{host}\" could not be opened.",
        SqliteException { SqliteErrorCode: 26 } => $"\"{host}\" is not a SQLite database file.",
        SqliteException { SqliteErrorCode: 11 } => $"\"{host}\" is damaged.",
        _ => $"The file \"{host}\" could not be read ({ex.GetType().Name}).",
    };
}
