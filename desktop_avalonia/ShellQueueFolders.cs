using System.Text.Json;
using CommunityToolkit.Mvvm.Input;

namespace Xuzuo.Desktop;

internal sealed partial class ShellViewModel
{
    private bool updatingQueueFolders;
    private string? queueFolderPathsSignature;
    public LibraryFoldersViewModel QueueFolderTree { get; } = new(historical: true, rootTitle: "全部目录", showVisibilityButton: false)
    {
        ShowFolders = false
    };

    private LibraryFolderNode? QueueFolder => QueueFolderTree.Selected is { } folder &&
        !QueueFolderTree.Roots.Contains(folder) ? folder : null;

    public string QueueFolderToggleCaption => QueueFolderTree.ShowFolders ? "隐藏目录" : "显示目录";
    public string QueueFolderSelectionCaption => QueueFolder is null ? "勾选全部筛选结果" : "勾选当前目录";
    public string QueueFolderContext => QueueFolder?.Breadcrumb ?? "全部目录";
    public bool HasQueueFolderFilter => QueueFolder is not null;
    public bool CanCheckQueueFolder => IsQueue && !Changing && queueTotal > 0 && (QueueRows.Length > 0 || completedHistory?.Groups?.Length > 0);

    private void ObserveQueueFolders()
    {
        QueueFolderTree.SelectionChanged += () =>
        {
            NotifyQueueFolders();
            if (!updatingQueueFolders)
                ChangeQueueFilter();
        };
        QueueFolderTree.PropertyChanged += (_, args) =>
        {
            if (args.PropertyName == nameof(LibraryFoldersViewModel.ShowFolders))
                OnPropertyChanged(nameof(QueueFolderToggleCaption));
        };
    }

    private void NotifyQueueFolders()
    {
        OnPropertyChanged(nameof(QueueFolderSelectionCaption));
        OnPropertyChanged(nameof(QueueFolderContext));
        OnPropertyChanged(nameof(HasQueueFolderFilter));
        OnPropertyChanged(nameof(CanCheckQueueFolder));
    }

    private void ResetQueueFolderFilter()
    {
        updatingQueueFolders = true;
        try
        {
            QueueFolderTree.Selected = QueueFolderTree.Roots.FirstOrDefault();
            QueueFolderTree.IncludeDescendants = true;
        }
        finally { updatingQueueFolders = false; }
    }

    private void DisplayQueueFolders(string[][]? paths)
    {
        if (paths is null)
            return;
        // Keep an explicit selection visible even where the new section is empty.
        if (QueueFolder?.Path is { Length: > 0 } selected && !paths.Any(path => path.SequenceEqual(selected)))
            paths = [.. paths, selected];
        string signature = JsonSerializer.Serialize(paths);
        if (signature == queueFolderPathsSignature)
            return;
        queueFolderPathsSignature = signature;
        updatingQueueFolders = true;
        try { QueueFolderTree.LoadReceipts(paths); }
        finally { updatingQueueFolders = false; }
    }

    private string QueueFolderQuery() => QueueFolder is { } folder
        ? "&folder_path=" + Uri.EscapeDataString(JsonSerializer.Serialize(folder.Path))
            + (QueueFolderTree.IncludeDescendants ? "" : "&folder_descendants=0")
        : "";

    [RelayCommand]
    private Task CheckQueueFolderAsync() => ChangeAsync(async () =>
    {
        if (!IsQueue || (QueueRows.Length == 0 && completedHistory?.Groups?.Length is not > 0))
            return "当前筛选下没有可勾选的任务。";
        string section = queueSection;
        string scope = QueueFilterQuery(includeOptions: false);
        var matching = await client!.GetAsync<QueuePage>(
            $"/api/v4/publication-queue?section={section}&folder_selection=1&limit=500{scope}");
        if (!IsQueue || section != queueSection || scope != QueueFilterQuery(includeOptions: false))
            return "筛选已变化，请按当前范围重新勾选。";
        int total = section == "completed" ? matching.Counts.Completed : matching.Counts.Processing;
        if (total == 0)
            return "当前筛选下没有可勾选的任务。";
        var items = new List<QueueItem>(matching.Items);
        while (items.Count < total)
        {
            var page = await client.GetAsync<QueuePage>(
                $"/api/v4/publication-queue?section={section}&folder_selection=1&limit=500&offset={items.Count}{scope}");
            if (page.Items.Length == 0)
                break;
            items.AddRange(page.Items);
        }
        if (!IsQueue || section != queueSection || scope != QueueFilterQuery(includeOptions: false))
            return "筛选已变化，请按当前范围重新勾选。";
        if (items.Count != total)
            return "当前筛选结果发生变化，请刷新后重新勾选。";
        var checks = QueueChecks;
        int newlyChecked = items.Count(item => !checks.ContainsKey(item.Id));
        var ids = items.Select(item => item.Id).ToHashSet(StringComparer.Ordinal);
        foreach (var row in QueueRows.Where(row => ids.Contains(row.Item.Id)))
            row.IsChecked = true;
        foreach (var item in items)
            checks[item.Id] = item;
        UpdateQueueSelection();
        return newlyChecked == 0 ? "当前匹配项均已勾选。" : $"已新增勾选 {newlyChecked} 条。";
    }, refresh: false);
}
