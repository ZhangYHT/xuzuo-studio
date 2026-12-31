using System.Text.Json;
using System.Text.Json.Serialization;
using CommunityToolkit.Mvvm.ComponentModel;
using CommunityToolkit.Mvvm.Input;

namespace Xuzuo.Desktop;

internal sealed record WorkChanges(string Title, string Body, string[] Tags, string MusicCategory,
    [property: JsonIgnore(Condition = JsonIgnoreCondition.WhenWritingNull)] PublicationIntent? Publication = null,
    [property: JsonIgnore(Condition = JsonIgnoreCondition.WhenWritingNull)] string[]? AssetOrder = null)
{
    public LibraryWorkUpdate ForLibrary(int revision, string idempotencyKey) =>
        new(revision, idempotencyKey, Title, Body, Tags, MusicCategory, Publication, AssetOrder);
}

internal sealed record LibraryWorkUpdate(int ExpectedRevision, string IdempotencyKey, string Title, string Body,
    string[] Tags, string MusicCategory,
    [property: JsonIgnore(Condition = JsonIgnoreCondition.WhenWritingNull)] PublicationIntent? Publication,
    [property: JsonIgnore(Condition = JsonIgnoreCondition.WhenWritingNull)] string[]? AssetOrder);

internal sealed partial class WorkEditorViewModel : ObservableObject, IDisposable
{
    private readonly Func<WorkChanges, Task> save;

    [ObservableProperty] private string title;
    [ObservableProperty] private string body;
    [ObservableProperty] private string tags;
    [ObservableProperty] private string musicCategory;
    [ObservableProperty] private string error = "";
    [ObservableProperty] private bool saving;

    public string Context { get; }
    public bool HasContext => Context.Length > 0;
    public PublicationScheduleViewModel? Schedule { get; }
    public bool HasSchedule => Schedule is not null;
    public WorkAssetsViewModel? Assets { get; }
    public bool HasAssets => Assets is not null;
    public bool ReadOnly { get; }
    public bool UsesOriginalAudio { get; }
    // Fixed at open time so re-binding cannot drop the current selection.
    public string[] MusicCategories { get; }
    public string Caption => ReadOnly ? "作品详情" : "编辑作品";
    public bool CanClose => !Saving;
    public event Action<bool>? Close;

    public WorkEditorViewModel(WorkItem work, string context, Func<WorkChanges, Task> save,
                               PublicationScheduleWindow? scheduleWindow = null, WorkspaceClient? client = null, bool readOnly = false)
    {
        title = work.Title ?? "";
        body = work.Body ?? "";
        tags = string.Join(Environment.NewLine, work.Tags ?? []);
        musicCategory = work.MusicCategory ?? "卡点";
        MusicCategories = MusicCatalog.With(musicCategory);
        Context = context;
        ReadOnly = readOnly;
        UsesOriginalAudio = work.Kind == "video";
        this.save = save;
        Schedule = scheduleWindow is null ? null : new PublicationScheduleViewModel(work.Publication, scheduleWindow);
        Assets = client is not null && work.Assets is { Length: > 0 } ? new WorkAssetsViewModel(client, work.Assets, !readOnly) : null;
    }

    partial void OnSavingChanged(bool value) => OnPropertyChanged(nameof(CanClose));

    [RelayCommand]
    private async Task SaveAsync()
    {
        if (ReadOnly)
            return;
        Saving = true;
        Error = "";
        try
        {
            var topics = Tags.Split('\n', StringSplitOptions.RemoveEmptyEntries | StringSplitOptions.TrimEntries);
            await save(new WorkChanges(Title.Trim(), Body, topics, MusicCategory.Trim(), Schedule?.ChangedIntent(), Assets?.ModifiedOrder));
            Saving = false;
            Close?.Invoke(true);
        }
        catch (InvalidOperationException error)
        {
            Error = error.Message;
        }
        catch (Exception error) when (error is HttpRequestException or JsonException or OperationCanceledException)
        {
            Error = "暂未收到保存结果。请保留编辑内容，再试一次。";
        }
        finally
        {
            Saving = false;
        }
    }

    [RelayCommand]
    private void Cancel() => Close?.Invoke(false);

    public void Dispose() => Assets?.Dispose();
}
