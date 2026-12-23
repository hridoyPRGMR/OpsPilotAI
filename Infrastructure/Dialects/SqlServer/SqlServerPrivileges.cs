using Microsoft.Data.SqlClient;
using OpsPilotAI.Infrastructure.Security;

namespace OpsPilotAI.Infrastructure.Dialects.SqlServer;

/// <summary>What the probe read about a login: the fixed server roles and database roles it is in, and what it may do.</summary>
public sealed record SqlServerPrivilegeFacts(
    IReadOnlySet<string> ServerRoles, IReadOnlySet<string> DatabaseRoles, IReadOnlySet<string> Permissions);

/// <summary>
/// Says what the gateway's SQL Server login can do beyond reading. A pure function over what the probe read, so it can be
/// tested without a server. SQL Server has no READ ONLY transaction, so this check matters more here than for other
/// databases: a login that can only read is the barrier that makes a write impossible.
/// </summary>
public static class SqlServerPrivilegeRules
{
    /// <summary>Server roles that are more than reading (sysadmin is reported on its own).</summary>
    public static readonly string[] ServerRoleNames =
        ["sysadmin", "securityadmin", "serveradmin", "setupadmin", "processadmin", "diskadmin", "dbcreator", "bulkadmin"];

    /// <summary>Fixed database roles that are more than db_datareader.</summary>
    public static readonly string[] DatabaseRoleNames =
        ["db_owner", "db_datawriter", "db_ddladmin", "db_securityadmin", "db_accessadmin", "db_backupoperator"];

    /// <summary>The permissions the probe asks about, as <c>HAS_PERMS_BY_NAME</c> names.</summary>
    public static readonly string[] DatabasePermissionNames = ["INSERT", "UPDATE", "DELETE", "EXECUTE", "ALTER", "CREATE TABLE", "CONTROL"];
    public static readonly string[] ServerPermissionNames = ["CONTROL SERVER", "VIEW SERVER STATE", "ADMINISTER BULK OPERATIONS", "ALTER ANY LOGIN"];

    public static IReadOnlyList<string> Findings(SqlServerPrivilegeFacts facts)
    {
        var findings = new List<string>();
        void Add(string text) { if (!findings.Contains(text)) findings.Add(text); }
        bool Server(string role) => facts.ServerRoles.Contains(role);
        bool Db(string role) => facts.DatabaseRoles.Contains(role);
        bool Can(string permission) => facts.Permissions.Contains(permission);

        var sysadmin = Server("sysadmin");
        if (sysadmin) Add("is a member of the sysadmin server role (administrator of the whole server)");
        foreach (var role in ServerRoleNames.Where(r => r != "sysadmin" && Server(r)))
            Add($"is a member of the {role} server role");
        if (Can("CONTROL SERVER") && !sysadmin) Add("has CONTROL SERVER (administrator of the whole server)");
        if (Can("ALTER ANY LOGIN") && !sysadmin) Add("can create and change logins (ALTER ANY LOGIN)");
        if (Can("VIEW SERVER STATE") && !sysadmin) Add("can see every session's queries and the server's state (VIEW SERVER STATE)");
        if (Can("ADMINISTER BULK OPERATIONS") && !sysadmin && !Server("bulkadmin")) Add("can load files into tables (ADMINISTER BULK OPERATIONS)");

        // A sysadmin or a database owner can do everything below by definition: one line says it, not seven.
        var owner = Db("db_owner");
        if (owner) Add("owns the database (db_owner)");
        if (sysadmin || owner) return findings;

        if (Db("db_datawriter") || Can("INSERT") || Can("UPDATE") || Can("DELETE"))
        {
            var granted = new[] { "INSERT", "UPDATE", "DELETE" }.Where(Can).ToList();
            Add(Db("db_datawriter")
                ? "can write to every table (db_datawriter)"
                : $"can change rows ({string.Join(", ", granted)})");
        }
        if (Db("db_ddladmin") || Can("ALTER") || Can("CREATE TABLE")) Add("can change the structure of the database (create, alter or drop objects)");
        if (Db("db_securityadmin")) Add("can grant database rights to others (db_securityadmin)");
        if (Db("db_accessadmin")) Add("can add users to the database (db_accessadmin)");
        if (Db("db_backupoperator")) Add("can back up the database (db_backupoperator)");
        if (Can("EXECUTE")) Add("can run stored procedures (EXECUTE)");
        if (Can("CONTROL")) Add("has CONTROL on the database");
        return findings;
    }

    public const string RemedyText =
        "SQL Server has no read-only transaction, so a login that can only read is what makes a write impossible. Create one and connect as it, e.g.:  " +
        "CREATE LOGIN opspilot_reader WITH PASSWORD = '...';  USE [yourdb];  CREATE USER opspilot_reader FOR LOGIN opspilot_reader;  " +
        "ALTER ROLE db_datareader ADD MEMBER opspilot_reader;  " +
        "then set DB_DIALECT=sqlserver and put the same login in DATABASE_URL and GATEWAY_DB_CONNECTION " +
        "(the gateway and the AI engine both use it: neither writes to your database). " +
        "The setup page of the chat (/chat, Setup) shows these statements for your database.";
}

public sealed class SqlServerPrivilegeProbe(SqlServerConnections connections) : IPrivilegeProbe
{
    public string Remedy => SqlServerPrivilegeRules.RemedyText;

    public Task<PrivilegeReport> ReadAsync(CancellationToken cancellationToken) => ReadAsync(connections, cancellationToken);

    public static async Task<PrivilegeReport> ReadAsync(SqlServerConnections connections, CancellationToken cancellationToken)
    {
        await using var connection = connections.Create();
        await connection.OpenAsync(cancellationToken);
        return await ReadAsync(connection, cancellationToken);
    }

    public static async Task<PrivilegeReport> ReadAsync(SqlConnection connection, CancellationToken cancellationToken)
    {
        // One row: every answer is a column, so it is one round trip. IS_SRVROLEMEMBER / IS_MEMBER / HAS_PERMS_BY_NAME
        // answer for the login that is connected, and need no right of their own.
        var columns = new List<string> { "SUSER_SNAME()" };
        columns.AddRange(SqlServerPrivilegeRules.ServerRoleNames.Select(r => $"IS_SRVROLEMEMBER('{r}')"));
        columns.AddRange(SqlServerPrivilegeRules.DatabaseRoleNames.Select(r => $"IS_MEMBER('{r}')"));
        columns.AddRange(SqlServerPrivilegeRules.DatabasePermissionNames.Select(p => $"HAS_PERMS_BY_NAME(DB_NAME(), 'DATABASE', '{p}')"));
        columns.AddRange(SqlServerPrivilegeRules.ServerPermissionNames.Select(p => $"HAS_PERMS_BY_NAME(NULL, NULL, '{p}')"));

        await using var command = connection.CreateCommand();
        command.CommandText = "SELECT " + string.Join(", ", columns);
        await using var reader = await command.ExecuteReaderAsync(cancellationToken);
        if (!await reader.ReadAsync(cancellationToken)) return new PrivilegeReport("", []);

        var user = reader.IsDBNull(0) ? "" : reader.GetString(0);
        var i = 1;
        HashSet<string> Take(string[] names)
        {
            var set = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
            foreach (var name in names)
            {
                if (!reader.IsDBNull(i) && Convert.ToInt32(reader.GetValue(i)) == 1) set.Add(name);
                i++;
            }
            return set;
        }
        var serverRoles = Take(SqlServerPrivilegeRules.ServerRoleNames);
        var databaseRoles = Take(SqlServerPrivilegeRules.DatabaseRoleNames);
        var permissions = Take(SqlServerPrivilegeRules.DatabasePermissionNames);
        permissions.UnionWith(Take(SqlServerPrivilegeRules.ServerPermissionNames));
        return new PrivilegeReport(user, SqlServerPrivilegeRules.Findings(new SqlServerPrivilegeFacts(serverRoles, databaseRoles, permissions)));
    }
}
