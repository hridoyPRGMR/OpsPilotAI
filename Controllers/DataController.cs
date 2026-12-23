using Microsoft.AspNetCore.Http.Features;
using Microsoft.AspNetCore.Mvc;
using Microsoft.AspNetCore.RateLimiting;
using Microsoft.Extensions.Options;
using OpsPilotAI.Features.Setup;
using OpsPilotAI.Infrastructure.AiEngine;
using OpsPilotAI.Infrastructure.Security;

namespace OpsPilotAI.Controllers;

/// <summary>
/// Adding data. The gateway does not read the file: it checks who is asking and how big it is, then passes the bytes to
/// the AI engine, which parses it (CSV, .xlsx), picks column types and writes the tables. Nothing is kept here.
/// </summary>
[ApiController]
[Route("api/data")]
[EnableRateLimiting(RateLimitingOptions.ApiPolicy)]
public sealed class DataController(
    IClientProfileProvider profiles, IAiEngineClient engine, IOptions<UploadOptions> options, ILogger<DataController> logger)
    : ControllerBase
{
    [HttpPost("upload")]
    public async Task<IActionResult> Upload([FromQuery] string? filename, [FromQuery] bool replace, CancellationToken cancellationToken)
    {
        if (!profiles.For(User).IsUnrestricted)
            return StatusCode(StatusCodes.Status403Forbidden,
                new { error = "Adding data is limited to unrestricted API clients (no table list, CanViewPii)." });

        var name = Path.GetFileName(filename ?? "");
        if (name.Length == 0 || name.Length > 200)
            return BadRequest(new { error = "Say which file this is (?filename=orders.csv)." });

        var limit = options.Value.MaxMb * 1024L * 1024L;
        // Kestrel's own default (30 MB) would cut a bigger file off before it got here.
        if (HttpContext.Features.Get<IHttpMaxRequestBodySizeFeature>() is { IsReadOnly: false } feature)
            feature.MaxRequestBodySize = limit;
        if (Request.ContentLength > limit)
            return StatusCode(StatusCodes.Status413PayloadTooLarge, new { error = $"The file is larger than {options.Value.MaxMb} MB." });

        using var buffer = new MemoryStream();
        var chunk = new byte[81920];
        int read;
        while ((read = await Request.Body.ReadAsync(chunk, cancellationToken)) > 0)
        {
            if (buffer.Length + read > limit)
                return StatusCode(StatusCodes.Status413PayloadTooLarge, new { error = $"The file is larger than {options.Value.MaxMb} MB." });
            buffer.Write(chunk, 0, read);
        }
        if (buffer.Length == 0)
            return BadRequest(new { error = "The file is empty." });

        try
        {
            var result = await engine.ImportFileAsync(name, buffer.ToArray(), replace, cancellationToken);
            // Table names only: what is in the rows is never logged.
            logger.LogInformation("Data file uploaded: {Tables} table(s) from {Bytes} bytes", result.Tables.Count, buffer.Length);
            return Ok(result);
        }
        catch (UploadRejectedException ex)
        {
            return StatusCode((int)ex.Status, new { error = ex.Message });
        }
    }
}
