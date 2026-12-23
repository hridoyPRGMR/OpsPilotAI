using System.Net;

namespace OpsPilotAI.Infrastructure.AiEngine;

/// <summary>
/// The AI engine refused an uploaded file because of the file or the request (not a readable CSV / Excel file, over the
/// size limit, a table with that name already exists, uploads switched off). The message is written for the uploader.
/// </summary>
public sealed class UploadRejectedException(HttpStatusCode status, string message) : Exception(message)
{
    public HttpStatusCode Status { get; } = status;
}
