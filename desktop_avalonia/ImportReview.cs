using System.Text.Json;
using CommunityToolkit.Mvvm.ComponentModel;
using CommunityToolkit.Mvvm.Input;

namespace Xuzuo.Desktop;

internal sealed record ImportPreview(string Id, ImportGroup[] Groups, string[] Warnings, ImportIssue[] Issues, ImportFile[]? Files = null);
internal sealed record ImportIssue(string? SourcePath, string Message);
internal sealed record ImportFile(string Id, int Source, string SourcePath, string? LocalSourcePath);
internal sealed record ImportGroup(string Title, string Body, string[] Tags, string Kind, string[] FileIds,
    string[] CategoryPath, string MusicCategory, string OriginalName);
internal sealed record ImportConflict(string Id, int Revision, string Source, string? Reason);
internal sealed record ReplaceChoice(string Id, int Revision, string Action);
internal sealed record ImportResult(int Count, int Created, int Replaced, int Skipped);
internal sealed record ReplaceOption(string Label, string Action);
internal sealed record NewWorkFolders(FolderDestination[] Choices, FolderDestination Default);

internal sealed partial class ImportReviewRow(ImportGroup group, ImportDirectory? directory, bool newWork) : ObservableObject
{
    public ImportGroup Group { get; private set; } = group;
    public ImportDirectory? Directory { get; private set; } = directory;
    public string Name => Group.OriginalName;
    public string Title => Group.Title;
    public string Folder => Group.CategoryPath.Length > 0 ? string.Join(" / ", Group.CategoryPath) : "未分类";
    public string Tags => Group.Tags.Length == 0 ? "无话题" : string.Join(" ", Group.Tags.Select(TagLabel));
    public string Copy => Group.Body;
    public string KindLabel => Group.Kind switch { "image" => "图文", "video" => "视频", _ => Group.Kind };
    public string DragHint => newWork ? "拖动调整图片顺序。" : "拖到左侧文件夹移动稿件，或拖到同组图片之间调整顺序。";
    public bool ShowGrip => IsIncluded && (!newWork || Group.Kind == "image");
    [ObservableProperty] private bool isIncluded = true;
    [ObservableProperty] private bool isEditing;
    [ObservableProperty] private string editTitle = "";

    partial void OnIsIncludedChanged(bool value) => OnPropertyChanged(nameof(ShowGrip));

    internal void BeginEdit()
    {
        if (IsEditing)
            return;
        EditTitle = Group.Title;
        IsEditing = true;
    }

    internal void CommitEdit()
    {
        if (!IsEditing)
            return;
        IsEditing = false;
        string title = EditTitle.Trim();
        if (title.Length == 0 || title == Group.Title)
            return;
        Group = Group with { Title = title };
        OnPropertyChanged(nameof(Title));
    }

    internal void CancelEdit()
    {
        if (!IsEditing)
            return;
        IsEditing = false;
        EditTitle = Group.Title;
    }

    private static string TagLabel(string tag) => tag.StartsWith('#') ? tag : "#" + tag;

    internal void MoveTo(string[] path)
    {
        Group = Group with { CategoryPath = path };
        if (Directory is { } source)
            Directory = source with { Category = string.Join("/", path) };
        OnPropertyChanged(nameof(Folder));
    }
}

internal sealed record ImportDirectory(int Source, string Parent, string Category)
{
    public static ImportDirectory? From(ImportGroup group, IReadOnlyDictionary<string, ImportFile> files)
    {
        if (group.Kind != "image" || group.FileIds.Length != 1 || !files.TryGetValue(group.FileIds[0], out var file))
            return null;
        string sourcePath = file.Source >= 0 ? file.SourcePath : (file.LocalSourcePath ?? file.SourcePath).ToUpperInvariant();
        int separator = sourcePath.LastIndexOf('/');
        return separator >= 0 || file.Source >= 0
            ? new(file.Source, separator >= 0 ? sourcePath[..separator] : "", string.Join("/", group.CategoryPath))
            : null;
    }
}

internal sealed record ImportCopyOption(string Label, ImportReviewRow? Source);

internal sealed class ImportReplacement
{
    public string RowKey { get; }
    public ImportConflict Conflict { get; }
    public string Source => Conflict.Source;
    public string Reason => Conflict.Reason ?? "同一路径已有作品";
    public ReplaceOption[] Options { get; }
    public ReplaceOption SelectedOption { get; set; }

    public ImportReplacement(string rowKey, ImportConflict conflict)
    {
        RowKey = rowKey;
        Conflict = conflict;
        var skip = new ReplaceOption("保留原作品，跳过", "skip");
        Options = string.IsNullOrEmpty(conflict.Reason)
            ? [skip, new("只替换素材", "media"), new("同时更新正文、话题、音乐分类", "media_and_copy")]
            : [skip];
        SelectedOption = skip;
    }
}

internal sealed partial class ImportReviewViewModel : ObservableObject
{
    private readonly ImportPreview preview;
    private readonly WorkspaceClient client;
    private readonly List<ImportReviewRow> allRows;
    private readonly NewWorkFolders? newWork;
    private readonly Stack<ImportReviewRow[]> removals = new();
    private readonly Dictionary<object, ImportReviewRow?> copySelections = new();
    private ImportGroup[]? confirmedGroups;
    private Dictionary<string, ReplaceChoice>? confirmedChoices;
    private FolderDestination? confirmedWorkFolder;
    private bool resultUncertain, changingSelection, updatingCopyChoices;

    public LibraryFoldersViewModel FolderTree { get; } = new(historical: true, rootTitle: "全部素材");
    public bool IsNewWork => newWork is not null;
    public string Caption => IsNewWork ? "新建作品" : "导入素材";
    public string ConfirmCaption => IsNewWork ? "保存作品" : "确认导入";
    public FolderDestination[] WorkFolders => newWork?.Choices ?? [];
    internal FolderDestination? ConfirmedWorkFolder => confirmedWorkFolder;
    public string Summary => $"保留 {allRows.Count(row => row.IsIncluded)} / {allRows.Count} 份素材 · 将生成 {IncludedGroups().Length} 条作品";
    public string Warnings { get; }
    public bool CanImport => !Saving && (resultUncertain || allRows.Any(row => row.IsIncluded) && (!IsNewWork || SelectedWorkFolder is not null));
    public bool CanReview => !Saving && !resultUncertain;
    public bool CanDismiss => !Saving;
    public bool CanDiscard => !resultUncertain;
    public bool HasReplacements => Replacements.Length > 0;
    public bool ShowFiles => !HasReplacements;
    public bool CanUndoRemoval => removals.Any(rows => rows.Any(row => !row.IsIncluded));
    public bool HasCopyOptions => CopyOptions.Length > 0;
    public bool CanMoveUp => AdjacentImage(-1) is not null;
    public bool CanMoveDown => AdjacentImage(1) is not null;
    public bool CanMoveToFolder => SelectedRow is { } row && FolderDestinations(row).Any();

    [ObservableProperty] private bool saving;
    [ObservableProperty] private string message = "";
    [ObservableProperty] private ImportReviewRow[] rows;
    [ObservableProperty] private ImportReplacement[] replacements = [];
    [ObservableProperty] private ImportReviewRow? selectedRow;
    [ObservableProperty] private bool groupImages;
    [ObservableProperty] private FolderDestination? selectedWorkFolder;
    [ObservableProperty] private ImportCopyOption[] copyOptions = [];
    [ObservableProperty] private ImportCopyOption? selectedCopy;
    public event Action<ImportResult?>? Close;

    public ImportReviewViewModel(ImportPreview preview, WorkspaceClient client, NewWorkFolders? newWork = null)
    {
        this.preview = preview;
        this.client = client;
        this.newWork = newWork;
        selectedWorkFolder = newWork?.Default;
        var files = (preview.Files ?? []).ToDictionary(file => file.Id, StringComparer.Ordinal);
        allRows = preview.Groups.Select(group => new ImportReviewRow(group, ImportDirectory.From(group, files), IsNewWork)).ToList();
        rows = allRows.ToArray();
        Warnings = string.Join("\n", preview.Warnings.Concat(preview.Issues.Select(issue =>
            (Path.GetFileName(issue.SourcePath?.Replace('\\', '/')) is { Length: > 0 } name ? name + " · " : "") + issue.Message)));
        FolderTree.LoadReceipts(allRows.Select(row => row.Group.CategoryPath));
        FolderTree.SelectionChanged += RefreshRows;
        foreach (var row in allRows)
            row.PropertyChanged += (_, args) =>
            {
                if (changingSelection || args.PropertyName != nameof(ImportReviewRow.IsIncluded))
                    return;
                if (!row.IsIncluded)
                    removals.Push([row]);
                RefreshArrangement();
            };
        if (IsNewWork)
            SelectedRow = rows.FirstOrDefault();
    }

    partial void OnSavingChanged(bool value)
    {
        OnPropertyChanged(nameof(CanReview));
        OnPropertyChanged(nameof(CanDismiss));
        OnPropertyChanged(nameof(CanImport));
        OnPropertyChanged(nameof(CanMoveToFolder));
    }

    private void RefreshRows()
    {
        var selected = SelectedRow;
        Rows = allRows.Where(row => FolderTree.Includes(null, row.Group.CategoryPath)).ToArray();
        SelectedRow = Rows.Contains(selected) ? selected : Rows.FirstOrDefault();
        RefreshArrangement();
    }

    partial void OnGroupImagesChanged(bool value) => RefreshArrangement();
    partial void OnSelectedRowChanged(ImportReviewRow? value) => RefreshImageActions();
    partial void OnSelectedWorkFolderChanged(FolderDestination? value) => OnPropertyChanged(nameof(CanImport));

    partial void OnSelectedCopyChanged(ImportCopyOption? value)
    {
        if (!updatingCopyChoices && value is not null && CopyKey(SelectedRow) is { } key)
            copySelections[key] = value.Source;
    }

    private void RefreshArrangement()
    {
        OnPropertyChanged(nameof(Summary));
        OnPropertyChanged(nameof(CanImport));
        OnPropertyChanged(nameof(CanUndoRemoval));
        RefreshImageActions();
    }

    private void RefreshImageActions()
    {
        var peers = Peers(SelectedRow);
        updatingCopyChoices = true;
        CopyOptions = NeedsCopyChoice(peers)
            ? peers.Select(row => new ImportCopyOption(row.Name, row)).Append(new("留空，稍后编辑", null)).ToArray()
            : [];
        SelectedCopy = CopyKey(SelectedRow) is { } key && copySelections.TryGetValue(key, out var source)
            ? CopyOptions.FirstOrDefault(option => option.Source == source) : null;
        updatingCopyChoices = false;
        OnPropertyChanged(nameof(HasCopyOptions));
        OnPropertyChanged(nameof(CanMoveUp));
        OnPropertyChanged(nameof(CanMoveDown));
        OnPropertyChanged(nameof(CanMoveToFolder));
    }

    private object? CopyKey(ImportReviewRow? row) => IsNewWork ? newWork : row?.Directory;

    private ImportReviewRow[] Peers(ImportReviewRow? row)
    {
        if (IsNewWork)
            return row is { IsIncluded: true, Group.Kind: "image" }
                ? Rows.Where(peer => peer.IsIncluded && peer.Group.Kind == "image").ToArray() : [];
        return GroupImages && row is { IsIncluded: true, Directory: { } directory }
            ? Rows.Where(peer => peer.IsIncluded && peer.Directory == directory).ToArray() : [];
    }

    private ImportReviewRow[][] IncludedGroups()
    {
        var kept = allRows.Where(row => row.IsIncluded);
        if (IsNewWork)
        {
            var one = kept.ToArray();
            return one.Length == 0 ? [] : [one];
        }
        return kept.GroupBy(row => GroupImages && row.Directory is { } directory ? (object)directory : row)
            .Select(group => group.ToArray()).ToArray();
    }

    private static bool NeedsCopyChoice(ImportReviewRow[] peers) => peers.Length > 1 && peers.Skip(1).Any(row =>
        row.Group.Title != peers[0].Group.Title || row.Copy != peers[0].Copy ||
        !row.Group.Tags.SequenceEqual(peers[0].Group.Tags) || row.Group.MusicCategory != peers[0].Group.MusicCategory);

    private ImportReviewRow? AdjacentImage(int by)
    {
        var peers = Peers(SelectedRow);
        int next = Array.IndexOf(peers, SelectedRow) + by;
        return next >= 0 && next < peers.Length ? peers[next] : null;
    }

    public bool CanDropImage(ImportReviewRow source, ImportReviewRow target) =>
        CanReview && ShowFiles && source != target && Rows.Contains(source) && Peers(source).Contains(target);

    public bool CanDragDraft(ImportReviewRow source) => CanReview && ShowFiles && source.IsIncluded && Rows.Contains(source) &&
        (!IsNewWork || Peers(source).Length > 1);

    public bool CanMoveDraft(ImportReviewRow source, LibraryFolderNode target) => !IsNewWork && CanDragDraft(source) &&
        FolderTree.Contains(target) && !FolderTree.Roots.Contains(target) && !source.Group.CategoryPath.SequenceEqual(target.Path);

    public IEnumerable<LibraryFolderNode> FolderDestinations(ImportReviewRow source) => IsNewWork || !CanDragDraft(source) ? [] : FolderTree.Roots
        .SelectMany(root => root.Children.SelectMany(FolderBranch))
        .Where(target => !source.Group.CategoryPath.SequenceEqual(target.Path));

    private static IEnumerable<LibraryFolderNode> FolderBranch(LibraryFolderNode root)
    {
        yield return root;
        foreach (var child in root.Children.SelectMany(FolderBranch))
            yield return child;
    }

    public void MoveDraft(ImportReviewRow source, LibraryFolderNode target)
    {
        if (!CanMoveDraft(source, target))
            return;
        var peers = Peers(source);
        var moving = peers.Length > 0 ? peers : [source];
        ImportReviewRow? copy = null;
        bool hadCopy = peers.Length > 0 && source.Directory is { } before && copySelections.Remove(before, out copy);
        var path = target.Path.ToArray();
        foreach (var row in moving)
            row.MoveTo(path);
        if (peers.Length > 0 && source.Directory is { } after)
        {
            bool unchangedGroup = allRows.Count(row => row.IsIncluded && row.Directory == after) == moving.Length;
            copySelections.Remove(after);
            if (hadCopy && unchangedGroup && (copy is null || moving.Contains(copy)))
                copySelections.Add(after, copy);
        }
        if (ReferenceEquals(FolderTree.Selected, target))
            RefreshRows();
        else
            FolderTree.Selected = target;
        SelectedRow = source;
        Message = "";
    }

    public void MoveImage(ImportReviewRow source, ImportReviewRow target, bool after)
    {
        if (!CanDropImage(source, target))
            return;
        allRows.Remove(source);
        allRows.Insert(allRows.IndexOf(target) + (after ? 1 : 0), source);
        SelectedRow = source;
        RefreshRows();
    }

    [RelayCommand]
    private void MoveUp()
    {
        if (SelectedRow is { } selected && AdjacentImage(-1) is { } target)
            MoveImage(selected, target, after: false);
    }

    [RelayCommand]
    private void MoveDown()
    {
        if (SelectedRow is { } selected && AdjacentImage(1) is { } target)
            MoveImage(selected, target, after: true);
    }

    [RelayCommand]
    private void UndoRemoval()
    {
        while (removals.TryPop(out var removed))
        {
            if (!removed.Any(row => !row.IsIncluded))
                continue;
            SetIncluded(removed, true);
            return;
        }
    }

    private void SetIncluded(ImportReviewRow[] changed, bool included)
    {
        changingSelection = true;
        foreach (var row in changed)
            row.IsIncluded = included;
        changingSelection = false;
        RefreshArrangement();
    }

    partial void OnReplacementsChanged(ImportReplacement[] value)
    {
        OnPropertyChanged(nameof(HasReplacements));
        OnPropertyChanged(nameof(ShowFiles));
        OnPropertyChanged(nameof(CanMoveToFolder));
    }

    [RelayCommand]
    private void SelectAll()
    {
        bool select = Rows.Any(row => !row.IsIncluded);
        if (!select && Rows.Length > 0)
            removals.Push(Rows.ToArray());
        SetIncluded(Rows, select);
    }

    private ImportGroup[]? PrepareGroups()
    {
        var selected = IncludedGroups();
        if (selected.Length == 0)
        {
            Message = "请至少勾选一份素材。";
            return null;
        }
        if (IsNewWork && selected[0].Length > 1 && selected[0].Any(row => row.Group.Kind == "video"))
        {
            Message = "一条作品可以用一张或多张图片，或只用一个视频。请取消其他素材。";
            return null;
        }
        var result = new List<ImportGroup>(selected.Length);
        foreach (var peers in selected)
        {
            var first = peers[0];
            ImportReviewRow? copy = first;
            if (NeedsCopyChoice(peers) && (!copySelections.TryGetValue(CopyKey(first)!, out copy)
                    || copy is not null && !peers.Contains(copy)))
            {
                FolderTree.Selected = FolderTree.Roots.FirstOrDefault();
                SelectedRow = first;
                Message = IsNewWork ? "请选择新作品保留的文案。" : $"请为「{first.Folder}」选择保留的文案。";
                return null;
            }
            result.Add((copy?.Group ?? first.Group with { Title = "", Body = "", Tags = [] }) with
            {
                FileIds = peers.SelectMany(row => row.Group.FileIds).ToArray()
            });
        }
        return result.ToArray();
    }

    [RelayCommand]
    private async Task ConfirmAsync()
    {
        if (confirmedGroups is null)
        {
            if (IsNewWork && SelectedWorkFolder is null)
            {
                Message = "请选择保存目录。";
                return;
            }
            confirmedGroups = PrepareGroups();
            confirmedWorkFolder = SelectedWorkFolder;
        }
        if (confirmedGroups is null)
            return;
        if (HasReplacements)
            confirmedChoices ??= Replacements.ToDictionary(item => item.RowKey, item =>
                new ReplaceChoice(item.Conflict.Id, item.Conflict.Revision, item.SelectedOption.Action));

        Saving = true;
        Message = "正在保存素材和作品…";
        try
        {
            object request = IsNewWork
                ? new { Groups = confirmedGroups, Choices = confirmedChoices, FolderId = confirmedWorkFolder!.Id }
                : new { Groups = confirmedGroups, Choices = confirmedChoices };
            var result = await client.WriteAsync<ImportResult>(HttpMethod.Post, $"/api/v2/imports/{preview.Id}/commit", request);
            Saving = false;
            Close?.Invoke(result);
        }
        catch (ServiceException error) when (error.Code == "import_source_conflict")
        {
            resultUncertain = false;
            confirmedChoices = null;
            if (error.Details.ValueKind == JsonValueKind.Object && error.Details.TryGetProperty("conflicts", out var conflicts))
            {
                var options = new JsonSerializerOptions { PropertyNamingPolicy = JsonNamingPolicy.SnakeCaseLower };
                Replacements = (conflicts.Deserialize<Dictionary<string, ImportConflict>>(options) ?? [])
                    .Select(entry => new ImportReplacement(entry.Key, entry.Value)).ToArray();
            }
            if (Replacements.Length == 0)
                confirmedGroups = null;
            Message = Replacements.Length == 0 ? error.Message : "这些素材此前已导入。替换会保留已有作品的目录。";
        }
        catch (ServiceException error) when ((int)error.StatusCode is >= 400 and < 500)
        {
            resultUncertain = false;
            if (!HasReplacements)
                confirmedGroups = null;
            confirmedChoices = null;
            Message = error.Message;
        }
        catch (Exception error) when (error is HttpRequestException or JsonException or InvalidOperationException or OperationCanceledException)
        {
            resultUncertain = true;
            Message = "保存结果暂未返回。再次确认会沿用本次选择。";
        }
        finally
        {
            Saving = false;
        }
    }

    [RelayCommand]
    private void Cancel() => Close?.Invoke(null);
}
