using System.Globalization;
using System.Text.Json;
using CommunityToolkit.Mvvm.ComponentModel;
using CommunityToolkit.Mvvm.Input;

namespace Xuzuo.Desktop;

internal sealed record LibraryFolderItem(string Id, string? ParentId, string Name, int Position);
internal sealed record LibraryFolderSnapshot(LibraryFolderItem[] Items, int Revision);
internal sealed record LibraryFolderChangeResult(string? Id, int Revision);

internal sealed partial class LibraryFolderNode(
    string key, string name, string? folderId, string[] path, LibraryFolderNode[] children, bool expanded) : ObservableObject
{
    public string Key { get; } = key;
    public string Name { get; } = name;
    public string? FolderId { get; } = folderId;
    public string[] Path { get; } = path;
    public LibraryFolderNode[] Children { get; } = children;
    public string Breadcrumb => Path.Length == 0 ? Name : string.Join(" / ", Path);
    [ObservableProperty] private bool isExpanded = expanded;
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
    private readonly Dictionary<(string Operation, int Revision, string Key, string? Name), string> pending = new();
    private string? preferSelection;

    public bool Historical { get; }
    public bool ShowVisibilityButton { get; }
    public bool CanManage => !Historical && client is not null;
    public bool CanCreate => CanManage && !Changing && Revision > 0 && Selected?.Key != UnfiledKey;
    public bool CanEdit => CanManage && !Changing && Revision > 0 && Selected?.FolderId is not null;
    public string VisibilityCaption => ShowFolders ? "隐藏目录" : "显示目录";
    public bool HasMessage => Message.Length != 0;
    public event Action? SelectionChanged;
    internal Func<Task>? RefreshAfterMutation { get; set; }

    internal bool Contains(LibraryFolderNode node) => ReferenceEquals(nodes.GetValueOrDefault(node.Key), node);

    internal bool IsMoveDestination(LibraryFolderNode node, bool forFolder) => Contains(node) &&
        (node.FolderId is not null || node.Key == (forFolder ? RootKey : UnfiledKey));

    [ObservableProperty] private LibraryFolderNode[] roots = [];
    [ObservableProperty] private LibraryFolderNode? selected;
    [ObservableProperty] private bool showFolders = true;
    [ObservableProperty] private bool includeDescendants = true;
    [ObservableProperty] private bool changing;
    [ObservableProperty] private int revision;
    [ObservableProperty] private string message = "";

    public LibraryFoldersViewModel(bool historical = false, WorkspaceClient? client = null, string? rootTitle = null,
        bool showVisibilityButton = true)
    {
        Historical = historical;
        ShowVisibilityButton = showVisibilityButton;
        this.client = client;
        this.rootTitle = rootTitle ?? (historical ? "全部记录" : "全部作品");
        Replace([]);
    }

    partial void OnSelectedChanged(LibraryFolderNode? value)
    {
        UpdateCommands();
        SelectionChanged?.Invoke();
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
    }

    [RelayCommand]
    private void ToggleVisibility() => ShowFolders = !ShowFolders;

    public void LoadWorks(IEnumerable<LibraryFolderItem> folders, int revision = 0)
    {
        var byParent = folders.DistinctBy(folder => folder.Id)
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
        Replace(byParent[null].Select(folder => Build(folder, [])).ToArray());
    }

    public void LoadReceipts(IEnumerable<string[]?> paths)
    {
        var history = new HistoryBranch();
        foreach (var path in paths)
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
        Selected = selection;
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
