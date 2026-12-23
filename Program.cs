using System.Globalization;
using System.Threading.RateLimiting;
using Microsoft.AspNetCore.Authentication;
using Microsoft.AspNetCore.Authorization;
using Microsoft.Extensions.Diagnostics.HealthChecks;
using Microsoft.Extensions.Http.Resilience;
using OpsPilotAI.Features.Query.Models;
using OpsPilotAI.Features.Query.Services;
using OpsPilotAI.Infrastructure.AiEngine;
using OpsPilotAI.Infrastructure.Dialects;
using OpsPilotAI.Infrastructure.Middleware;
using OpsPilotAI.Infrastructure.Security;
using Scalar.AspNetCore;
using Polly.Timeout;
using Serilog;
using Serilog.Events;
using Serilog.Filters;
using Serilog.Formatting.Compact;

// ── Bootstrap Serilog from appsettings before the host starts ─────────────────
Log.Logger = new LoggerConfiguration()
    .WriteTo.Console()
    .CreateBootstrapLogger();

try
{
    Log.Information("Starting OpsPilotAI...");

    var builder = WebApplication.CreateBuilder(args);

    // ── Serilog ────────────────────────────────────────────────────────────────
    // Replace default Microsoft logger with Serilog for structured, correlated logging.
    // Configuration is read from appsettings.json "Serilog" section.
    // The audit trail (who asked what, which SQL ran) also goes to its own file, so it can be
    // kept and shipped separately from the application log.
    builder.Host.UseSerilog((ctx, cfg) =>
        cfg.ReadFrom.Configuration(ctx.Configuration)
            .WriteTo.Logger(audit => audit
                .Filter.ByIncludingOnly(Matching.FromSource(QueryAudit.Category))
                // JSON lines, so a question containing a newline cannot forge an audit entry.
                .WriteTo.File(
                    new CompactJsonFormatter(),
                    ctx.Configuration["Audit:Path"] ?? "logs/audit-.log",
                    rollingInterval: RollingInterval.Day,
                    retainedFileCountLimit: ctx.Configuration.GetValue("Audit:RetainedFiles", 90))));

    // ── Strongly-typed configuration with startup validation ───────────────────
    // .ValidateDataAnnotations() + .ValidateOnStart() surfaces misconfiguration
    // immediately at startup, not at first request (fail-fast).
    builder.Services
        .AddOptions<AiEngineOptions>()
        .BindConfiguration(AiEngineOptions.SectionName)
        .ValidateDataAnnotations()
        .ValidateOnStart();

    builder.Services
        .AddOptions<ApiKeyAuthOptions>()
        .BindConfiguration(ApiKeyAuthOptions.SectionName)
        .ValidateDataAnnotations()
        .Validate(o => o.Validate() is null, "Authentication:ApiKeys is invalid.")
        .ValidateOnStart();

    builder.Services
        .AddOptions<SecurityOptions>()
        .BindConfiguration(SecurityOptions.SectionName)
        .ValidateOnStart();

    builder.Services
        .AddOptions<RateLimitingOptions>()
        .BindConfiguration(RateLimitingOptions.SectionName)
        .ValidateDataAnnotations()
        .ValidateOnStart();

    builder.Services
        .AddOptions<QueryExecutionOptions>()
        .BindConfiguration(QueryExecutionOptions.SectionName)
        .ValidateDataAnnotations()
        .ValidateOnStart();

    // ── Database (read-only query execution only) ──────────────────────────────
    var connectionString = builder.Configuration.GetConnectionString("DefaultConnection")
        ?? throw new InvalidOperationException(
            "Connection string 'DefaultConnection' is not configured.");

    // Which database it is decides the connection, the SQL check, the executor, the privilege probe and the setup
    // words; everything below talks to their interfaces only. See IDatabaseDialect.
    var dialect = DatabaseDialects.Create(builder.Configuration["Database:Dialect"]);
    dialect.AddServices(builder.Services, connectionString);
    Log.Information("Database dialect: {Dialect}", dialect.DisplayName);

    builder.Services.AddOptions<OpsPilotAI.Features.Setup.UploadOptions>()
        .BindConfiguration(OpsPilotAI.Features.Setup.UploadOptions.SectionName)
        .ValidateDataAnnotations()
        .ValidateOnStart();

    // The setup assistant (operators only): a checklist and a connection test; it stores nothing.
    builder.Services.AddScoped<OpsPilotAI.Features.Setup.SetupService>();
    builder.Services.AddHostedService<DbPrivilegeStartupCheck>();

    // ── AI engine (Python microservice: schema retrieval + LLM orchestration) ──
    builder.Services
        .AddHttpClient<IAiEngineClient, AiEngineClient>((sp, client) =>
        {
            var opts = sp.GetRequiredService<IOptions<AiEngineOptions>>().Value;
            client.BaseAddress = new Uri(opts.BaseUrl.TrimEnd('/') + "/");
            client.DefaultRequestHeaders.Add(AiEngineClient.EngineKeyHeader, opts.ApiKey);
            // Timeouts are owned by the resilience pipeline below. HttpClient.Timeout would
            // otherwise cap the *total* across retries and cut them off.
            client.Timeout = Timeout.InfiniteTimeSpan;
        })
        .AddStandardResilienceHandler();

    builder.Services.AddOptions<HttpStandardResilienceOptions>($"{nameof(IAiEngineClient)}-standard")
        .Configure<IOptions<AiEngineOptions>>((opts, engineOptions) =>
        {
            var engine  = engineOptions.Value;
            var attempt = TimeSpan.FromSeconds(engine.TimeoutSeconds);

            opts.Retry.MaxRetryAttempts = Math.Max(engine.MaxRetryAttempts, 1);
            // Retry only when the engine could not be reached at all (connection refused, attempt
            // timed out). An HTTP error *response* means the engine answered; for an overloaded
            // model it has already retried or failed over, and repeating the whole call would only
            // double the time the user waits.
            opts.Retry.ShouldHandle = args => ValueTask.FromResult(
                engine.MaxRetryAttempts > 0 &&
                args.Outcome.Exception is HttpRequestException or TimeoutRejectedException);
            opts.AttemptTimeout.Timeout      = attempt;
            opts.TotalRequestTimeout.Timeout = attempt * (engine.MaxRetryAttempts + 1) + TimeSpan.FromSeconds(30);
            // The circuit breaker sampling window must be at least twice the attempt timeout.
            opts.CircuitBreaker.SamplingDuration = attempt * 2;
        });

    // Short-timeout client used only by the health check.
    builder.Services.AddHttpClient(AiEngineHealthCheck.ClientName, (sp, client) =>
    {
        var opts = sp.GetRequiredService<IOptions<AiEngineOptions>>().Value;
        client.BaseAddress = new Uri(opts.BaseUrl.TrimEnd('/') + "/");
        client.Timeout = TimeSpan.FromSeconds(5);
    });

    // ── Health checks ──────────────────────────────────────────────────────────
    // /healthz — used by load balancers, Docker, Kubernetes probes.
    // An unreachable AI engine reports Degraded (still HTTP 200) rather than taking the gateway down.
    dialect.AddConnectionHealthCheck(builder.Services.AddHealthChecks(), connectionString)
        .AddCheck<AiEngineHealthCheck>("ai-engine", failureStatus: HealthStatus.Degraded, tags: ["ai", "ready"])
        .AddCheck<DbPrivilegeHealthCheck>("db-privileges", failureStatus: HealthStatus.Degraded, tags: ["security"]);

    // ── Authentication / authorization ─────────────────────────────────────────
    // Every endpoint requires a valid X-Api-Key unless it opts out with AllowAnonymous.
    builder.Services
        .AddAuthentication(ApiKeyAuthenticationHandler.SchemeName)
        .AddScheme<AuthenticationSchemeOptions, ApiKeyAuthenticationHandler>(
            ApiKeyAuthenticationHandler.SchemeName, _ => { });

    builder.Services.AddAuthorizationBuilder()
        .SetFallbackPolicy(new AuthorizationPolicyBuilder()
            .AddAuthenticationSchemes(ApiKeyAuthenticationHandler.SchemeName)
            .RequireAuthenticatedUser()
            .Build());

    // ── Rate limiting ──────────────────────────────────────────────────────────
    // Partitioned per API client (per IP for unauthenticated callers).
    builder.Services.AddRateLimiter(limiter =>
    {
        limiter.RejectionStatusCode = StatusCodes.Status429TooManyRequests;
        limiter.OnRejected = async (ctx, cancellationToken) =>
        {
            if (ctx.Lease.TryGetMetadata(MetadataName.RetryAfter, out var retryAfter))
                ctx.HttpContext.Response.Headers.RetryAfter =
                    ((int)Math.Ceiling(retryAfter.TotalSeconds)).ToString(CultureInfo.InvariantCulture);

            await ctx.HttpContext.Response.WriteAsJsonAsync(new
            {
                statusCode = StatusCodes.Status429TooManyRequests,
                message = "Rate limit exceeded. Retry later."
            }, cancellationToken);
        };

        limiter.AddPolicy(RateLimitingOptions.ApiPolicy, ctx =>
        {
            var opts = ctx.RequestServices.GetRequiredService<IOptions<RateLimitingOptions>>().Value;
            return FixedWindow(PartitionKey(ctx), opts.ApiPermitLimit, opts.ApiWindowSeconds);
        });

        limiter.AddPolicy(RateLimitingOptions.AiPolicy, ctx =>
        {
            var opts = ctx.RequestServices.GetRequiredService<IOptions<RateLimitingOptions>>().Value;
            return FixedWindow(PartitionKey(ctx), opts.AiPermitLimit, opts.AiWindowSeconds);
        });

        static string PartitionKey(HttpContext ctx) =>
            ctx.User.Identity is { IsAuthenticated: true, Name: { } client }
                ? $"client:{client}"
                : $"ip:{ctx.Connection.RemoteIpAddress}";

        static RateLimitPartition<string> FixedWindow(string key, int permits, int windowSeconds) =>
            RateLimitPartition.GetFixedWindowLimiter(key, _ => new FixedWindowRateLimiterOptions
            {
                PermitLimit = permits,
                Window      = TimeSpan.FromSeconds(windowSeconds),
                QueueLimit  = 0
            });
    });

    // ── Query feature ──────────────────────────────────────────────────────────
    builder.Services.AddScoped<IQueryOrchestrationService, QueryOrchestrationService>();

    // Who the caller is allowed to be (tables, PII, DB role), PII masking, and the audit trail.
    builder.Services.AddSingleton<IClientProfileProvider, ClientProfileProvider>();
    builder.Services.AddSingleton<IResultMasker>(sp =>
        new ResultMasker(sp.GetRequiredService<IOptions<SecurityOptions>>()));
    builder.Services.AddSingleton<IQueryAudit, QueryAudit>();
    builder.Services.Configure<OpsPilotAI.Features.Feedback.FeedbackOptions>(builder.Configuration.GetSection(OpsPilotAI.Features.Feedback.FeedbackOptions.SectionName));
    builder.Services.AddSingleton<OpsPilotAI.Features.Feedback.IFeedbackStore, OpsPilotAI.Features.Feedback.JsonlFeedbackStore>();
    builder.Services.Configure<OpsPilotAI.Features.Library.LibraryOptions>(builder.Configuration.GetSection(OpsPilotAI.Features.Library.LibraryOptions.SectionName));
    builder.Services.AddSingleton<OpsPilotAI.Features.Library.ILibraryStore, OpsPilotAI.Features.Library.JsonLibraryStore>();

    // ── API / OpenAPI ──────────────────────────────────────────────────────────
    builder.Services.AddControllers();
    // Advertise the X-Api-Key scheme so Scalar shows an auth box and sends the key on every request.
    builder.Services.AddOpenApi(options => options.AddDocumentTransformer((document, _, _) =>
    {
        document.Components ??= new Microsoft.OpenApi.OpenApiComponents();
        document.Components.SecuritySchemes ??= new Dictionary<string, Microsoft.OpenApi.IOpenApiSecurityScheme>();
        document.Components.SecuritySchemes[ApiKeyAuthenticationHandler.SchemeName] = new Microsoft.OpenApi.OpenApiSecurityScheme
        {
            Type        = Microsoft.OpenApi.SecuritySchemeType.ApiKey,
            In          = Microsoft.OpenApi.ParameterLocation.Header,
            Name        = ApiKeyAuthenticationHandler.HeaderName,
            Description = "Your OPSPILOT_API_KEY.",
        };
        document.Security ??= [];
        document.Security.Add(new Microsoft.OpenApi.OpenApiSecurityRequirement
        {
            [new Microsoft.OpenApi.OpenApiSecuritySchemeReference(ApiKeyAuthenticationHandler.SchemeName, document)] = [],
        });
        return Task.CompletedTask;
    }));

    // ── Build ──────────────────────────────────────────────────────────────────
    var app = builder.Build();

    // GlobalExceptionHandlingMiddleware must be FIRST so it catches exceptions from
    // all subsequent middleware and handlers.
    app.UseMiddleware<GlobalExceptionHandlingMiddleware>();

    // Request logging via Serilog — logs method, path, status, elapsed time per request.
    app.UseSerilogRequestLogging(opts =>
    {
        // A client that disconnects mid-request (Stop in the chat, closed tab) is not a server error.
        opts.GetLevel = (ctx, _, ex) =>
            ex is OperationCanceledException && ctx.RequestAborted.IsCancellationRequested
                ? LogEventLevel.Information
                : ex is not null || ctx.Response.StatusCode > 499
                    ? LogEventLevel.Error
                    : LogEventLevel.Information;

        opts.EnrichDiagnosticContext = (diag, ctx) =>
        {
            diag.Set("RequestHost", ctx.Request.Host.Value ?? string.Empty);
            diag.Set("RequestScheme", ctx.Request.Scheme);
            diag.Set("ClientId", ctx.User.Identity?.Name ?? "anonymous");
        };
    });

    app.UseHttpsRedirection();

    // Chat UI (wwwroot/chat). Static files are served before authentication on purpose: the page
    // contains no secrets and no data. Every API call it makes still needs a valid X-Api-Key.
    // "/chat" -> "/chat/" is a middleware, not MapGet: endpoint routing treats "/chat/" as a match
    // for MapGet("/chat") and the static-file middleware skips any request that matched an endpoint,
    // which would redirect "/chat/" to itself forever instead of serving index.html.
    app.Use(async (context, next) =>
    {
        if (context.Request.Path == "/chat" || context.Request.Path == "/boards" || context.Request.Path == "/setup")
        {
            context.Response.Redirect(context.Request.Path + "/" + context.Request.QueryString);
            return;
        }
        await next();
    });
    app.UseDefaultFiles();
    app.UseStaticFiles();

    // Authentication first (identifies the client), then rate limiting (partitioned by that
    // client, so unauthenticated floods are limited per IP), then authorization.
    app.UseAuthentication();
    app.UseRateLimiter();
    app.UseAuthorization();

    // ── Health endpoints ───────────────────────────────────────────────────────
    app.MapHealthChecks("/healthz").AllowAnonymous();

    // ── OpenAPI + Scalar (development, or when OpenApi:Enabled=true, e.g. in Docker) ──
    if (app.Environment.IsDevelopment() || app.Configuration.GetValue<bool>("OpenApi:Enabled"))
    {
        app.MapOpenApi().AllowAnonymous();
        app.MapScalarApiReference().AllowAnonymous();
    }

    app.MapControllers();

    Log.Information("OpsPilotAI started successfully.");
    app.Run();
}
catch (Exception ex) when (ex is not HostAbortedException)
{
    Log.Fatal(ex, "OpsPilotAI failed to start.");
    return 1;
}
finally
{
    Log.CloseAndFlush();
}

return 0;

// Makes the entry point visible to the integration tests (WebApplicationFactory<Program>).
public partial class Program;
