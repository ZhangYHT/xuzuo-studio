using CommunityToolkit.Mvvm.Input;

namespace Xuzuo.Desktop;

internal sealed partial class ShellViewModel
{
    private readonly HashSet<string> checkedReceipts = new(StringComparer.Ordinal);
    private bool checkingReceipts;

    internal Func<Task<string?>>? PickReceiptArchive { get; set; }
    internal Func<ReceiptDetailsViewModel, Task>? ShowReceiptDetails { get; set; }
    private CatalogRow? VisibleReceipt => IsReceipts && CurrentCatalogRow is { Id: not null } row && Rows.Contains(row) ? row : null;
    private int HiddenReceiptChecks => checkedReceipts.Count - Rows.Count(row => row.IsChecked);
    public bool HasCheckedReceipts => checkedReceipts.Count > 0;
    public bool CanClearReceiptSelection => IsReceipts && HasCheckedReceipts && !Changing;
    public bool CanExportCurrentReceipt => VisibleReceipt is not null && !Changing;
    public bool CanCaptureReceipt => CanExportCurrentReceipt && CanDispatch;
    public bool CanExportReceiptSelection => IsReceipts && !Changing && (HasCheckedReceipts || Rows.Length > 0);
    public bool CanRecycleReceipts => IsReceipts && !Changing && ReceiptSelection().Any(row => row.ReceiptCanRecycle);
    public string ExportSelectionCaption => HasCheckedReceipts ? $"导出所选 {checkedReceipts.Count} 条" : "导出筛选结果";
    public string RecycleReceiptCaption => HasCheckedReceipts ? $"回收所选 {checkedReceipts.Count} 条" : "回收本条";
    public string ReceiptSelectionNote => HasCheckedReceipts
        ? $"已勾选 {checkedReceipts.Count} 条" + (HiddenReceiptChecks > 0 ? $"（{HiddenReceiptChecks} 条不在当前结果）" : "")
        : VisibleReceipt?.ReceiptRecycleReason ?? "";

    partial void OnRowsChanged(CatalogRow[] value)
    {
        if (IsWorks)
            OnPropertyChanged(nameof(WorkSelection));
        UpdateReceiptSelection();
    }

    private void UpdateReceiptSelection()
    {
        OnPropertyChanged(nameof(CanClearReceiptSelection));
        OnPropertyChanged(nameof(HasCheckedReceipts));
        OnPropertyChanged(nameof(CanExportCurrentReceipt));
        OnPropertyChanged(nameof(CanCaptureReceipt));
        OnPropertyChanged(nameof(CanExportReceiptSelection));
        OnPropertyChanged(nameof(CanRecycleReceipts));
        OnPropertyChanged(nameof(ExportSelectionCaption));
        OnPropertyChanged(nameof(RecycleReceiptCaption));
        OnPropertyChanged(nameof(ReceiptSelectionNote));
    }

    private CatalogRow[] ReceiptSelection() => HasCheckedReceipts
        ? sourceRows.Where(row => row.IsChecked && row.Id is not null).ToArray()
        : VisibleReceipt is { } row ? [row] : [];

    [RelayCommand]
    private void CheckReceiptResults()
    {
        if (IsReceipts && !Changing)
            ApplyReceiptChecks(Rows, Rows.Any(row => !row.IsChecked));
    }

    [RelayCommand]
    private void ClearReceiptSelection()
    {
        if (CanClearReceiptSelection)
            ApplyReceiptChecks(sourceRows, false);
    }

    private void ApplyReceiptChecks(CatalogRow[] rows, bool selected)
    {
        checkingReceipts = true;
        try
        {
            foreach (var row in rows)
                row.IsChecked = selected;
        }
        finally
        {
            checkingReceipts = false;
        }
        UpdateReceiptSelection();
    }

    [RelayCommand]
    private Task OpenReceiptAsync()
    {
        if (!CanExportCurrentReceipt || ShowReceiptDetails is null || VisibleReceipt is not { Id: { } id })
            return Task.CompletedTask;
        return ChangeAsync(() => ShowReceiptAsync(id), refresh: false);
    }

    private async Task<string> ShowReceiptAsync(string id)
    {
        if (ShowReceiptDetails is null)
            return "";
        var receipt = await client!.GetAsync<ReceiptItem>($"/api/v2/receipts/{id}");
        using var details = new ReceiptDetailsViewModel(receipt, client);
        await ShowReceiptDetails(details);
        return "";
    }

    [RelayCommand]
    private Task ExportReceiptsAsync(string scope) => ChangeAsync(async () =>
    {
        if (PickReceiptArchive is null || ConfirmAction is null)
            return "";
        var rows = scope == "current" ? VisibleReceipt is { } row ? new[] { row } : []
            : HasCheckedReceipts ? ReceiptSelection() : Rows;
        var ids = rows.Select(row => row.Id).OfType<string>().ToArray();
        if (ids.Length == 0)
            return "请选择要导出的发布记录。";
        var exporter = new ReceiptExports(client!);
        ActionMessage = "正在检查发布记录附件…";
        var preview = await exporter.PreviewAsync(ids);
        bool allowMissing = preview.NeedsConfirmation;
        if (allowMissing && !await ConfirmAction("检查导出附件", preview.ConfirmationText, "带缺项清单导出"))
            return "";
        var destination = await PickReceiptArchive();
        if (destination is null)
            return "";
        bool overwrite = File.Exists(destination);
        if (overwrite && !await ConfirmAction("替换文件", $"「{Path.GetFileName(destination)}」已存在。将用本次导出的压缩包替换。", "替换"))
            return "";
        ActionMessage = "正在保存发布记录压缩包…";
        try
        {
            await exporter.SaveAsync(preview, destination, allowMissing, overwrite);
        }
        catch (Exception error) when (error is IOException or UnauthorizedAccessException)
        {
            return "无法保存压缩包，请检查目标文件夹权限和可用空间。";
        }
        return $"已导出 {ids.Length} 条发布记录。";
    }, refresh: false);

    [RelayCommand]
    private async Task RecycleReceiptsAsync()
    {
        BatchActionReport? report = null;
        await ChangeAsync(async () =>
        {
            var selected = IsReceipts ? ReceiptSelection() : [];
            if (selected.Length == 0 || ConfirmAction is null)
                return "请选择要回收的发布记录。";
            int blocked = selected.Count(row => !row.ReceiptCanRecycle);
            if (blocked == selected.Length)
                return selected[0].ReceiptRecycleReason ?? "当前所选记录无法回收。";
            string hiddenHint = HiddenReceiptChecks > 0 ? $"其中 {HiddenReceiptChecks} 条不在当前筛选结果中。" : "";
            string blockedHint = blocked > 0 ? $"其中 {blocked} 条正在处理，暂时无法回收。" : "";
            if (!await ConfirmAction("回收发布记录",
                    $"将处理 {selected.Length} 条本机发布记录。{hiddenHint}{blockedHint}已回收的记录可恢复。", "移入回收站"))
                return "";

            int succeeded = 0;
            var lines = new List<BatchActionReportRow>(selected.Length);
            foreach (var chunk in selected.Chunk(500))
            {
                var response = await client!.WriteAsync<ReceiptRecycleResult>(HttpMethod.Post, "/api/v3/receipts/trash", new
                {
                    OperationId = RequestId(),
                    Items = chunk.Select(row => new SelectedQueueEntry(row.Id!, row.Revision)).ToArray()
                });
                var outcomes = response.Results.ToDictionary(item => item.Id, StringComparer.Ordinal);
                foreach (var row in chunk)
                {
                    var item = outcomes.GetValueOrDefault(row.Id!);
                    if (item?.Ok == true)
                    {
                        succeeded++;
                        checkedReceipts.Remove(row.Id!);
                        lines.Add(new(row.Name, row.Detail, "已回收", "可在回收站恢复。"));
                    }
                    else
                        lines.Add(new(row.Name, row.Detail, "未回收", item?.Error ?? "暂未收到结果，请刷新核对。"));
                }
            }
            int failed = selected.Length - succeeded;
            if (failed == 0)
                return $"已回收 {succeeded} 条发布记录。";
            report = new("发布记录回收结果", $"已回收 {succeeded} 条，{failed} 条未回收。", lines.ToArray());
            return report.Summary;
        });
        if (report is not null && ShowBatchActionReport is { } showReport)
            await showReport(report);
    }

    [RelayCommand]
    private Task CaptureReceiptAsync()
    {
        if (!CanCaptureReceipt || VisibleReceipt is not { Id: { } id })
            return Task.CompletedTask;
        return ChangeAsync(async () =>
        {
            var capture = await client!.WriteAsync<ReceiptCapture>(HttpMethod.Post, $"/api/v2/receipts/{id}/capture", new { });
            return capture.Label;
        });
    }

    private sealed record ReceiptRecycleResult(QueueActionResult[] Results);
}
