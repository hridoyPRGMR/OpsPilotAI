using System.Text.Json;
using Microsoft.Extensions.Options;

namespace OpsPilotAI.Features.Library;

public interface ILibraryStore
{
    Task<IReadOnlyList<SavedQuestion>> ListSavedAsync(string owner, CancellationToken ct = default);
    Task<SavedQuestion?> GetSavedAsync(string owner, string id, CancellationToken ct = default);
    Task AddSavedAsync(SavedQuestion item, CancellationToken ct = default);
    Task<bool> DeleteSavedAsync(string owner, string id, CancellationToken ct = default);

    Task<IReadOnlyList<Board>> ListBoardsAsync(string owner, CancellationToken ct = default);
    Task<Board?> GetBoardAsync(string owner, string id, CancellationToken ct = default);
    Task UpsertBoardAsync(Board board, CancellationToken ct = default);
    Task<bool> DeleteBoardAsync(string owner, string id, CancellationToken ct = default);
}

/// <summary>
/// Saved questions and boards in one JSON file, written atomically. Everything is scoped to the owning
/// client: another client's item behaves as if it did not exist. Fine for one gateway instance; a
/// multi-instance deployment would move this to a database.
/// </summary>
public sealed class JsonLibraryStore(IOptions<LibraryOptions> options) : ILibraryStore
{
    private static readonly JsonSerializerOptions Json = new(JsonSerializerDefaults.Web) { WriteIndented = true };
    private readonly SemaphoreSlim _gate = new(1, 1);
    private LibraryData? _data;

    private sealed class LibraryData
    {
        public List<SavedQuestion> Saved { get; set; } = [];
        public List<Board> Boards { get; set; } = [];
    }

    private string FilePath => Path.GetFullPath(options.Value.Path);

    private async Task<T> WithDataAsync<T>(Func<LibraryData, (T Result, bool Changed)> action, CancellationToken ct)
    {
        await _gate.WaitAsync(ct);
        try
        {
            _data ??= File.Exists(FilePath)
                ? JsonSerializer.Deserialize<LibraryData>(await File.ReadAllTextAsync(FilePath, ct), Json) ?? new LibraryData()
                : new LibraryData();
            var (result, changed) = action(_data);
            if (changed)
            {
                Directory.CreateDirectory(Path.GetDirectoryName(FilePath)!);
                var temp = FilePath + ".tmp";
                await File.WriteAllTextAsync(temp, JsonSerializer.Serialize(_data, Json), ct);
                File.Move(temp, FilePath, overwrite: true);
            }
            return result;
        }
        finally { _gate.Release(); }
    }

    private static bool Same(string a, string b) => string.Equals(a, b, StringComparison.OrdinalIgnoreCase);

    public Task<IReadOnlyList<SavedQuestion>> ListSavedAsync(string owner, CancellationToken ct = default) =>
        WithDataAsync<IReadOnlyList<SavedQuestion>>(d =>
            ([.. d.Saved.Where(s => Same(s.Owner, owner)).OrderByDescending(s => s.CreatedAt)], false), ct);

    public Task<SavedQuestion?> GetSavedAsync(string owner, string id, CancellationToken ct = default) =>
        WithDataAsync<SavedQuestion?>(d => (d.Saved.FirstOrDefault(s => s.Id == id && Same(s.Owner, owner)), false), ct);

    public Task AddSavedAsync(SavedQuestion item, CancellationToken ct = default) =>
        WithDataAsync(d => { d.Saved.Add(item); return (true, true); }, ct);

    public Task<bool> DeleteSavedAsync(string owner, string id, CancellationToken ct = default) =>
        WithDataAsync(d =>
        {
            var removed = d.Saved.RemoveAll(s => s.Id == id && Same(s.Owner, owner)) > 0;
            return (removed, removed);
        }, ct);

    public Task<IReadOnlyList<Board>> ListBoardsAsync(string owner, CancellationToken ct = default) =>
        WithDataAsync<IReadOnlyList<Board>>(d =>
            ([.. d.Boards.Where(b => Same(b.Owner, owner)).OrderByDescending(b => b.CreatedAt)], false), ct);

    public Task<Board?> GetBoardAsync(string owner, string id, CancellationToken ct = default) =>
        WithDataAsync<Board?>(d => (d.Boards.FirstOrDefault(b => b.Id == id && Same(b.Owner, owner)), false), ct);

    public Task UpsertBoardAsync(Board board, CancellationToken ct = default) =>
        WithDataAsync(d =>
        {
            var at = d.Boards.FindIndex(b => b.Id == board.Id && Same(b.Owner, board.Owner));
            if (at >= 0) d.Boards[at] = board; else d.Boards.Add(board);
            return (true, true);
        }, ct);

    public Task<bool> DeleteBoardAsync(string owner, string id, CancellationToken ct = default) =>
        WithDataAsync(d =>
        {
            var removed = d.Boards.RemoveAll(b => b.Id == id && Same(b.Owner, owner)) > 0;
            return (removed, removed);
        }, ct);
}
