using System.Text.Json;
using System.ComponentModel;
using CommunityToolkit.Mvvm.ComponentModel;
using CommunityToolkit.Mvvm.Input;

namespace Xuzuo.Desktop;

internal sealed partial class QueueRow(QueueItem item, bool claimingEnabled = true, DateTimeOffset? nextClaimAt = null) : ObservableObject
{
    public QueueItem Item { get; } = item;
    public string Work => Item.WorkLabel;
    public string Account => Item.AccountName;
    public string Status => Item.State switch
    {
        "awaiting_start" => "待开始", "queued" => claimingEnabled ? "等待执行" : "已暂停接领", "running" => "执行中",
        "paused" => "需处理", "expired" => "已过期", "verify_submission" => "待核对",
        "completed" => Item.ModerationStatus switch
        {
            "reviewing" => "已完成，平台审核中",
            "approved" => "已完成",
            "rejected" => "已完成，平台未过审",
            _ => "已完成 · 审核状态未获取"
        },
        "cancelled" when Item.ErrorCode == "verified_not_submitted" => "已核实未发布",
        "cancelled" => "已取消", _ => "入队失败"
    };
    public string PhaseLabel => Item.Phase switch
    {
        "checking_identity" => "打开编辑页并核对账号", "uploading" => "上传素材", "filling" => "填写文案",
        "music" => "选择音乐", "scheduling" => "设置定时", "verifying" => "核对上传与文案", "submitting" => "等待平台接收确认", _ => ""
    };
    public string Problem => Item.Error ?? QueueInterval ?? PhaseLabel;
    private string? QueueInterval => claimingEnabled && Item.State == "queued" && nextClaimAt is { } threshold &&
        (!DateTimeOffset.TryParse(Item.LocalDueAt, out var scheduled) || scheduled <= threshold)
        ? $"队列最早 {threshold.ToOffset(TimeSpan.FromHours(8)).ToString("HH:mm:ss", ShellViewModel.Chinese)} 接领"
        : null;
    public bool IsAttention => Item.State is "paused" or "verify_submission" or "expired" ||
        Status.Contains("未过审", StringComparison.Ordinal);
    public bool Completed => Item.State == "completed";
    public string Received => Item.AcceptanceSource == "manual_creator_center"
        ? $"本机 {TimeLabel(Item.AcceptedAt ?? Item.CompletedAt)}" : TimeLabel(Item.AcceptedAt ?? Item.CompletedAt);
    public string ReceiptTimeDetail => Item.AcceptanceSource == "manual_creator_center"
        ? $"{Received} 为提交记录时间，接收结果已在创作者后台人工核对" : Received;
    public string PublicAt => TimeLabel(Item.EstimatedPublicAt);
    public string Schedule => Item.Publication?.Mode == "platform_scheduled"
        ? Item.LocalDueAt is { Length: > 0 } local ? "本机 " + TimeLabel(local) : "定时 " + Item.Publication.ScheduledLabel
        : "立即发布";
    public bool Permits(string action) => Item.AllowedActions?.Contains(action, StringComparer.Ordinal) == true;

    [ObservableProperty] private bool isChecked;

    internal static string TimeLabel(string? timestamp) => DateTimeOffset.TryParse(timestamp, out var time)
        ? time.ToOffset(TimeSpan.FromHours(8)).ToString("yyyy-MM-dd HH:mm", ShellViewModel.Chinese) : timestamp ?? "";
}

internal sealed partial class ShellViewModel
{
    private static readonly QueueFilterOption AllQueueAccounts = new(null, "全部账号");
    private static readonly QueueFilterOption AllQueueStates = new(null, "全部状态");
    private readonly Dictionary<string, QueueItem> processingChecks = new(StringComparer.Ordinal);
    private readonly Dictionary<string, QueueItem> completedChecks = new(StringComparer.Ordinal);
    private string? queueWork;
    private (string? Batch, string? Work) filterScope;
    private bool updatingQueueFilters;
    private bool queueClaiming = true;
    private bool waitingForEditorCleanup;

    [ObservableProperty] private QueueRow[] queueRows = [];
    [ObservableProperty] private QueueRow? currentQueueRow;
    [ObservableProperty] private CatalogRow? currentCatalogRow;
    [ObservableProperty] private bool queueCompleted;
    [ObservableProperty] private string actionMessage = "";
    [ObservableProperty] private bool changing;
    [ObservableProperty] private QueueFilterOption[] queueAccountOptions = [AllQueueAccounts];
    [ObservableProperty] private QueueFilterOption? selectedQueueAccount = AllQueueAccounts;
    [ObservableProperty] private QueueFilterOption? selectedQueueState = AllQueueStates;

    public QueueFilterOption[] QueueStateOptions { get; } = [
        AllQueueStates, new("awaiting_start", "待开始"), new("queued", "等待执行／暂停接领"),
        new("running", "执行中"), new("paused", "需处理"), new("expired", "已过期"),
        new("verify_submission", "待核对"), new("cancelled", "已取消"), new("not_created", "入队失败")
    ];
    internal Task QueueFilterLoad { get; private set; } = Task.CompletedTask;
    private Dictionary<string, QueueItem> QueueChecks => QueueCompleted ? completedChecks : processingChecks;
    public bool HasQueueChecks => QueueChecks.Count > 0;
    public string QueueSelectionLabel
    {
        get
        {
            int hidden = QueueChecks.Count - QueueRows.Count(row => QueueChecks.ContainsKey(row.Item.Id));
            return hidden > 0 ? $"已勾选 {QueueChecks.Count} 条，其中 {hidden} 条在其他页或筛选外" : $"已勾选 {QueueChecks.Count} 条";
        }
    }

    public bool QueueIsProcessing => !QueueCompleted;
    public bool IsRelatedQueue => queueWork is not null;
    public bool HasRelatedPlans => IsWorks && CurrentCatalogRow is { Id: not null, HasRelatedQueueEntries: true };
    public bool CanEditQueue => CurrentQueueRow?.Permits("edit") == true && !Changing;
    public bool CanCancelQueue => CurrentQueueRow?.Permits("cancel") == true && CurrentQueueRow.Item.State != "verify_submission" && !Changing;
    public bool CanCancelCheckedQueue => HasQueueChecks && !Changing;
    public bool CanRemoveQueue => !Changing && RemovalTargets().Any();
    public string RemoveQueueCaption
    {
        get
        {
            if (!HasQueueChecks)
                return "移出本条";
            var targets = RemovalTargets().ToArray();
            if (targets.Length == 0)
                return "移出所选";
            var shown = QueueRows.Select(row => row.Item.Id).ToHashSet(StringComparer.Ordinal);
            int notShown = targets.Count(item => !shown.Contains(item.Id));
            return $"移出所选 {targets.Length} 条" + (notShown > 0 ? $"（含未显示 {notShown} 条）" : "");
        }
    }
    public string RemoveQueueTip => RemovalTargets().Any() switch
    {
        false => HasQueueChecks ? "勾选的任务当前都无法移出。" : "请选择当前可移出的任务。",
        true => "移出后不再显示在队列中。尚未提交的任务也会取消。"
    };
    public bool CanContinueQueue => CurrentQueueRow is { } row && !Changing &&
        (row.Permits("requeue-unsent") || CanStart(row.Item) && CanDispatch);
    public bool CanContinueCheckedQueue => CanDispatch && !Changing && QueueChecks.Values.Any(CanStart);
    public string? QueueIssue
    {
        get
        {
            if (!IsQueue || QueueCompleted)
                return null;
            if (CurrentQueueRow is { Item.State: "paused" or "verify_submission" or "expired", Item.Error: { Length: > 0 } error } row)
                return row.PhaseLabel.Length == 0 ? error : $"{row.PhaseLabel} · {error}";
            return waitingForEditorCleanup
                ? "上一条编辑页仍在收尾，后续稿件等待中。请稍候；若持续等待，请核对原 Chrome 窗口。"
                : null;
        }
    }
    public bool HasQueueIssue => QueueIssue is not null;
    public bool CanEditWork => CurrentCatalogRow is { Id.Length: > 0, Locked: false } && !Changing;
    public bool CanResolveQueue => CurrentQueueRow is { } row &&
        (row.Permits("resolve-not-submitted") || row.Permits("confirm-received")) && !Changing;
    public bool CanOpenRejected => CurrentQueueRow?.Permits("open-rejected") == true && !Changing;
    public bool CanSetQueueSchedule => CurrentQueueRow?.Permits("configure-schedule") == true && !Changing;
    public bool CanPublishMissedSchedule => IsQueue && QueueIsProcessing && CanDispatch && !Changing &&
        CurrentQueueRow is { Item: { Kind: "task", State: "expired", ControlRevision: not null } } row &&
        row.Permits("publish-now") && DateTimeOffset.TryParse(row.Item.LocalDueAt, out _);
    public bool CanShowExecutionPreview => CanDispatch && QueueIsProcessing;
    public bool IsExecutionPreviewVisible => CanShowExecutionPreview && PreviewPage?.IsOpen == true;
    public string ExecutionPreviewCaption => PreviewPage?.ToggleLabel ?? "执行画面";
    public double PreviewWidth => CompactLayout ? 180 : 270;
    public string ContinueCaption => CurrentQueueRow?.Permits("requeue-unsent") == true ? "重新入队" : !queueClaiming ? "仅继续本条" : CurrentQueueRow?.Item.State switch
    {
        "awaiting_start" => "开始本条", "paused" => "重试本条", _ => "继续本条"
    };

    private bool CanStart(QueueItem item) => item.AllowedActions?.Contains("start", StringComparer.Ordinal) == true
        && (item.State is "awaiting_start" or "paused" || !queueClaiming && item.State == "queued");

    private IEnumerable<QueueItem> RemovalTargets()
    {
        if (HasQueueChecks)
            return QueueChecks.Values.Where(item => item.AllowedActions?.Contains("remove", StringComparer.Ordinal) == true);
        return CurrentQueueRow is { } row && row.Permits("remove") ? [row.Item] : [];
    }

    internal Func<WorkEditorViewModel, Task<bool>>? ShowEditor { get; set; }
    internal Func<PublicationReconciliationViewModel, Task<bool>>? ShowReconciliation { get; set; }
    internal Func<QueueScheduleViewModel, Task<bool>>? ShowQueueSchedule { get; set; }
    internal Func<BatchActionReport, Task>? ShowBatchActionReport { get; set; }

    partial void OnQueueCompletedChanged(bool value)
    {
        OnPropertyChanged(nameof(QueueIsProcessing));
        if (value && PreviewPage is not null)
            PreviewPage.IsOpen = false;
        UpdatePreviewVisibility();
        UpdateQueueSelection();
    }

    partial void OnQueueRowsChanging(QueueRow[]? oldValue, QueueRow[] newValue)
    {
        foreach (var row in oldValue ?? [])
            row.PropertyChanged -= TrackQueueCheck;
    }

    partial void OnQueueRowsChanged(QueueRow[] value)
    {
        foreach (var row in value)
            row.PropertyChanged += TrackQueueCheck;
        PreviewPage?.KeepScope(value);
        if (!ShowsCompletedGroups)
            OnPropertyChanged(nameof(QueueEntries));
        UpdateQueueSelection();
    }

    partial void OnSelectedQueueAccountChanged(QueueFilterOption? value) => ChangeQueueFilter();
    partial void OnSelectedQueueStateChanged(QueueFilterOption? value) => ChangeQueueFilter();

    private void ChangeQueueFilter()
    {
        if (!IsQueue || updatingQueueFilters)
            return;
        queueOffset = 0;
        ResetCompletedHistory();
        ClearDisplayedQueue();
        QueueFilterLoad = LoadAsync();
    }

    private void ClearDisplayedQueue()
    {
        waitingForEditorCleanup = false;
        QueueRows = [];
        CurrentQueueRow = null;
        SetCompletedHistory(null);
        OnPropertyChanged(nameof(QueueIssue));
        OnPropertyChanged(nameof(HasQueueIssue));
    }

    private string QueueFilterQuery(bool includeOptions = true)
    {
        var scope = (queueBatch, queueWork);
        if (filterScope != scope)
            SetQueueScopeFilters();
        return (queueBatch is null ? "" : "&batch_id=" + queueBatch)
            + (queueWork is null ? "" : "&work_id=" + queueWork)
            + (SelectedQueueAccount?.Id is { } account ? "&account_id=" + Uri.EscapeDataString(account) : "")
            + (SelectedQueueState?.Id is { } state ? "&state=" + Uri.EscapeDataString(state) : "")
            + QueueFolderQuery()
            + (includeOptions ? "&include_accounts=1&include_folders=1" : "");
    }

    private void SetQueueScopeFilters(QueueFilterOption? account = null)
    {
        updatingQueueFilters = true;
        try
        {
            filterScope = (queueBatch, queueWork);
            QueueAccountOptions = account is null ? [AllQueueAccounts] : [AllQueueAccounts, account];
            SelectedQueueAccount = account ?? AllQueueAccounts;
            SelectedQueueState = AllQueueStates;
            ResetQueueFolderFilter();
            ClearDisplayedQueue();
        }
        finally { updatingQueueFilters = false; }
    }

    private void SetQueueWorkScope(string? workId)
    {
        if (queueWork == workId)
            return;
        queueWork = workId;
        OnPropertyChanged(nameof(IsRelatedQueue));
    }

    [RelayCommand]
    private async Task ViewRelatedPlansAsync()
    {
        if (!HasRelatedPlans || Changing)
            return;
        await OpenRelatedPlansAsync(CurrentCatalogRow!.Id!);
    }

    private async Task OpenRelatedPlansAsync(string workId, QueueFilterOption? account = null)
    {
        SetQueueWorkScope(workId);
        queueBatch = null;
        queueSection = "processing";
        QueueCompleted = false;
        if (account is not null)
            SetQueueScopeFilters(account);
        Navigate("queue");
        await NavigationLoad;
    }

    [RelayCommand]
    private Task ClearRelatedQueueAsync()
    {
        SetQueueWorkScope(null);
        queueOffset = 0;
        return LoadAsync();
    }

    private void DisplayAccountOptions(QueuePage page)
    {
        if (page.AccountOptions is null)
            return;
        string? current = SelectedQueueAccount?.Id;
        var scoped = page.AccountOptions;
        if (current is not null && !scoped.Any(option => option.Id == current) && SelectedQueueAccount is { } retained)
            scoped = [..scoped, retained];
        QueueFilterOption[] options = [AllQueueAccounts, ..scoped];
        if (QueueAccountOptions.SequenceEqual(options))
            return;
        updatingQueueFilters = true;
        try
        {
            QueueAccountOptions = options;
            SelectedQueueAccount = options.First(option => option.Id == current);
        }
        finally { updatingQueueFilters = false; }
    }

    private void TrackQueueCheck(object? sender, PropertyChangedEventArgs args)
    {
        if (args.PropertyName != nameof(QueueRow.IsChecked) || sender is not QueueRow row)
            return;
        var checks = row.Completed ? completedChecks : processingChecks;
        if (row.IsChecked)
            checks[row.Item.Id] = row.Item;
        else
            checks.Remove(row.Item.Id);
        UpdateQueueSelection();
    }

    private void UpdateQueueSelection()
    {
        OnPropertyChanged(nameof(HasQueueChecks));
        OnPropertyChanged(nameof(QueueSelectionLabel));
        OnPropertyChanged(nameof(CanContinueCheckedQueue));
        OnPropertyChanged(nameof(CanCancelCheckedQueue));
        OnPropertyChanged(nameof(CanCheckQueueFolder));
        UpdateRemovalState();
    }

    private void UpdateRemovalState()
    {
        OnPropertyChanged(nameof(CanRemoveQueue));
        OnPropertyChanged(nameof(RemoveQueueCaption));
        OnPropertyChanged(nameof(RemoveQueueTip));
    }

    private void DropQueueChecks(Dictionary<string, QueueItem> checks, IEnumerable<string> ids)
    {
        var removed = ids.ToHashSet(StringComparer.Ordinal);
        foreach (var id in removed)
            checks.Remove(id);
        if (!ReferenceEquals(checks, QueueChecks))
            return;
        foreach (var row in QueueRows.Where(row => removed.Contains(row.Item.Id)))
            row.IsChecked = false;
        UpdateQueueSelection();
    }

    private async Task RefreshHiddenChecksAsync(string section, IEnumerable<string> visible, CancellationToken cancellation)
    {
        var checks = section == "completed" ? completedChecks : processingChecks;
        var visibleIds = visible.ToHashSet(StringComparer.Ordinal);
        var hidden = checks.Values.Where(item => !visibleIds.Contains(item.Id)).ToArray();
        // Failed targets from a historical batch may be superseded in the top-level queue.
        foreach (var batch in hidden.GroupBy(item => item.Kind == "failed_target" ? item.BatchId : null))
        {
            string scope = batch.Key is null ? "" : "&batch_id=" + Uri.EscapeDataString(batch.Key);
            foreach (var chunk in batch.Chunk(40))
            {
                string ids = string.Concat(chunk.Select(item => "&selected_id=" + Uri.EscapeDataString(item.Id)));
                var page = await client!.GetAsync<QueuePage>(
                    $"/api/v4/publication-queue?section={section}{scope}{ids}", cancellation);
                cancellation.ThrowIfCancellationRequested();
                var current = page.Items.ToDictionary(item => item.Id);
                foreach (var previous in chunk)
                {
                    if (!ReferenceEquals(checks.GetValueOrDefault(previous.Id), previous))
                        continue;
                    if (current.TryGetValue(previous.Id, out var item))
                        checks[item.Id] = item;
                    else
                        checks.Remove(previous.Id);
                }
            }
        }
        if (hidden.Length > 0)
            UpdateQueueSelection();
    }

    private async Task RecheckBulkScopeAsync()
    {
        var checks = QueueChecks;
        var initial = checks.Keys.ToHashSet(StringComparer.Ordinal);
        string section = queueSection;
        await RefreshHiddenChecksAsync(section, QueueRows.Select(row => row.Item.Id), CancellationToken.None);
        if (!IsQueue || section != queueSection || !initial.SetEquals(checks.Keys))
            throw new InvalidOperationException("勾选范围已变化，请核对当前勾选后再操作。");
    }

    [RelayCommand]
    private void ClearQueueChecks() => DropQueueChecks(QueueChecks, QueueChecks.Keys);

    private void UpdatePreviewVisibility()
    {
        OnPropertyChanged(nameof(CanShowExecutionPreview));
        OnPropertyChanged(nameof(IsExecutionPreviewVisible));
        OnPropertyChanged(nameof(ExecutionPreviewCaption));
    }

    [RelayCommand]
    private void ToggleExecutionPreview()
    {
        if (CanShowExecutionPreview && PreviewPage is not null)
            PreviewPage.IsOpen = !PreviewPage.IsOpen;
    }
    partial void OnCurrentQueueRowChanged(QueueRow? value)
    {
        OnPropertyChanged(nameof(CurrentQueueEntry));
        UpdateActionState();
    }
    partial void OnCurrentCatalogRowChanged(CatalogRow? value)
    {
        OnPropertyChanged(nameof(CanEditWork));
        OnPropertyChanged(nameof(HasRelatedPlans));
        OnPropertyChanged(nameof(CanArrange));
        UpdateReceiptSelection();
    }
    partial void OnChangingChanged(bool value) => UpdateActionState();

    private void UpdateActionState()
    {
        OnPropertyChanged(nameof(CanViewQueueSnapshot));
        OnPropertyChanged(nameof(CanEditQueue));
        OnPropertyChanged(nameof(CanCancelQueue));
        OnPropertyChanged(nameof(CanCancelCheckedQueue));
        OnPropertyChanged(nameof(CanContinueQueue));
        OnPropertyChanged(nameof(CanContinueCheckedQueue));
        OnPropertyChanged(nameof(QueueIssue));
        OnPropertyChanged(nameof(HasQueueIssue));
        OnPropertyChanged(nameof(CanEditWork));
        OnPropertyChanged(nameof(CanArrange));
        OnPropertyChanged(nameof(ContinueCaption));
        OnPropertyChanged(nameof(CanResolveQueue));
        OnPropertyChanged(nameof(CanOpenRejected));
        OnPropertyChanged(nameof(CanSetQueueSchedule));
        OnPropertyChanged(nameof(CanPublishMissedSchedule));
        OnPropertyChanged(nameof(CanCheckQueueFolder));
        UpdateReceiptSelection();
        UpdateRemovalState();
    }

    internal void DisplayQueue(QueuePage queue)
    {
        QueueCompleted = queue.Section == "completed";
        queueClaiming = queue.ClaimingEnabled;
        waitingForEditorCleanup = queue.Section == "processing" && queueClaiming && queue.WaitingForEditorCleanup;
        DisplayAccountOptions(queue);
        DisplayQueueFolders(queue.FolderPaths);
        string? selected = CurrentQueueRow?.Item.Id;
        QueueRows = queue.Items.Select(item =>
        {
            bool isChecked = QueueChecks.ContainsKey(item.Id);
            if (isChecked)
                QueueChecks[item.Id] = item;
            return new QueueRow(item, queueClaiming, queue.NextClaimAt) { IsChecked = isChecked };
        }).ToArray();
        SetCompletedHistory(queue.Groups is null ? null : queue);
        CurrentQueueRow = QueueRows.FirstOrDefault(row => row.Item.Id == selected);
        if (CurrentQueueRow is null && selected is null && IsBatchView && QueueIsProcessing)
            CurrentQueueRow = QueueRows.FirstOrDefault(row => row.Item.State is "paused" or "verify_submission" or "expired");
        UpdateActionState();
    }

    [RelayCommand]
    private void CheckQueuePage()
    {
        bool select = QueueRows.Any(row => !row.IsChecked);
        foreach (var row in QueueRows)
            row.IsChecked = select;
    }

    [RelayCommand]
    private Task RemoveQueueAsync() => ChangeAsync(async () =>
    {
        if (HasQueueChecks)
            await RecheckBulkScopeAsync();
        var checks = QueueChecks;
        var selection = RemovalTargets().ToArray();
        if (selection.Length == 0)
            return "请选择当前可移出的任务。";

        var items = new List<QueueActionResult>();
        int succeeded = 0, failed = 0;
        foreach (var group in selection.Chunk(500))
        {
            var result = await client!.WriteAsync<QueueBulkResult>(HttpMethod.Post, "/api/v4/publication-queue/remove", new
            {
                IdempotencyKey = RequestId(),
                Items = group.Select(item => new SelectedQueueEntry(item.Id, item.ControlRevision)).ToArray()
            });
            succeeded += result.Succeeded;
            failed += result.Failed;
            items.AddRange(result.Items);
        }
        DropQueueChecks(checks, items.Where(entry => entry.Ok).Select(entry => entry.Id));
        string summary = $"已移出 {succeeded} 项";
        return failed == 0 ? summary : $"{summary}，未移出 {failed} 项。\n" + string.Join("\n",
            items.Where(item => !item.Ok).Select(item =>
                $"{selection.FirstOrDefault(row => row.Id == item.Id)?.WorkLabel} · {item.Error}"));
    });

    [RelayCommand]
    private Task ContinueQueueAsync() => !CanContinueQueue ? Task.CompletedTask :
        CurrentQueueRow!.Permits("requeue-unsent")
            ? ActOnQueueAsync("requeue-unsent", "已按原账号和安排重新入队，选择新任务后可手动开始。")
            : ActOnQueueAsync("start", "已继续本条任务。");

    [RelayCommand]
    private Task ContinueCheckedQueueAsync() => ChangeAsync(async () =>
    {
        if (!CanDispatch)
            return DispatchNotice;
        await RecheckBulkScopeAsync();
        var selected = QueueChecks.Values.ToArray();
        var eligible = selected.Where(CanStart).ToArray();
        if (eligible.Length == 0)
            return "请勾选待开始或能继续的任务。";

        var messages = new List<string>();
        int succeeded = 0, failed = 0;
        foreach (var group in eligible.Chunk(500))
        {
            var result = await client!.WriteAsync<QueueBulkResult>(HttpMethod.Post, "/api/v2/publication-plans/batch/start", new
            {
                IdempotencyKey = RequestId(),
                OnlyIfClaimingStopped = !queueClaiming,
                Items = group.Select(item => new SelectedQueueEntry(item.Id, item.ControlRevision)).ToArray()
            });
            succeeded += result.Succeeded;
            failed += result.Failed;
            messages.AddRange(result.Items.Where(item => !item.Ok).Select(item =>
                $"{eligible.FirstOrDefault(row => row.Id == item.Id)?.WorkLabel} · {item.Error}"));
        }
        string summary = $"已继续 {succeeded} 条，跳过 {selected.Length - eligible.Length} 条，失败 {failed} 条。";
        return messages.Count == 0 ? summary : summary + "\n" + string.Join("\n", messages);
    });

    [RelayCommand]
    private Task CancelQueueAsync() => CanCancelQueue ? ActOnQueueAsync("cancel", "已请求取消本条任务。") : Task.CompletedTask;

    [RelayCommand]
    private async Task CancelCheckedQueueAsync()
    {
        BatchActionReport? report = null;
        await ChangeAsync(async () =>
        {
            await RecheckBulkScopeAsync();
            var checks = QueueChecks;
            var selected = checks.Values.ToArray();
            if (selected.Length == 0)
                return "请勾选要取消的任务。";
            var items = new List<QueueActionResult>();
            int succeeded = 0, skipped = 0, failed = 0;
            foreach (var group in selected.Chunk(500))
            {
                var result = await client!.WriteAsync<QueueCancelResult>(HttpMethod.Post, "/api/v4/publication-queue/cancel", new
                {
                    IdempotencyKey = RequestId(),
                    Items = group.Select(item => new SelectedQueueEntry(item.Id, item.ControlRevision)).ToArray()
                });
                succeeded += result.Succeeded;
                skipped += result.Skipped;
                failed += result.Failed;
                items.AddRange(result.Items);
            }
            DropQueueChecks(checks, items.Where(item => item.Ok || item.Skipped).Select(item => item.Id));
            var byId = items.ToDictionary(item => item.Id, StringComparer.Ordinal);
            var rows = selected.Select(item => CancellationReportRow(item, byId.GetValueOrDefault(item.Id))).ToArray();
            report = new("取消结果", $"已处理取消 {succeeded} 条，跳过 {skipped} 条，失败 {failed} 条。", rows);
            return report.Summary;
        });
        if (report is not null && ShowBatchActionReport is { } showReport)
            await showReport(report);
    }

    private static BatchActionReportRow CancellationReportRow(QueueItem requested, QueueActionResult? result)
    {
        if (result is null)
            return new(requested.WorkLabel, requested.AccountName, "结果未返回", "请检查队列中的当前状态。");
        string outcome = result switch
        {
            { Skipped: true } => "已跳过",
            { Ok: false } => "失败",
            { Status: "cancelled" } => "已取消",
            { Status: "reconciling" } => "待核对",
            _ => "取消请求已受理"
        };
        string reason = result.Status == "cancelled" && result.Ok ? "保留在队列中"
            : result.Error ?? result.Message ?? "";
        return new(requested.WorkLabel, requested.AccountName, outcome, reason);
    }

    [RelayCommand]
    private Task ResolveQueueAsync()
    {
        if (!CanResolveQueue || ShowReconciliation is null || CurrentQueueRow is not { Item.ControlRevision: { } revision } row)
            return Task.CompletedTask;
        var item = row.Item;
        return ChangeAsync(async () =>
        {
            Func<Task>? open = item is { PlatformId: "douyin", AccountId.Length: 32 }
                ? async () => await client!.WriteAsync<ActionResult>(HttpMethod.Post, $"/api/v2/accounts/{item.AccountId}/open-creator", new { })
                : null;
            Func<ConfirmReceivedRequest, Task>? confirmReceived = row.Permits("confirm-received")
                ? async request => await client!.WriteAsync<ActionResult>(HttpMethod.Post,
                    $"/api/v4/publication-queue/{item.Id}/confirm-received", request)
                : null;
            var dialog = new PublicationReconciliationViewModel(row.Work, row.Account, row.Problem, revision, open,
                async request => await client!.WriteAsync<ActionResult>(HttpMethod.Post,
                    $"/api/v2/publication-plans/{item.Id}/resolve-not-submitted", request),
                accountId: item.AccountId, confirmReceived: confirmReceived);
            if (!await ShowReconciliation(dialog))
                return "";
            return dialog.ConfirmedReceived ? "已登记平台接收。这条稿件已移入「已完成」。" : "已核实未发布。需要重试时，在队列选择本条并点击「重新入队」。";
        });
    }

    [RelayCommand]
    private Task OpenRejectedAsync()
    {
        if (!CanOpenRejected)
            return Task.CompletedTask;
        var item = CurrentQueueRow!.Item;
        return ChangeAsync(async () =>
        {
            var result = await client!.WriteAsync<ActionResult>(HttpMethod.Post, $"/api/v4/accounts/{item.AccountId}/open-rejected",
                new { TaskId = item.Id });
            return result.Message ?? "已打开创作者后台的未通过作品。";
        });
    }

    [RelayCommand]
    private Task SetQueueScheduleAsync()
    {
        if (!CanSetQueueSchedule || ShowQueueSchedule is null || CurrentQueueRow is not { Item.ControlRevision: { } revision } row)
            return Task.CompletedTask;
        var item = row.Item;
        return ChangeAsync(async () =>
        {
            var window = await client!.GetAsync<PublicationScheduleWindow>("/api/v4/publication-window");
            var dialog = new QueueScheduleViewModel(row.Work, row.Account, item.Publication, item.LocalDueAt, window, revision,
                async request => await client.WriteAsync<ActionResult>(HttpMethod.Post,
                    $"/api/v2/publication-plans/{item.Id}/configure-schedule", request));
            return await ShowQueueSchedule(dialog) ? "已保存执行方式，可手动开始本条。" : "";
        });
    }

    private Task ActOnQueueAsync(string action, string message)
    {
        var item = CurrentQueueRow!.Item;
        bool onlyIfStopped = action == "start" && !queueClaiming;
        return ChangeAsync(async () =>
        {
            await SendQueueActionAsync(item, action, onlyIfStopped);
            return message;
        });
    }

    [RelayCommand]
    private Task PublishMissedScheduleAsync()
    {
        if (!CanPublishMissedSchedule || ConfirmAction is not { } confirm || CurrentQueueRow is not { } row)
            return Task.CompletedTask;
        var item = row.Item;
        bool onlyIfStopped = !queueClaiming;
        string originalTime = QueueRow.TimeLabel(item.LocalDueAt);
        return ChangeAsync(async () =>
        {
            if (!await confirm("立即补发", $"作品「{row.Work}」\n账号「{row.Account}」\n原定北京时间 {originalTime}。\n确认后，这条稿件将进入立即发布队列。", "立即补发"))
                return "";
            try
            {
                await SendQueueActionAsync(item, "publish-now", onlyIfStopped);
                return "已安排本条立即补发。";
            }
            catch (Exception error) when (error is HttpRequestException or JsonException or OperationCanceledException)
            {
                return "补发结果暂未返回，请核对本条任务状态。";
            }
            finally
            {
                await LoadAsync();
            }
        }, refresh: false);
    }

    private Task<ActionResult> SendQueueActionAsync(QueueItem item, string action, bool onlyIfStopped) =>
        client!.WriteAsync<ActionResult>(HttpMethod.Post, $"/api/v2/publication-plans/{item.Id}/{action}", new
        {
            ExpectedRevision = item.ControlRevision,
            IdempotencyKey = RequestId(),
            OnlyIfClaimingStopped = onlyIfStopped
        });

    [RelayCommand]
    private Task EditQueueAsync()
    {
        if (!CanEditQueue || ShowEditor is null)
            return Task.CompletedTask;
        var item = CurrentQueueRow!.Item;
        return ChangeAsync(async () =>
        {
            string path = $"/api/v4/publication-queue/{item.Id}";
            var session = await client!.WriteAsync<QueueEdit>(HttpMethod.Post, path + "/begin-edit", new
            {
                ExpectedRevision = item.ControlRevision,
                IdempotencyKey = RequestId()
            });
            await LoadAsync();
            var requests = new EditorRequests();
            using var editor = new WorkEditorViewModel(session.Work, $"{item.AccountName} · 本条已暂停，保存后可手动继续。", async changes =>
            {
                await client.WriteAsync<QueueEdit>(HttpMethod.Post, path + "/save-edit", new
                {
                    ExpectedRevision = session.ControlRevision,
                    ExpectedWorkRevision = session.WorkRevision,
                    IdempotencyKey = requests.For(changes),
                    Changes = changes
                });
            }, client: client);
            return await ShowEditor(editor) ? "作品库与本条任务已保存，可手动继续本条。" : "本条任务已暂停。";
        });
    }

    [RelayCommand]
    private Task EditWorkAsync()
    {
        if (!CanEditWork || ShowEditor is null)
            return Task.CompletedTask;
        string path = $"/api/v2/works/{CurrentCatalogRow!.Id}";
        return ChangeAsync(async () =>
        {
            var workTask = client!.GetAsync<WorkItem>(path);
            var windowTask = client.GetAsync<PublicationScheduleWindow>("/api/v4/publication-window");
            await Task.WhenAll(workTask, windowTask);
            var work = await workTask;
            var requests = new EditorRequests();
            using var editor = new WorkEditorViewModel(work, "", async changes =>
            {
                await client.WriteAsync<ActionResult>(HttpMethod.Patch, path, changes.ForLibrary(work.Revision, requests.For(changes)));
            }, await windowTask, client);
            return await ShowEditor(editor) ? "作品已保存。" : "";
        });
    }

    private async Task ChangeAsync(Func<Task<string>> action, bool refresh = true)
    {
        if (client is null || Changing)
            return;
        Changing = true;
        ActionMessage = "";
        try
        {
            ActionMessage = await action();
        }
        catch (InvalidOperationException error)
        {
            ActionMessage = error.Message;
        }
        catch (Exception error) when (error is HttpRequestException or JsonException or OperationCanceledException)
        {
            ActionMessage = refresh ? "操作结果暂未返回，正在刷新任务状态。" : "暂时无法读取所选记录，请重试。";
        }
        finally
        {
            if (refresh)
                await LoadAsync();
            Changing = false;
        }
    }

    private static string RequestId() => Guid.NewGuid().ToString("N");

    private sealed class EditorRequests
    {
        private readonly Dictionary<string, string> byChanges = new(StringComparer.Ordinal);

        public string For(WorkChanges changes)
        {
            string content = JsonSerializer.Serialize(changes);
            if (!byChanges.TryGetValue(content, out string? request))
                byChanges.Add(content, request = RequestId());
            return request;
        }
    }
}
