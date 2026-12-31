using System.ComponentModel;
using CommunityToolkit.Mvvm.Input;

namespace Xuzuo.Desktop;

internal sealed record LibraryDragSelection(int Revision, CatalogRow[] Works, LibraryFolderNode? Folder = null);

internal sealed partial class ShellViewModel
{
    private readonly HashSet<string> checkedWorks = new(StringComparer.Ordinal);
    private bool checkingWorks;

    private int HiddenWorkChecks => checkedWorks.Count == 0 ? 0 : checkedWorks.Count - Rows.Count(row => row.IsChecked);
    public bool HasWorkSelection => checkedWorks.Count > 0;
    public string WorkSelection => $"已勾选 {checkedWorks.Count} 条" +
        (HiddenWorkChecks is > 0 and var hidden ? $"（{hidden} 条不在当前结果）" : "");
    public string RecycleWorkCaption => checkedWorks.Count > 0 ? $"回收所选 {checkedWorks.Count} 条" : "回收本条";
    public bool CanArrange => CanDispatch && !Changing && (checkedWorks.Count > 0 || CurrentCatalogRow?.Id is not null || pendingArrangement is not null);
    public string ArrangeCaption => pendingArrangement is null ? "发布作品" : "继续确认上次发布";
    public bool HasPendingArrangement => pendingArrangement is not null;
    public bool IsBatchView => queueBatch is not null;

    internal Func<PublicationArrangementViewModel, Task<PublicationArrangement?>>? ShowArrangement { get; set; }
    internal Func<IEnumerable<FolderDestination>, Task<FolderDestination?>>? ChooseDestination { get; set; }
    internal Func<BatchEditViewModel, Task<bool>>? ShowBatchEditor { get; set; }
    internal Func<MergeWorksViewModel, Task<WorkMergeResult?>>? ShowMergeWorks { get; set; }
    private PublicationArrangement? pendingArrangement;

    private void SetCatalogRows(CatalogRow[] loaded)
    {
        foreach (var row in sourceRows)
            row.PropertyChanged -= CatalogChecked;
        sourceRows = loaded;
        var checks = IsWorks ? checkedWorks : checkedReceipts;
        checks.IntersectWith(sourceRows.Select(row => row.Id ?? ""));
        foreach (var row in sourceRows)
        {
            row.IsChecked = row.Id is not null && checks.Contains(row.Id);
            row.PropertyChanged += CatalogChecked;
        }
        if (IsWorks)
            UpdateWorkSelection();
    }

    private void CatalogChecked(object? sender, PropertyChangedEventArgs args)
    {
        if (!IsCatalog || args.PropertyName != nameof(CatalogRow.IsChecked) || sender is not CatalogRow { Id: { } id } row)
            return;
        var checks = IsWorks ? checkedWorks : checkedReceipts;
        if (row.IsChecked)
            checks.Add(id);
        else
            checks.Remove(id);
        if (IsWorks && !checkingWorks)
            UpdateWorkSelection();
        else if (IsReceipts && !checkingReceipts)
            UpdateReceiptSelection();
    }

    private void UpdateWorkSelection()
    {
        OnPropertyChanged(nameof(HasWorkSelection));
        OnPropertyChanged(nameof(WorkSelection));
        OnPropertyChanged(nameof(RecycleWorkCaption));
        OnPropertyChanged(nameof(CanArrange));
        OnPropertyChanged(nameof(ArrangeCaption));
        OnPropertyChanged(nameof(HasPendingArrangement));
    }

    private async Task RecoverArrangementAsync(CancellationToken cancellation = default)
    {
        var previous = await client!.GetAsync<PendingArrangement>("/api/v4/native-arrangements/pending", cancellation);
        cancellation.ThrowIfCancellationRequested();
        pendingArrangement ??= previous.Arrangement;
        UpdateWorkSelection();
    }

    [RelayCommand]
    private void SelectWorkResults() => ApplyWorkChecks(Rows, Rows.Any(row => !row.IsChecked));

    [RelayCommand]
    private void ClearWorkSelection() => ApplyWorkChecks(sourceRows, false);

    private void ApplyWorkChecks(CatalogRow[] rows, bool selected)
    {
        checkingWorks = true;
        try
        {
            foreach (var row in rows)
                row.IsChecked = selected;
        }
        finally { checkingWorks = false; }
        UpdateWorkSelection();
    }

    [RelayCommand]
    private Task ClearBatchViewAsync()
    {
        queueBatch = null;
        queueOffset = 0;
        ResetCompletedHistory();
        OnPropertyChanged(nameof(IsBatchView));
        return LoadAsync();
    }

    [RelayCommand]
    private Task ArrangeAsync() => ChangeAsync(async () =>
    {
        if (!CanDispatch)
            return DispatchNotice.Length > 0 ? DispatchNotice : "还未连接投稿执行器。";
        if (pendingArrangement is null)
        {
            if (ShowArrangement is null)
                return "";
            var selection = SelectedWorks();
            if (selection.Length == 0)
                return "请选择要发布的作品。";
            var accountRead = client!.GetAsync<ItemsResponse<AccountItem>>("/api/v2/accounts");
            var restrictionRead = ReadArrangementRestrictionsAsync(selection);
            await Task.WhenAll(accountRead, restrictionRead);
            var accounts = await accountRead;
            var accountOptions = accounts.Items.Where(account => account.Status == "active").Select(account =>
                new PublicationAccountOption(account.Id, account.Identity?.Handle is { Length: > 0 } handle
                    ? $"{account.Name} · {handle}" : account.Name)).ToArray();
            if (accountOptions.Length == 0)
                return "请先在账号管理中添加并启用发布账号。";
            var works = selection.Select(row => new PublicationWorkOption(row.Id!, row.Name, row.Revision, row.Schedule, row.Tags));
            var restrictions = await restrictionRead;
            var arrangement = new PublicationArrangementViewModel(works, accountOptions, restrictions.Items, restrictions.Unavailable);
            pendingArrangement = await ShowArrangement(arrangement);
            if (pendingArrangement is null)
            {
                if (arrangement.RequestedExistingPlan is not { } existing)
                    return "";
                var account = accountOptions.Single(option => option.Id == existing.AccountId);
                await OpenRelatedPlansAsync(existing.WorkId, new(existing.AccountId, account.Label));
                CurrentQueueRow = QueueRows.FirstOrDefault(row => row.Item.Id == existing.TaskId);
                return CurrentQueueRow is null ? "原计划状态已变化，请在发布队列查看。" : "已定位原计划。";
            }
            UpdateWorkSelection();
        }

        try
        {
            await client!.WriteAsync<ActionResult>(HttpMethod.Post, "/api/v4/native-arrangements", pendingArrangement);
        }
        catch (ServiceException error) when (error.Code == "native_arrangement_pending")
        {
            pendingArrangement = null;
            await RecoverArrangementAsync();
            return "上一次投稿确认仍待核对。请先继续上次发布。";
        }

        int added = 0;
        int failed = 0;
        foreach (var request in pendingArrangement.Requests())
        {
            var result = await client!.WriteAsync<ArrangementResult>(HttpMethod.Post, "/api/v3/publication-batches", request);
            added += result.Succeeded;
            failed += result.Failed;
        }
        await client!.WriteAsync<ActionResult>(HttpMethod.Post,
            $"/api/v4/native-arrangements/{pendingArrangement.OperationId}/acknowledge", new { });
        SetQueueWorkScope(null);
        queueBatch = pendingArrangement.OperationId;
        pendingArrangement = null;
        ClearWorkSelection();
        queueSection = "processing";
        if (IsQueue)
            queueOffset = 0;
        else
        {
            Navigate("queue");
            await NavigationLoad;
        }
        return failed == 0 ? $"本批已入队 {added} 条。" : $"本批已入队 {added} 条，{failed} 条需处理。";
    });

    private async Task<(PublicationPairRestriction[] Items, bool Unavailable)> ReadArrangementRestrictionsAsync(CatalogRow[] selection)
    {
        var result = new List<PublicationPairRestriction>();
        try
        {
            foreach (var batch in selection.Chunk(500))
            {
                string query = string.Join('&', batch.Select(row => "work_id=" + Uri.EscapeDataString(row.Id!)));
                var response = await client!.GetAsync<ItemsResponse<PublicationPairRestriction>>(
                    "/api/v4/native-arrangements/restrictions?" + query);
                result.AddRange(response.Items);
            }
            return (result.ToArray(), false);
        }
        catch (Exception error) when (error is HttpRequestException or System.Text.Json.JsonException or OperationCanceledException or InvalidOperationException)
        {
            return (result.ToArray(), true);
        }
    }

    private CatalogRow[] SelectedWorks() => checkedWorks.Count > 0
        ? sourceRows.Where(row => row.Id is not null && checkedWorks.Contains(row.Id)).ToArray()
        : CurrentCatalogRow is { Id: not null } row ? [row] : [];

    [RelayCommand]
    private Task BatchEditAsync() => ChangeAsync(async () =>
    {
        if (ShowBatchEditor is null)
            return "";
        var selection = SelectedWorks();
        if (selection.Length == 0)
            return "请选择要批量编辑的作品。";
        var selected = await LoadSelectedWorksAsync(selection);
        var choices = selected.Select(work => new BatchEditWork(work.Id, WorkName(work), work.Revision, work.Title,
            work.CategoryPath, work.Assets?.SelectMany(asset => new[] { asset.SourceReference, asset.SourceRelativePath, asset.Name })
                .OfType<string>().Distinct().ToArray())).ToArray();
        bool saved = await ShowBatchEditor(new BatchEditViewModel(client!, choices));
        return saved ? "已刷新批量编辑结果。" : "";
    });

    [RelayCommand]
    private Task MergeWorksAsync() => ChangeAsync(async () =>
    {
        if (ShowMergeWorks is null)
            return "";
        var selection = SelectedWorks();
        if (selection.Length < 2 || selection.Any(row => row.Detail != "图文" || row.Locked))
            return "请选择两条或更多可编辑的图文作品。";
        var works = LoadSelectedWorksAsync(selection);
        var schedule = client!.GetAsync<PublicationScheduleWindow>("/api/v4/publication-window");
        await Task.WhenAll(works, schedule);
        var editor = new MergeWorksViewModel(await works, await schedule,
            request => client.WriteAsync<WorkMergeResult>(HttpMethod.Post, "/api/v2/works/merge", request));
        var result = await ShowMergeWorks(editor);
        return result is null ? "" : "已创建合并图文，原作品仍在原目录。";
    });

    private async Task<WorkItem[]> LoadSelectedWorksAsync(CatalogRow[] selection)
    {
        var works = await client!.GetAsync<ItemsResponse<WorkItem>>("/api/v2/works");
        var index = works.Items.ToDictionary(work => work.Id);
        if (selection.Any(row => row.Id is null || !index.TryGetValue(row.Id, out var work) || work.Revision != row.Revision))
            throw new InvalidOperationException("所选作品已变化，请刷新后重新确认。");
        return selection.Select(row => index[row.Id!]).ToArray();
    }

    [RelayCommand]
    private Task MoveWorksAsync() => ChangeAsync(async () =>
    {
        var selection = SelectedWorks();
        if (selection.Length == 0 || ChooseDestination is null)
            return "请选择要移动的作品。";
        var editable = selection.Where(row => !row.Locked).ToArray();
        if (editable.Length == 0)
            return "所选作品由发布队列锁定。";
        var folders = WorksFolderTree.Roots.SelectMany(Descendants)
            .Where(folder => folder.FolderId is not null).Select(folder => new FolderDestination(folder.FolderId, folder.Breadcrumb));
        var destination = await ChooseDestination(new[] { new FolderDestination(null, "未分类") }.Concat(folders));
        if (destination is null)
            return "";

        int revision = WorksFolderTree.Revision;
        foreach (var group in editable.Chunk(500))
        {
            var result = await WriteLibraryMoveAsync("move_works", destination.Id, group.Select(row => row.Id!).ToArray(), revision);
            revision = result.Revision;
        }
        int skipped = selection.Length - editable.Length;
        return $"已移动 {editable.Length} 条作品到「{destination.Path}」。" + (skipped == 0 ? "" : $"已跳过 {skipped} 条锁定作品。");
    });

    private bool CanOrganizeLibrary => IsWorks && !Changing && WorksFolderTree is { CanManage: true, Changing: false, Revision: > 0 };

    internal LibraryDragSelection? BeginLibraryDrag(object source)
    {
        if (!CanOrganizeLibrary)
            return null;
        if (source is LibraryFolderNode { FolderId: not null } folder && WorksFolderTree.Contains(folder))
            return new(WorksFolderTree.Revision, [], folder);
        if (source is not CatalogRow { Id: not null } row || !Rows.Contains(row))
            return null;
        var selection = row.IsChecked ? Rows.Where(item => item.IsChecked && item.Id is not null).ToArray() : [row];
        if (selection.Any(item => item.Locked))
        {
            ActionMessage = "所选作品中有发布计划锁定的条目，请取消勾选后再拖动。";
            return null;
        }
        return new(WorksFolderTree.Revision, selection);
    }

    internal bool CanDropLibraryItems(LibraryDragSelection selection, LibraryFolderNode target)
    {
        var folder = selection.Folder;
        if (!CanOrganizeLibrary || selection.Revision != WorksFolderTree.Revision ||
            !WorksFolderTree.IsMoveDestination(target, forFolder: folder is not null))
            return false;
        if (folder is not null)
            return WorksFolderTree.Contains(folder) && !target.Path.AsSpan().StartsWith(folder.Path) &&
                !target.Path.AsSpan().SequenceEqual(folder.Path.AsSpan(0, folder.Path.Length - 1));
        return selection.Works.Any(row => row.FolderId != target.FolderId);
    }

    internal Task DropLibraryItemsAsync(LibraryDragSelection selection, LibraryFolderNode target)
    {
        if (!CanDropLibraryItems(selection, target))
            return Task.CompletedTask;

        return ChangeAsync(async () =>
        {
            if (selection.Folder is { FolderId: { } folder })
            {
                await WriteLibraryMoveAsync("move_folders", target.FolderId, [folder], selection.Revision);
                return $"已将「{selection.Folder.Name}」移到「{target.Breadcrumb}」。";
            }
            var works = selection.Works.Where(row => row.FolderId != target.FolderId).Select(row => row.Id!).ToArray();
            int revision = selection.Revision;
            foreach (var group in works.Chunk(500))
            {
                var result = await WriteLibraryMoveAsync("move_works", target.FolderId, group, revision);
                revision = result.Revision;
            }
            return $"已移动 {works.Length} 条作品到「{target.Breadcrumb}」。";
        });
    }

    private Task<LibraryFolderChangeResult> WriteLibraryMoveAsync(string operation, string? destination, string[] ids, int revision) =>
        client!.WriteAsync<LibraryFolderChangeResult>(HttpMethod.Post, "/api/v2/library/organize", new
        {
            Operation = operation, ParentId = destination, Ids = ids, ExpectedRevision = revision, IdempotencyKey = RequestId()
        });

    private static IEnumerable<LibraryFolderNode> Descendants(LibraryFolderNode node)
    {
        yield return node;
        foreach (var child in node.Children.SelectMany(Descendants))
            yield return child;
    }
}
