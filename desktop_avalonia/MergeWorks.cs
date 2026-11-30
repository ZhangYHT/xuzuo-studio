using System.Collections.ObjectModel;
using System.Text.Json;
using CommunityToolkit.Mvvm.ComponentModel;
using CommunityToolkit.Mvvm.Input;

namespace Xuzuo.Desktop;

internal sealed record MergeWorkSource(string Id, int ExpectedRevision);
internal sealed record MergeWorkChanges(string Title, string Body, string[] Tags, string MusicCategory,
    PublicationIntent Publication);
internal sealed record MergeWorksRequest(MergeWorkSource[] Items, MergeWorkChanges Changes, string[] AssetIds,
    string IdempotencyKey);
internal sealed record WorkMergeResult(string Id, int Revision);
internal sealed record MergeImage(string Id, string Name, string Source);
internal sealed record MergeCopySource(string Name, WorkItem? Work);

internal sealed partial class MergeWorksViewModel : ObservableObject
{
    private readonly MergeWorkSource[] sources;
    private readonly Func<MergeWorksRequest, Task<WorkMergeResult>> save;
    private MergeWorksRequest? pending;

    [ObservableProperty] private MergeImage? selectedImage;
    [ObservableProperty] private MergeCopySource? copySource;
    [ObservableProperty] private string title;
    [ObservableProperty] private string? musicCategory;
    [ObservableProperty] private int scheduleMode = -1;
    [ObservableProperty] private DateTime? selectedDate;
    [ObservableProperty] private bool saving;
    [ObservableProperty] private string error = "";

    public ObservableCollection<MergeImage> Images { get; }
    public MergeCopySource[] CopySources { get; }
    public string[] MusicCategories { get; }
    public DateTime FirstDate { get; }
    public DateTime LastDate { get; }
    public bool ShowDate => ScheduleMode == 1;
    public bool CanEdit => !Saving && pending is null;
    public bool CanClose => !Saving;
    public string ConfirmLabel => pending is null ? "生成新图文" : "核对并重试生成";
    public string SourceSummary => $"合并 {sources.Length} 条作品、{Images.Count} 张图片。新图文保存到首条作品的文件夹，原作品一并保留。";
    public string CopyPreview
    {
        get
        {
            var work = CopySource?.Work;
            if (work is null)
                return "";
            string tags = string.Join(" ", (work.Tags ?? []).Select(tag => "#" + tag));
            return string.Join("\n\n", new[] { work.Body ?? "", tags }.Where(text => text.Length > 0));
        }
    }
    public event Action<WorkMergeResult?>? Close;

    internal MergeWorksViewModel(IEnumerable<WorkItem> works, PublicationScheduleWindow window,
        Func<MergeWorksRequest, Task<WorkMergeResult>> save)
    {
        var selected = works.ToArray();
        if (selected.Length is < 2 or > 500 || selected.Select(work => work.Id).Distinct(StringComparer.Ordinal).Count() != selected.Length
            || selected.Any(work => work.Kind != "image" || work.Locked || work.Assets is not { Length: > 0 }))
            throw new InvalidOperationException("请选择至少两条可编辑且包含图片的图文作品。");
        sources = selected.Select(work => new MergeWorkSource(work.Id, work.Revision)).ToArray();
        this.save = save;
        FirstDate = window.FirstDate;
        LastDate = window.LastDate;
        title = selected[0].Title ?? "";
        CopySources = [..selected.Select(work => new MergeCopySource(Label(work), work)), new("稍后填写正文与话题", null)];
        if (selected.Select(work => JsonSerializer.Serialize(new { Body = work.Body ?? "", Tags = work.Tags ?? [] }))
            .Distinct(StringComparer.Ordinal).Count() == 1)
            copySource = CopySources[0];
        MusicCategories = selected.Select(work => string.IsNullOrWhiteSpace(work.MusicCategory) ? "卡点" : work.MusicCategory)
            .Distinct(StringComparer.Ordinal).ToArray();
        if (MusicCategories.Length == 1)
            musicCategory = MusicCategories[0];
        Images = new ObservableCollection<MergeImage>(selected.SelectMany(work =>
            work.Assets!.Select(asset => new MergeImage(asset.Id, asset.Name, Label(work)))).DistinctBy(image => image.Id));
        selectedImage = Images[0];
    }

    private static string Label(WorkItem work) => new[] { work.Title, work.Body, work.Assets?.FirstOrDefault()?.Name }
        .Select(text => text?.Split('\n', 2)[0].Trim()).FirstOrDefault(text => !string.IsNullOrWhiteSpace(text)) ?? "未命名作品";

    partial void OnCopySourceChanged(MergeCopySource? value) => OnPropertyChanged(nameof(CopyPreview));
    partial void OnScheduleModeChanged(int value) => OnPropertyChanged(nameof(ShowDate));
    partial void OnSelectedImageChanged(MergeImage? value) => RefreshMoveCommands();
    partial void OnSavingChanged(bool value) => RefreshControls();

    private void RefreshControls()
    {
        OnPropertyChanged(nameof(CanEdit));
        OnPropertyChanged(nameof(CanClose));
        OnPropertyChanged(nameof(ConfirmLabel));
        RefreshMoveCommands();
    }

    private void RefreshMoveCommands()
    {
        MoveUpCommand.NotifyCanExecuteChanged();
        MoveDownCommand.NotifyCanExecuteChanged();
    }

    private int ImageIndex => SelectedImage is { } image ? Images.IndexOf(image) : -1;
    private bool CanMoveUp() => CanEdit && ImageIndex > 0;
    private bool CanMoveDown() => CanEdit && ImageIndex >= 0 && ImageIndex < Images.Count - 1;

    [RelayCommand(CanExecute = nameof(CanMoveUp))]
    private void MoveUp()
    {
        if (CanMoveUp())
            MoveImage(-1);
    }

    [RelayCommand(CanExecute = nameof(CanMoveDown))]
    private void MoveDown()
    {
        if (CanMoveDown())
            MoveImage(1);
    }

    private void MoveImage(int offset)
    {
        int from = ImageIndex, to = from + offset;
        var image = Images[from];
        Images.Move(from, to);
        SelectedImage = image;
        RefreshMoveCommands();
    }

    private MergeWorksRequest BuildRequest()
    {
        if (CopySource is null)
            throw new InvalidOperationException("请选择合并稿的正文与话题来源。");
        if (MusicCategory is null)
            throw new InvalidOperationException("请选择合并稿使用的音乐分类。");
        var publication = ScheduleMode switch
        {
            0 => new PublicationIntent("immediate", null),
            1 when SelectedDate is { } day && day.Date >= FirstDate && day.Date <= LastDate =>
                new PublicationIntent("platform_scheduled", PublicationScheduleWindow.FormatDate(day)),
            _ => throw new InvalidOperationException("请选择合并稿的公开方式或定时日期。")
        };
        var work = CopySource.Work;
        return new MergeWorksRequest(sources, new MergeWorkChanges(Title.Trim(), work?.Body ?? "", work?.Tags ?? [],
            MusicCategory, publication), Images.Select(image => image.Id).ToArray(), Guid.NewGuid().ToString("N"));
    }

    [RelayCommand]
    private async Task ConfirmAsync()
    {
        if (Saving)
            return;
        Error = "";
        try
        {
            pending ??= BuildRequest();
            Saving = true;
            var result = await save(pending);
            Saving = false;
            Close?.Invoke(result);
        }
        catch (ServiceException failure) when ((int)failure.StatusCode is >= 400 and < 500)
        {
            pending = null;
            Error = failure.Message;
        }
        catch (InvalidOperationException failure)
        {
            Error = failure.Message;
        }
        catch (Exception failure) when (failure is HttpRequestException or JsonException or OperationCanceledException)
        {
            Error = "暂未收到结果。继续重试会使用刚才确认的图片顺序和设置。";
        }
        finally
        {
            Saving = false;
            RefreshControls();
        }
    }

    [RelayCommand]
    private void Cancel()
    {
        if (CanClose)
            Close?.Invoke(null);
    }
}
