namespace OpsPilotAI.Features.Setup;

/// <summary>Looks at a database from the gateway's side. An interface so the checklist can be tested without one.</summary>
public interface IDatabaseInspector
{
    /// <summary>The database the gateway is configured with.</summary>
    Task<DatabaseInspection> InspectConfiguredAsync(CancellationToken cancellationToken);

    /// <summary>A database the operator pasted a connection for. Nothing is stored; the connection is closed afterwards.</summary>
    Task<DatabaseInspection> TestAsync(ConnectionParts parts, string schema, CancellationToken cancellationToken);
}
