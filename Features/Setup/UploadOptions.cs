namespace OpsPilotAI.Features.Setup;

/// <summary>Settings for adding data by upload.</summary>
public sealed class UploadOptions
{
    public const string SectionName = "Upload";

    /// <summary>The largest file taken, in megabytes. Keep it equal to the engine's FILE_IMPORT_MAX_MB.</summary>
    [System.ComponentModel.DataAnnotations.Range(1, 500)]
    public int MaxMb { get; init; } = 50;
}
