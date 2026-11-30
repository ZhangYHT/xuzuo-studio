using CommunityToolkit.Mvvm.ComponentModel;
using CommunityToolkit.Mvvm.Input;

namespace Xuzuo.Desktop;

internal sealed record TrashItem(string Id, string Resource, int Revision, string Title, string TrashedAt, string[] CategoryPath, string Reason);
internal sealed record TrashSelection(string Resource, string Id, int ExpectedRevision);
internal sealed record PurgePreview(string PreviewToken, PurgeRow[] Items);
internal sealed record PurgeRow(string Id, string? Title, bool CanDelete, PurgeEffects? Effects, PurgeBlocker[]? Blockers);
internal sealed record PurgeEffects(int RemoveFiles, int DeleteRecords);
internal sealed record PurgeBlocker(string Message);
internal sealed record PurgeResultRow(int CleanupPending);
internal sealed record WorkRecycleResult(QueueActionResult[] Results);

internal sealed partial class TrashRow(TrashItem item) : ObservableObject
{
    public TrashItem Item { get; } = item;
    public string Title => Item.Title;
    public string Type => Item.Resource switch
    {
        "library-folders" => "文件夹", "works" => "作品", "receipts" => "发布记录",
        "accounts" => "账号", _ => "发布队列任务"
    };
    public string Location => Item.CategoryPath.Length > 0 ? string.Join(" / ", Item.CategoryPath) : "";
    public string Time => QueueRow.TimeLabel(Item.TrashedAt);
    public string Reason => Item.Reason;
    public bool IsSelectable => Item.Reason.Length == 0;
    [ObservableProperty] private bool isChecked;
}

internal sealed partial class ShellViewModel
{
    [ObservableProperty] private TrashRow[] trashRows = [];
    [ObservableProperty]
    [NotifyPropertyChangedFor(nameof(CanViewTrashRecord))]
    private TrashRow? currentTrashRow;
    public bool CanViewTrashRecord => CurrentTrashRow?.Item.Resource is "works" or "receipts";

    internal Func<string, string, string, Task<bool>>? ConfirmAction { get; set; }

    [RelayCommand]
    private async Task RecycleWorksAsync()
    {
        string? highlighted = CurrentCatalogRow is { } current && Rows.Contains(current) ? current.Id : null;
        await ChangeAsync(RecycleWorkSelectionAsync);
        if (IsWorks && CurrentCatalogRow is null && highlighted is not null)
            CurrentCatalogRow = Rows.FirstOrDefault(row => row.Id == highlighted);
    }

    private async Task<string> RecycleWorkSelectionAsync()
    {
        var selection = SelectedWorks();
        if (selection.Length == 0 || ConfirmAction is null)
            return "请选择要回收的作品。";
        string scope = selection.Length == 1 ? $"作品「{selection[0].Name}」（{selection[0].Category}）" : $"{selection.Length} 条作品";
        string hidden = HiddenWorkChecks is > 0 and var count ? $"其中 {count} 条不在当前筛选结果中。" : "";
        string title = checkedWorks.Count > 0 ? "回收所选作品" : "回收本条作品";
        if (!await ConfirmAction(title, $"将 {scope}和因此变空的导入目录移入回收站。{hidden}可在回收站恢复。", "移入回收站"))
            return "";

        int succeeded = 0;
        int failed = 0;
        var errors = new List<string>();
        foreach (var chunk in selection.Chunk(500))
        {
            var result = await client!.WriteAsync<WorkRecycleResult>(HttpMethod.Post, "/api/v3/works/trash", new
            {
                OperationId = RequestId(), CleanupEmptyFolders = true,
                Items = chunk.Select(row => new SelectedQueueEntry(row.Id!, row.Revision)).ToArray()
            });
            succeeded += result.Results.Count(item => item.Ok);
            failed += result.Results.Count(item => !item.Ok);
            errors.AddRange(result.Results.Where(item => !item.Ok).Select(item =>
                $"{chunk.FirstOrDefault(row => row.Id == item.Id)?.Name} · {item.Error}"));
        }
        return failed == 0 ? $"已回收 {succeeded} 条作品。" :
            $"已回收 {succeeded} 条，{failed} 条未回收。\n" + string.Join("\n", errors);
    }

    [RelayCommand]
    private void SelectTrashRows()
    {
        bool select = TrashRows.Any(row => row.IsSelectable && !row.IsChecked);
        foreach (var row in TrashRows)
            row.IsChecked = row.IsSelectable && select;
    }

    private TrashSelection[] SelectedTrash()
    {
        var rows = TrashRows.Where(row => row.IsChecked && row.IsSelectable).ToArray();
        if (rows.Length == 0 && CurrentTrashRow is { IsSelectable: true } current)
            rows = [current];
        return rows.Select(row => new TrashSelection(row.Item.Resource, row.Item.Id, row.Item.Revision)).ToArray();
    }

    [RelayCommand]
    private Task RestoreTrashAsync() => ChangeAsync(async () =>
    {
        var items = SelectedTrash();
        if (items.Length == 0)
            return "请选择要恢复的记录。";
        var result = await client!.WriteAsync<ItemsResponse<QueueActionResult>>(HttpMethod.Post, "/api/v2/trash/restore", new
        { Items = items, IdempotencyKey = RequestId() });
        int restored = result.Items.Count(item => item.Ok);
        var failed = result.Items.Where(item => !item.Ok).ToArray();
        return failed.Length == 0 ? $"已恢复 {restored} 项。" : $"已恢复 {restored} 项。\n" + string.Join("\n", failed.Select(item => item.Error));
    });

    [RelayCommand]
    private Task PurgeTrashAsync() => ChangeAsync(async () =>
    {
        var items = SelectedTrash();
        if (items.Length == 0 || ConfirmAction is null)
            return "请选择要彻底删除的记录。";
        var preview = await client!.WriteAsync<PurgePreview>(HttpMethod.Post, "/api/v2/trash/purge-preview", new { Items = items });
        var deletable = preview.Items.Where(item => item.CanDelete).ToArray();
        var blockers = preview.Items.Where(item => !item.CanDelete).SelectMany(item => item.Blockers ?? [])
            .Select(item => item.Message).Distinct().ToArray();
        if (deletable.Length == 0)
            return string.Join("\n", blockers);
        int records = deletable.Sum(row => row.Effects?.DeleteRecords ?? 1);
        int files = deletable.Sum(row => row.Effects?.RemoveFiles ?? 0);
        var sample = string.Join("、", deletable.Take(5).Select(row => row.Title));
        string descriptions = string.Join("\n", new[]
        {
            $"此操作无法撤销。将彻底删除 {records} 条记录和 {files} 份本机文件。", sample,
            blockers.Length == 0 ? "" : $"{preview.Items.Length - deletable.Length} 项会保留。{string.Join("；", blockers)}"
        }.Where(value => value.Length > 0));
        if (!await ConfirmAction("彻底删除预览", descriptions, "彻底删除"))
            return "";
        var result = await client.WriteAsync<ItemsResponse<PurgeResultRow>>(HttpMethod.Post, "/api/v2/trash/purge", new
        { preview.PreviewToken, Confirmed = true, IdempotencyKey = RequestId() });
        int pending = result.Items.Sum(row => row.CleanupPending);
        return pending == 0 ? $"已处理 {result.Items.Length} 项彻底删除。" : $"已移除 {result.Items.Length} 项，{pending} 个本机文件等待清理。";
    });

    [RelayCommand]
    private Task ViewTrashRecordAsync()
    {
        if (!IsTrash || CurrentTrashRow is not { } row)
            return Task.CompletedTask;
        if (row.Item.Resource == "receipts")
            return ChangeAsync(() => ShowReceiptAsync(row.Item.Id), refresh: false);
        if (ShowEditor is null || row.Item.Resource != "works")
            return Task.CompletedTask;
        return ChangeAsync(async () =>
        {
            var work = await client!.GetAsync<WorkItem>($"/api/v2/works/{row.Item.Id}");
            using var view = new WorkEditorViewModel(work, row.Location, _ => Task.CompletedTask, client: client, readOnly: true);
            await ShowEditor(view);
            return "";
        }, refresh: false);
    }
}
