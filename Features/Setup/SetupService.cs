using OpsPilotAI.Infrastructure.AiEngine;

namespace OpsPilotAI.Features.Setup;

/// <summary>
/// The setup checklist and the connection test. It reports facts and says what to do about each problem; it never
/// changes configuration and never stores a credential, so an operator who pastes a password here only ever tests it.
/// </summary>
public sealed class SetupService(IDatabaseInspector inspector, ISetupGuide guide, IAiEngineClient engine)
{
    public async Task<SetupReport> StatusAsync(CancellationToken cancellationToken)
    {
        var checks = new List<SetupCheck>();
        var db = await inspector.InspectConfiguredAsync(cancellationToken);
        EngineSetupStatus? status = null;
        // If the engine does not answer, the checklist says only that: its own message can carry internal addresses.
        try { status = await engine.SetupStatusAsync(cancellationToken); }
        catch (Exception ex) when (ex is not OperationCanceledException) { }

        var schema = status?.SchemaName ?? guide.DefaultSchema(null);

        checks.Add(db.Reachable
            ? new("database", "The app can reach your database", "ok", guide.Connected(db))
            : new("database", "The app can reach your database", "fail", db.Error ?? "It could not connect.", guide.ConnectFix));

        if (db.Reachable && guide.HasLogins)
        {
            checks.Add(db.PrivilegeFindings.Count == 0
                ? new("privileges", "The database user can only read", "ok", $"\"{db.User}\" has no write or administrative rights.")
                : new("privileges", "The database user can only read", "warn",
                    $"\"{db.User}\" {string.Join("; ", db.PrivilegeFindings)}. Everything still works, because every query also runs in a read-only transaction, but a login that cannot write is the strongest safeguard.",
                    $"Run this once as an administrator, then put {guide.ReaderRole} in .env as QUERY_DB_USER and its password as QUERY_DB_PASSWORD (both services use it), and run: docker compose up -d.",
                    guide.ReadOnlyRoleSql(db.Database ?? "yourdb", schema)));
        }

        if (status is null)
        {
            checks.Add(new("engine", "The AI engine is running", "fail", "The AI engine did not answer.",
                "Look at its log: docker compose logs ai-engine. The usual causes are a wrong ENGINE_API_KEY or a service that is still starting."));
        }
        else
        {
            checks.Add(new("engine", "The AI engine is running", "ok", "It answers."));
            checks.Add(status.DatabaseOk
                ? new("engine-database", "The AI engine can read your database", "ok", $"It sees {status.TablesVisible} table(s) in schema \"{status.SchemaName}\".")
                : new("engine-database", "The AI engine can read your database", "fail", status.DatabaseError ?? "It could not connect.",
                    guide.EngineConnectFix));

            if (status.DatabaseOk)
            {
                checks.Add(status.TablesVisible > 0
                    ? new("tables", "Tables the assistant may use", "ok", $"{status.TablesVisible} table(s) are visible.")
                    : status.AcceptsFiles
                        ? new("tables", "Your data", "fail", "No data yet.", "Add a CSV or Excel file with the box above. Each file becomes a table (an Excel sheet becomes one each).")
                        : new("tables", "Tables the assistant may use", "fail", $"No table is visible in schema \"{status.SchemaName}\".",
                            guide.NoTablesFix(status.SchemaName)));
                checks.Add(status.TablesIndexed == 0
                    ? new("index", "The assistant has read your schema", "warn", "Not yet. The first question builds it (one embedding per table, a few seconds).")
                    : status.TablesIndexed < status.TablesVisible
                        ? new("index", "The assistant has read your schema", "warn", $"{status.TablesIndexed} of {status.TablesVisible} tables are indexed.", "Rebuild it: POST /diagnostics/populate-vector-db.")
                        : new("index", "The assistant has read your schema", "ok", $"{status.TablesIndexed} table(s) indexed."));
            }

            checks.Add(new("models", "Language and embedding models", "ok",
                $"Answers: {status.LlmModel}{(status.FallbackModel is { Length: > 0 } f ? $" (fallback {f})" : "")}. Embeddings: {status.EmbeddingModel} ({status.EmbeddingDimensions} dimensions). Not called by this check, so no quota is used."));
            checks.Add(new("learning", "What it has learned from you", "ok",
                $"{status.LearnedExamples} verified question(s), {status.LearnedTerms} definition(s)."));
        }

        return new SetupReport(checks.All(c => c.State != "fail"), checks, status?.AcceptsFiles ?? false, status?.Dialect ?? "postgresql");
    }

    public async Task<(bool Ok, string? Error, ConnectionTestResult? Result)> TestConnectionAsync(
        ConnectionTestRequest request, CancellationToken cancellationToken)
    {
        if (!guide.TryParse(request.Connection, out var parts, out var error))
            return (false, error, null);
        var schema = string.IsNullOrWhiteSpace(request.Schema) ? guide.DefaultSchema(parts) : request.Schema.Trim();
        var inspection = await inspector.TestAsync(parts, schema, cancellationToken);

        var notes = new List<string>();
        if (ConnectionHints.IsLocalHost(parts.Host)) notes.Add(ConnectionHints.LocalHostNote);
        var needsReader = inspection.Reachable && inspection.PrivilegeFindings.Count > 0;
        if (inspection.Reachable && inspection.Tables == 0) notes.Add($"The database is reachable but schema \"{schema}\" has no tables the user can see.");

        var result = new ConnectionTestResult(
            inspection.Reachable, inspection.Error, inspection.ServerVersion, inspection.User, inspection.Tables,
            inspection.PrivilegeFindings, notes,
            needsReader ? guide.ReadOnlyRoleSql(parts.Database, schema) : null,
            guide.EnvBlock(parts, needsReader));
        return (true, null, result);
    }
}
