namespace OpsPilotAI.Features.Query.Models;

/// <summary>
/// A progress notification emitted while a question moves through the pipeline, so a chat
/// client can show what is happening during the (possibly slow) LLM call.
/// </summary>
/// <param name="Stage">Name of a <see cref="Common.Exceptions.PipelineStage"/>.</param>
/// <param name="Message">Short, user-facing description of the step that just started.</param>
public sealed record QueryProgress(string Stage, string Message);
