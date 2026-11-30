using System.Globalization;
using System.Text.Json;
using CommunityToolkit.Mvvm.ComponentModel;
using CommunityToolkit.Mvvm.Input;

namespace Xuzuo.Desktop;

internal sealed record StorageRetention(bool OrphanUploadsEnabled, int OrphanUploadsDays,
    bool CompletedHistoryEnabled, int CompletedHistoryDays, bool RecycledHistoryEnabled, int RecycledHistoryDays,
    bool CleanupHistoryEnabled, int CleanupHistoryDays);

internal sealed partial class RetentionRule(string field, string label, string description) : ObservableObject
{
    public string Label { get; } = label;
    public string Description { get; } = description;
    [ObservableProperty] private bool enabled;
    [ObservableProperty] private string days = "";
    private bool savedEnabled;
    private int savedDays;

    internal void Display(bool enabled, int days)
    {
        Enabled = savedEnabled = enabled;
        savedDays = days;
        Days = days.ToString(CultureInfo.InvariantCulture);
    }

    internal void Collect(Dictionary<string, object> changes, List<string> confirmations)
    {
        if (!int.TryParse(Days.Trim(), NumberStyles.None, CultureInfo.InvariantCulture, out int days) ||
            days is < 1 or > 3650)
            throw new InvalidOperationException($"“{Label}”的天数须为 1 至 3650 的整数。");
        if (Enabled != savedEnabled)
            changes[field + "_enabled"] = Enabled;
        if (days != savedDays)
            changes[field + "_days"] = days;
        if (Enabled && (!savedEnabled || days < savedDays))
            confirmations.Add($"{Label}（{days} 天）\n{Description}");
    }
}

internal sealed partial class StorageRetentionViewModel(WorkspaceClient client) : ObservableObject
{
    private const string Path = "/api/v4/storage-retention";
    public RetentionRule[] Rules { get; } =
    [
        new("orphan_uploads", "清理未使用的上传文件", "自上传之日起达到期限，永久删除从未被作品或投稿记录引用的上传文件。"),
        new("completed_history", "将已完成的发布记录移入回收站", "平台已接收、相关任务已结束，且最近发布或修改已满保留天数时移入回收站。手动恢复的记录会保留。"),
        new("recycled_history", "彻底删除回收站中的发布历史", "已结束的计划或回执进入回收站后重新开始计时，达到期限后永久删除。"),
        new("cleanup_history", "清理已完成的文件清理记录", "文件清理完成后达到期限，永久删除该次清理的台账记录。")
    ];
    [ObservableProperty]
    [NotifyPropertyChangedFor(nameof(CanEdit))]
    private bool busy;
    [ObservableProperty]
    [NotifyPropertyChangedFor(nameof(CanEdit))]
    private bool loaded;
    [ObservableProperty] private string message = "";
    public bool CanEdit => Loaded && !Busy;
    internal bool Saving { get; private set; }
    internal bool IsOpen { get; set; }

    [RelayCommand]
    public async Task LoadAsync(CancellationToken cancellation = default)
    {
        if (Busy)
            return;
        Busy = true;
        try
        {
            var saved = await client.GetAsync<StorageRetention>(Path, cancellation);
            cancellation.ThrowIfCancellationRequested();
            Display(saved);
            Message = "";
        }
        catch (OperationCanceledException) when (cancellation.IsCancellationRequested) { }
        catch (Exception error) when (error is HttpRequestException or InvalidOperationException or JsonException or OperationCanceledException)
        {
            Loaded = false;
            Message = "无法读取历史保留设置，请刷新后重试。";
        }
        finally { Busy = false; }
    }

    public async Task SaveAsync(Func<string, Task<bool>> confirm)
    {
        if (!CanEdit)
            return;
        Saving = Busy = true;
        try
        {
            var changes = new Dictionary<string, object>();
            var confirmations = new List<string>();
            foreach (var rule in Rules)
                rule.Collect(changes, confirmations);
            if (changes.Count == 0)
            {
                Message = "保留设置没有变化。";
                return;
            }
            if (confirmations.Count != 0 && !await confirm(string.Join("\n\n", confirmations)))
            {
                Message = "已取消，本次修改尚未保存。";
                return;
            }
            Display(await client.WriteAsync<StorageRetention>(HttpMethod.Patch, Path, changes));
            Message = "历史保留设置已保存。";
        }
        catch (InvalidOperationException error) { Message = error.Message; }
        catch (Exception error) when (error is HttpRequestException or JsonException or OperationCanceledException)
        {
            Message = "暂未收到保存结果，请刷新核对历史保留设置。";
        }
        finally { Saving = Busy = false; }
    }

    private void Display(StorageRetention saved)
    {
        Rules[0].Display(saved.OrphanUploadsEnabled, saved.OrphanUploadsDays);
        Rules[1].Display(saved.CompletedHistoryEnabled, saved.CompletedHistoryDays);
        Rules[2].Display(saved.RecycledHistoryEnabled, saved.RecycledHistoryDays);
        Rules[3].Display(saved.CleanupHistoryEnabled, saved.CleanupHistoryDays);
        Loaded = true;
    }
}
