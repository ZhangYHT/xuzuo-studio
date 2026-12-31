using System.Globalization;
using System.Text.Json;
using CommunityToolkit.Mvvm.ComponentModel;
using CommunityToolkit.Mvvm.Input;

namespace Xuzuo.Desktop;

internal sealed record LibraryFolderItem(string Id, string? ParentId, string Name, int Position);
internal sealed record LibraryFolderSnapshot(LibraryFolderItem[] Items, int Revision);
internal sealed record LibraryFolderChangeResult(string? Id, int Revision);
internal sealed record LibraryBulkChangeResult(int Revision, int? Count = null, int? RecycledFolderCount = null,
    int? RecycledWorkCount = null);

internal sealed partial class LibraryFolderNode(
    string key, string name, string? folderId, string[] path, LibraryFolderNode[] children, bool expanded) : ObservableObject
{
    public string Key { get; } = key;
    public string Name { get; } = name;
    public string? FolderId { get; } = folderId;
    public string[] Path { get; } = path;
    public LibraryFolderNode[] Children { get; } = children;
    public string Breadcrumb => Path.Length == 0 ? Name : string.Join(" / ", Path);
    public bool IsSelectable => FolderId is not null;
    public bool HasCount => Count is not null;
    [ObservableProperty] private bool isExpanded = expanded;
    [ObservableProperty] private bool isSelected;
    [ObservableProperty] private bool isVisible = true;
    [ObservableProperty] private int? count;

    partial void OnCountChanged(int? value) => OnPropertyChanged(nameof(HasCount));
}

internal sealed partial class LibraryFoldersViewModel : ObservableObject
{
    private const string RootKey = "all";
    private const string UnfiledKey = "unfiled";
    private static readonly CompareInfo FolderNames = CultureInfo.GetCultureInfo("zh-CN").CompareInfo;
    private static readonly IComparer<string> DisplayOrder = Comparer<string>.Create((left, right) =>
    {
        int result = FolderNames.Compare(left, right, CompareOptions.NumericOrdering);
        return result != 0 ? result : StringComparer.Ordinal.Compare(left, right);
    });
    private readonly WorkspaceClient? client;
    private readonly string rootTitle;
    private Dictionary<string, LibraryFolderNode> nodes = new(StringComparer.Ordinal);
    private IReadOnlyDictionary<string, int>? nodeCounts;
    private (string Id, string? ParentId, string Name, int Position)[] loadedFolders = [];
    private int loadedFolderRevision = -1;
    private string[] loadedReceiptPaths = [];
    private readonly Dictionary<(string Operation, int Revision, string Key, string? Name), string> pending = new();
    private string? preferSelection;

    public bool Historical { get; }
    public bool ShowVisibilityButton { get; }
    public bool CanManage => !Historical && client is not null;
    public bool CanCreate => CanManage && !Changing && Revision > 0 && Selected?.Key != UnfiledKey;
    public bool CanEdit => CanManage && !Changing && Revision > 0 && Selected?.FolderId is not null;
    public string VisibilityCaption => ShowFolders ? "隐藏目录" : "显示目录";
    public string FolderSummary => $"目录 · {nodes.Values.Count(node => node.Key != RootKey && node.Key != UnfiledKey)}";
    public string FolderHint => "点击目录筛选作品";
    public bool HasFilter => Filter.Length > 0;
    public bool HasMessage => Message.Length != 0;
    public event Action? SelectionChanged;
    internal Func<Task>? RefreshAfterMutation { get; set; }

    internal bool Contains(LibraryFolderNode node) => ReferenceEquals(nodes.GetValueOrDefault(node.Key), node);

    internal bool IsMoveDestination(LibraryFolderNode node, bool forFolder) => Contains(node) &&
        (node.FolderId is not null || node.Key == (forFolder ? RootKey : UnfiledKey));

    private readonly List<LibraryFolderNode> chosen = [];
    private LibraryFolderNode? anchor;

    [ObservableProperty] private LibraryFolderNode[] roots = [];
    [ObservableProperty] private LibraryFolderNode[] selectedNodes = [];
    [ObservableProperty] private LibraryFolderNode? selected;
    [ObservableProperty] private bool showFolders = true;
    [ObservableProperty] private bool includeDescendants = true;
    [ObservableProperty] private bool changing;
    [ObservableProperty] private int revision;
    [ObservableProperty] private string message = "";
    [ObservableProperty] private string filter = "";

    public LibraryFoldersViewModel(bool historical = false, WorkspaceClient? client = null, string? rootTitle = null,
        bool showVisibilityButton = true)
    {
        Historical = historical;
        ShowVisibilityButton = showVisibilityButton;
        this.client = client;
        this.rootTitle = rootTitle ?? (historical ? "全部记录" : "全部作品");
        Replace([]);
    }

    public int SelectionCount => SelectedNodes.Length;
    public bool HasMultiSelection => SelectedNodes.Length > 1;
    public string SelectionCaption => SelectedNodes.Length <= 1 ? "" : $"已选 {SelectedNodes.Length} 个文件夹";
    public bool CanBulk => CanManage && !Changing && Revision > 0 && SelectedNodes.Length > 1;

    partial void OnSelectedChanged(LibraryFolderNode? value)
    {
        if (value is not null && Contains(value))
        {
            chosen.Clear();
            chosen.Add(value);
            anchor = value;
            ApplySelection();
        }
        UpdateCommands();
        SelectionChanged?.Invoke();
    }

    partial void OnSelectedNodesChanged(LibraryFolderNode[] value)
    {
        OnPropertyChanged(nameof(SelectionCount));
        OnPropertyChanged(nameof(HasMultiSelection));
        OnPropertyChanged(nameof(SelectionCaption));
        UpdateCommands();
    }

    partial void OnFilterChanged(string value)
    {
        OnPropertyChanged(nameof(HasFilter));
        UpdateVisibility();
    }

    private void ApplySelection()
    {
        foreach (var node in nodes.Values)
            node.IsSelected = chosen.Contains(node);
        if (!SelectedNodes.SequenceEqual(chosen))
            SelectedNodes = [.. chosen];
    }

    /// <summary>Ctrl toggles one folder; Shift selects the visible range from the anchor.</summary>
    internal void ClickNode(LibraryFolderNode node, bool toggle, bool range)
    {
        if (!Contains(node) || !CanManage || Changing || node.FolderId is null)
            return;
        if (toggle)
        {
            chosen.RemoveAll(candidate => !candidate.IsSelectable);
            if (!chosen.Remove(node))
                chosen.Add(node);
            anchor = node;
        }
        else if (range && anchor is { IsSelectable: true })
        {
            var order = VisibleNodes().Where(candidate => candidate.IsSelectable).ToList();
            int from = order.IndexOf(anchor), to = order.IndexOf(node);
            if (from < 0 || to < 0)
                return;
            chosen.Clear();
            chosen.AddRange(order.Skip(Math.Min(from, to)).Take(Math.Abs(to - from) + 1));
        }
        else
        {
            SelectSingle(node);
            return;
        }
        ApplySelection();
    }

    /// <summary>A plain click collapses the multi-selection back to one folder.</summary>
    internal void SelectSingle(LibraryFolderNode node)
    {
        if (!Contains(node))
            return;
        chosen.Clear();
        chosen.Add(node);
        anchor = node;
        ApplySelection();
        Selected = node;
    }

    internal void ClearSelection()
    {
        chosen.Clear();
        if (Selected is not null)
            chosen.Add(Selected);
        ApplySelection();
    }

    [RelayCommand]
    private void ClearFilter() => Filter = "";

    private void UpdateVisibility()
    {
        if (nodes.Count == 0)
            return;
        string query = Filter.Trim();
        if (query.Length == 0)
        {
            foreach (var node in nodes.Values)
                node.IsVisible = true;
            return;
        }
        bool Visit(LibraryFolderNode node)
        {
            bool descendant = false;
            foreach (var child in node.Children)
                descendant |= Visit(child);
            bool self = node.Key != RootKey &&
                (node.Name.Contains(query, StringComparison.OrdinalIgnoreCase) ||
                 node.Breadcrumb.Contains(query, StringComparison.OrdinalIgnoreCase));
            node.IsVisible = node.Key == RootKey || self || descendant;
            if (descendant)
                node.IsExpanded = true;
            return node.IsVisible;
        }
        foreach (var root in Roots)
            Visit(root);
    }

    private IEnumerable<LibraryFolderNode> VisibleNodes(LibraryFolderNode node)
    {
        yield return node;
        if (!node.IsExpanded)
            yield break;
        foreach (var child in node.Children)
            foreach (var item in VisibleNodes(child))
                yield return item;
    }

    private IEnumerable<LibraryFolderNode> VisibleNodes() => Roots.SelectMany(VisibleNodes);

    internal IEnumerable<FolderDestination> MoveDestinations()
    {
        var blocked = new HashSet<string>(StringComparer.Ordinal);
        foreach (var node in chosen)
        {
            blocked.Add(node.Key);
            foreach (var child in node.Children.SelectMany(AllNodes))
                blocked.Add(child.Key);
        }
        yield return new FolderDestination(null, rootTitle);
        foreach (var node in Roots.SelectMany(AllNodes))
        {
            if (node.FolderId is null || blocked.Contains(node.Key))
                continue;
            yield return new FolderDestination(node.FolderId, node.Breadcrumb);
        }
    }

    private static IEnumerable<LibraryFolderNode> AllNodes(LibraryFolderNode node) =>
        new[] { node }.Concat(node.Children.SelectMany(AllNodes));

    internal Task BulkRemoveAsync() => BulkChangeAsync("remove_folders",
        new() { ["ids"] = FolderIds() },
        outcome => $"已回收 {outcome.RecycledFolderCount ?? 0} 个文件夹" +
                   (outcome.RecycledWorkCount is > 0 and var works ? $"、{works} 条作品" : "") + "。");

    internal Task BulkRenameAsync(string mode, string value, string search, string replacement)
    {
        var rule = new Dictionary<string, object?> { ["mode"] = mode };
        if (mode == "replace")
        {
            rule["search"] = search;
            rule["replacement"] = replacement;
        }
        else
        {
            rule["value"] = value;
        }
        return BulkChangeAsync("rename_folders", new() { ["ids"] = FolderIds(), ["rule"] = rule },
            outcome => $"已重命名 {outcome.Count ?? 0} 个文件夹。");
    }

    internal Task BulkMoveAsync(string? parentId) => BulkChangeAsync("move_folders",
        new() { ["ids"] = FolderIds(), ["parent_id"] = parentId },
        _ => $"已移动 {chosen.Count} 个文件夹。");

    private string[] FolderIds() => chosen.Where(node => node.FolderId is not null).Select(node => node.FolderId!).ToArray();

    private async Task BulkChangeAsync(string operation, Dictionary<string, object?> fields,
        Func<LibraryBulkChangeResult, string> describe)
    {
        if (!CanBulk || client is null)
            return;
        Changing = true;
        Message = "";
        var payload = new Dictionary<string, object?>
        {
            ["operation"] = operation,
            ["expected_revision"] = Revision,
            ["idempotency_key"] = Guid.NewGuid().ToString("N")
        };
        foreach (var pair in fields)
            payload[pair.Key] = pair.Value;
        try
        {
            var outcome = await client.WriteAsync<LibraryBulkChangeResult>(HttpMethod.Post, "/api/v2/library/organize", payload);
            chosen.Clear();
            if (RefreshAfterMutation is { } refresh)
                await refresh();
            else
            {
                var updated = await client.GetAsync<LibraryFolderSnapshot>("/api/v2/library-folders");
                LoadWorks(updated.Items, updated.Revision);
            }
            Message = describe(outcome);
        }
        catch (ServiceException error)
        {
            Message = error.Message;
        }
        catch (Exception error) when (error is HttpRequestException or OperationCanceledException or JsonException or InvalidOperationException)
        {
            Message = "暂未收到操作结果，请刷新目录核对。";
        }
        finally
        {
            Changing = false;
        }
    }

    partial void OnIncludeDescendantsChanged(bool value) => SelectionChanged?.Invoke();
    partial void OnShowFoldersChanged(bool value) => OnPropertyChanged(nameof(VisibilityCaption));
    partial void OnChangingChanged(bool value) => UpdateCommands();
    partial void OnRevisionChanged(int value) => UpdateCommands();
    partial void OnMessageChanged(string value) => OnPropertyChanged(nameof(HasMessage));

    private void UpdateCommands()
    {
        OnPropertyChanged(nameof(CanCreate));
        OnPropertyChanged(nameof(CanEdit));
        OnPropertyChanged(nameof(CanBulk));
    }

    [RelayCommand]
    private void ToggleVisibility() => ShowFolders = !ShowFolders;

    public void LoadWorks(IEnumerable<LibraryFolderItem> folders, int revision = 0,
        IReadOnlyDictionary<string, int>? counts = null)
    {
        var items = folders.DistinctBy(folder => folder.Id).ToArray();
        var signature = items.OrderBy(folder => folder.Id, StringComparer.Ordinal)
            .Select(folder => (folder.Id, folder.ParentId, folder.Name, folder.Position)).ToArray();
        if (revision == loadedFolderRevision && signature.SequenceEqual(loadedFolders))
        {
            nodeCounts = counts;
            ApplyCounts();
            return;
        }
        loadedFolders = signature;
        loadedFolderRevision = revision;
        loadedReceiptPaths = [];
        var byParent = items
            .OrderBy(folder => folder.Position).ThenBy(folder => folder.Name, DisplayOrder)
            .ThenBy(folder => folder.Id, StringComparer.Ordinal)
            .ToLookup(folder => folder.ParentId);

        LibraryFolderNode Build(LibraryFolderItem folder, string[] parent)
        {
            string[] path = [.. parent, folder.Name];
            string key = WorkKey(folder.Id);
            return Node(key, folder.Name, folder.Id, path, byParent[folder.Id].Select(child => Build(child, path)).ToArray());
        }

        Revision = revision;
        nodeCounts = counts;
        Replace(byParent[null].Select(folder => Build(folder, [])).ToArray());
    }

    public void LoadReceipts(IEnumerable<string[]?> paths)
    {
        var rows = paths.ToList();
        var receiptPaths = rows
            .Select(raw => string.Join("\u001f", (raw ?? []).TakeWhile(name => !string.IsNullOrWhiteSpace(name))))
            .ToArray();
        if (receiptPaths.SequenceEqual(loadedReceiptPaths))
            return;
        loadedReceiptPaths = receiptPaths;
        loadedFolders = [];
        loadedFolderRevision = -1;
        var counts = new Dictionary<string, int>(StringComparer.Ordinal)
        {
            [RootKey] = rows.Count
        };
        int unfiled = 0;
        foreach (var raw in rows)
        {
            string[] path = (raw ?? []).TakeWhile(name => !string.IsNullOrWhiteSpace(name)).ToArray();
            if (path.Length == 0)
            {
                unfiled++;
                continue;
            }
            string key = HistoryKey(path);
            counts[key] = counts.GetValueOrDefault(key) + 1;
        }
        counts[UnfiledKey] = unfiled;
        nodeCounts = counts;
        var history = new HistoryBranch();
        foreach (var path in rows)
        {
            var parent = history;
            foreach (var name in path ?? [])
            {
                if (string.IsNullOrWhiteSpace(name))
                    break;
                if (!parent.Children.TryGetValue(name, out var child))
                    parent.Children[name] = child = new HistoryBranch();
                parent = child;
            }
        }

        LibraryFolderNode[] Build(HistoryBranch branch, string[] parent) =>
            branch.Children.OrderBy(pair => pair.Key, DisplayOrder)
                .Select(pair =>
                {
                    string[] path = [.. parent, pair.Key];
                    return Node(HistoryKey(path), pair.Key, null, path, Build(pair.Value, path));
                }).ToArray();

        Replace(Build(history, []));
    }

    public bool Includes(string? folderId, IReadOnlyList<string>? categoryPath)
    {
        if (Selected is not { } folder || folder.Key == RootKey)
            return true;
        if (folder.Key == UnfiledKey)
            return string.IsNullOrEmpty(folderId) && (categoryPath?.Count ?? 0) == 0;
        if (!Historical && !string.IsNullOrEmpty(folderId))
            return nodes.TryGetValue(WorkKey(folderId), out var located) && IsBelow(folder.Path, located.Path, IncludeDescendants);
        return categoryPath is not null && IsBelow(folder.Path, categoryPath, IncludeDescendants);
    }

    private static bool IsBelow(IReadOnlyList<string> branch, IReadOnlyList<string> path, bool includeDescendants)
    {
        if (path.Count < branch.Count || !includeDescendants && path.Count != branch.Count)
            return false;
        for (int index = 0; index < branch.Count; index++)
            if (!string.Equals(branch[index], path[index], StringComparison.Ordinal))
                return false;
        return true;
    }

    private void Replace(LibraryFolderNode[] folders)
    {
        var previous = Selected;
        var previousNodes = nodes;
        var unfiled = Node(UnfiledKey, "未分类", null, [], []);
        bool expanded = nodes.GetValueOrDefault(RootKey)?.IsExpanded ?? true;
        var root = new LibraryFolderNode(RootKey, rootTitle, null, [], [unfiled, .. folders], expanded);
        nodes = Flatten(root).ToDictionary(folder => folder.Key, StringComparer.Ordinal);
        string? wanted = preferSelection ?? previous?.Key;
        preferSelection = null;
        var selection = wanted is not null ? nodes.GetValueOrDefault(wanted) : null;
        if (selection is null && previous?.Path is { Length: > 1 } oldPath)
        {
            selection = previousNodes.Values
                .Where(candidate => candidate.Path.Length < oldPath.Length && IsBelow(candidate.Path, oldPath, true))
                .OrderByDescending(candidate => candidate.Path.Length)
                .Select(candidate => nodes.GetValueOrDefault(candidate.Key)).FirstOrDefault(candidate => candidate is not null);
        }
        selection ??= root;
        if (selection.Key != RootKey && (previous is null || selection.Key != previous.Key || !selection.Path.SequenceEqual(previous.Path)))
        {
            foreach (var parent in nodes.Values.Where(node => node.Key == RootKey || node.Path.Length > 0 &&
                         node.Path.Length < selection.Path.Length && IsBelow(node.Path, selection.Path, true)))
                parent.IsExpanded = true;
        }
        Roots = [root];
        ApplyCounts();
        OnPropertyChanged(nameof(FolderSummary));
        UpdateVisibility();
        Selected = selection;
    }

    private void ApplyCounts()
    {
        if (Roots.Length == 0)
            return;
        int Visit(LibraryFolderNode node)
        {
            int children = node.Children.Sum(Visit);
            if (nodeCounts is null)
            {
                node.Count = null;
                return 0;
            }
            int direct = nodeCounts.GetValueOrDefault(node.Key);
            node.Count = node.Key == RootKey ? direct : direct + children;
            return node.Count ?? 0;
        }
        Visit(Roots[0]);
    }

    private LibraryFolderNode Node(string key, string name, string? id, string[] path, LibraryFolderNode[] children) =>
        new(key, name, id, path, children, nodes.GetValueOrDefault(key)?.IsExpanded ?? false);

    private static IEnumerable<LibraryFolderNode> Flatten(LibraryFolderNode node)
    {
        yield return node;
        foreach (var child in node.Children.SelectMany(Flatten))
            yield return child;
    }

    private static string WorkKey(string id) => "work:" + id;
    private static string HistoryKey(string[] path) => "history:" + JsonSerializer.Serialize(path);

    private sealed class HistoryBranch
    {
        public Dictionary<string, HistoryBranch> Children { get; } = new(StringComparer.Ordinal);
    }

    internal async Task ChangeFolderAsync(string operation, LibraryFolderNode folder, int expectedRevision, string? name = null)
    {
        if (!CanManage || Changing || expectedRevision <= 0)
            return;
        if (expectedRevision != Revision || !nodes.ContainsKey(folder.Key))
        {
            Message = "目录已有变更，请核对后再操作。";
            return;
        }
        bool creating = operation == "create_folder";
        if (creating ? folder.Key == UnfiledKey : folder.FolderId is null)
            return;
        name = name?.Trim();
        if (operation is "create_folder" or "rename_folder" && string.IsNullOrEmpty(name))
            return;

        Changing = true;
        Message = "";
        var key = (operation, expectedRevision, folder.Key, name);
        if (!pending.TryGetValue(key, out string? operationId))
            pending.Add(key, operationId = Guid.NewGuid().ToString("N"));
        try
        {
            var outcome = await client!.WriteAsync<LibraryFolderChangeResult>(HttpMethod.Post, "/api/v2/library/organize", new
            {
                Operation = operation,
                ExpectedRevision = expectedRevision,
                IdempotencyKey = operationId,
                Id = creating ? null : folder.FolderId,
                ParentId = creating ? folder.FolderId : null,
                Name = name
            });
            pending.Remove(key);
            preferSelection = creating && outcome.Id is not null ? WorkKey(outcome.Id) : folder.Key;
            if (RefreshAfterMutation is { } refresh)
                await refresh();
            else
            {
                var updated = await client.GetAsync<LibraryFolderSnapshot>("/api/v2/library-folders");
                LoadWorks(updated.Items, updated.Revision);
            }
            Message = operation switch { "create_folder" => "文件夹已新建。", "rename_folder" => "文件夹已重命名。", _ => "文件夹已移入回收站。" };
        }
        catch (ServiceException error)
        {
            Message = error.Message;
        }
        catch (Exception error) when (error is HttpRequestException or OperationCanceledException or JsonException or InvalidOperationException)
        {
            Message = "暂未收到操作结果，请刷新目录核对。";
        }
        finally
        {
            Changing = false;
        }
    }
}
