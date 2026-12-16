using System.ComponentModel;
using System.Text.Json.Serialization;
using CommunityToolkit.Mvvm.ComponentModel;
using CommunityToolkit.Mvvm.Input;

namespace Xuzuo.Desktop;

internal enum PublicationCell { Title, Tags }

internal sealed record PublicationOverrides(
    [property: JsonIgnore(Condition = JsonIgnoreCondition.WhenWritingNull)] string? Title = null,
    [property: JsonIgnore(Condition = JsonIgnoreCondition.WhenWritingNull)] string[]? Tags = null);

/// <summary>The title and topics of one work inside the arrangement window.</summary>
/// <remarks>
/// Renaming here only changes this publication's snapshot: <see cref="OriginalTitle"/> and
/// <see cref="OriginalTags"/> keep the saved work untouched, and <see cref="Overrides"/> carries
/// only the fields the user changed.
/// </remarks>
internal sealed class PublicationWorkOption : ObservableObject
{
    internal const int TopicLimit = 5;
    private static readonly char[] TagSeparators = [' ', '\t', '\r', '\n', ',', '，', ';', '；', '#', '＃'];
    private readonly string[] originalTags;
    private string title;
    private string[] tags;
    private string titleDraft;
    private string tagsDraft;
    private bool isEditingTitle;
    private bool isEditingTags;

    public string Id { get; }
    public int Revision { get; }
    public string ScheduleLabel { get; }
    public string OriginalTitle { get; }
    public string[] OriginalTags => originalTags;

    internal PublicationWorkOption(string id, string label, int revision, string scheduleLabel = "沿用作品安排",
        string[]? tags = null)
    {
        Id = id;
        Revision = revision;
        ScheduleLabel = scheduleLabel;
        title = label;
        OriginalTitle = label;
        this.tags = NormalizeTags(tags ?? []);
        originalTags = this.tags;
        titleDraft = title;
        tagsDraft = TagsLabel;
    }

    public string Label => Title;

    public string Title
    {
        get => title;
        private set
        {
            if (!SetProperty(ref title, value))
                return;
            OnPropertyChanged(nameof(Label));
            OnPropertyChanged(nameof(Overrides));
        }
    }

    public string[] Tags => tags;

    public string TagsLabel => string.Join(" ", tags.Select(TagLabel));
    public string TopicTagsLabel => string.Join(" ", tags.Take(TopicLimit).Select(TagLabel));
    public string PlainTagsLabel => tags.Length <= TopicLimit ? ""
        : string.Join(" ", tags.Skip(TopicLimit).Select(TagLabel)) + "（纯文本）";
    public bool HasTags => tags.Length > 0;
    public bool HasPlainTags => tags.Length > TopicLimit;
    public bool HasManyTags => tags.Length > TopicLimit;

    public PublicationOverrides? Overrides
    {
        get
        {
            string? changedTitle = string.Equals(Title, OriginalTitle, StringComparison.Ordinal) ? null : Title;
            string[]? changedTags = tags.SequenceEqual(originalTags, StringComparer.Ordinal) ? null : tags.ToArray();
            return changedTitle is null && changedTags is null ? null : new PublicationOverrides(changedTitle, changedTags);
        }
    }

    public bool IsEditingTitle
    {
        get => isEditingTitle;
        private set
        {
            if (SetProperty(ref isEditingTitle, value))
                OnPropertyChanged(nameof(IsEditing));
        }
    }

    public bool IsEditingTags
    {
        get => isEditingTags;
        private set
        {
            if (SetProperty(ref isEditingTags, value))
                OnPropertyChanged(nameof(IsEditing));
        }
    }

    public bool IsEditing => isEditingTitle || isEditingTags;
    public string TitleDraft { get => titleDraft; set => SetProperty(ref titleDraft, value); }
    public string TagsDraft { get => tagsDraft; set => SetProperty(ref tagsDraft, value); }

    internal void BeginTitleEdit()
    {
        IsEditingTags = false;
        TitleDraft = Title;
        IsEditingTitle = true;
    }

    internal void BeginTagsEdit()
    {
        IsEditingTitle = false;
        TagsDraft = TagsLabel;
        IsEditingTags = true;
    }

    internal void CommitEdit()
    {
        if (IsEditingTitle)
            CommitTitle();
        else if (IsEditingTags)
            CommitTags();
    }

    internal void CancelEdit()
    {
        if (IsEditingTitle)
        {
            TitleDraft = Title;
            IsEditingTitle = false;
        }
        if (IsEditingTags)
        {
            TagsDraft = TagsLabel;
            IsEditingTags = false;
        }
    }

    private void CommitTitle()
    {
        IsEditingTitle = false;
        string value = TitleDraft.Trim();
        if (value.Length > 0)
            Title = value;
        TitleDraft = Title;
    }

    private void CommitTags()
    {
        IsEditingTags = false;
        SetTags(ParseTags(TagsDraft));
        TagsDraft = TagsLabel;
    }

    private void SetTags(string[] value)
    {
        if (tags.AsSpan().SequenceEqual(value))
            return;
        tags = value;
        OnPropertyChanged(nameof(Tags));
        OnPropertyChanged(nameof(TagsLabel));
        OnPropertyChanged(nameof(TopicTagsLabel));
        OnPropertyChanged(nameof(PlainTagsLabel));
        OnPropertyChanged(nameof(HasTags));
        OnPropertyChanged(nameof(HasPlainTags));
        OnPropertyChanged(nameof(HasManyTags));
        OnPropertyChanged(nameof(Overrides));
    }

    internal static string[] ParseTags(string text) =>
        text.Split(TagSeparators, StringSplitOptions.RemoveEmptyEntries | StringSplitOptions.TrimEntries)
            .Select(value => value.TrimStart('#', '＃').Trim())
            .Where(value => value.Length > 0)
            .Distinct(StringComparer.Ordinal)
            .ToArray();

    private static string[] NormalizeTags(IEnumerable<string> values) =>
        values.Select(value => value.Trim().TrimStart('#', '＃').Trim())
            .Where(value => value.Length > 0)
            .Distinct(StringComparer.Ordinal)
            .ToArray();

    private static string TagLabel(string tag) => "#" + tag;
}

internal sealed record PublicationAccountOption(string Id, string Label);
internal sealed record PublicationPairRestriction(string WorkId, string AccountId, string TaskId, string Status, bool CanViewQueue)
{
    public string Label => Status switch
    {
        "verification" => "提交待核对",
        "finishing" => "原计划收尾中",
        _ => "已有计划"
    };
}
internal sealed record PublicationTarget(string WorkId, string AccountId, int ExpectedRevision,
    [property: JsonIgnore(Condition = JsonIgnoreCondition.WhenWritingNull)] PublicationOverrides? Overrides = null);
internal sealed record PublicationArrangementRequest(
    string OperationId, int ExpectedTargets, int ChunkOffset, string IdempotencyKey, bool Start, PublicationTarget[] Targets);

internal sealed record PublicationArrangement(string OperationId, PublicationTarget[] Targets)
{
    private const int RequestLimit = 500;

    public IEnumerable<PublicationArrangementRequest> Requests() =>
        Targets.Chunk(RequestLimit).Select((chunk, index) =>
            new PublicationArrangementRequest(OperationId, Targets.Length, index * RequestLimit,
                $"{OperationId}-{index}", true, chunk));
}

internal sealed partial class PublicationChoice : ObservableObject
{
    private readonly Action<bool> selectionChanged;
    private readonly Action<PublicationPairRestriction> viewExisting;
    private bool isChecked;

    public string AccessibleName { get; }
    public PublicationPairRestriction? Restriction { get; }
    public string RestrictionLabel => Restriction?.Label ?? "";
    public bool CanSelect => Restriction is null;
    public bool CanViewExisting => Restriction?.CanViewQueue == true;
    public bool ShowRestrictionLabel => !CanSelect && !CanViewExisting;
    public bool IsChecked
    {
        get => isChecked;
        set
        {
            if (CanSelect && SetProperty(ref isChecked, value))
                selectionChanged(value);
        }
    }

    internal PublicationChoice(string label, bool selected, PublicationPairRestriction? restriction,
        Action<bool> selectionChanged, Action<PublicationPairRestriction> viewExisting)
    {
        AccessibleName = label;
        Restriction = restriction;
        isChecked = selected && CanSelect;
        this.selectionChanged = selectionChanged;
        this.viewExisting = viewExisting;
    }

    internal void ReflectSelection(bool value) => SetProperty(ref isChecked, value, nameof(IsChecked));

    [RelayCommand(CanExecute = nameof(CanViewExisting))]
    private void ViewExisting()
    {
        if (CanViewExisting)
            viewExisting(Restriction!);
    }
}

internal sealed partial class PublicationAccountColumn : ObservableObject
{
    private readonly Action toggle;
    [ObservableProperty] private string selectionAction;

    public PublicationAccountOption Account { get; }

    public bool CanToggle { get; }

    internal PublicationAccountColumn(PublicationAccountOption account, bool canToggle, Action toggle)
    {
        Account = account;
        this.toggle = toggle;
        CanToggle = canToggle;
        selectionAction = "全选";
    }

    [RelayCommand(CanExecute = nameof(CanToggle))]
    private void Toggle()
    {
        if (CanToggle)
            toggle();
    }
}

internal sealed record PublicationWorkRow(PublicationWorkOption Work, PublicationChoice[] Choices);

internal sealed partial class PublicationArrangementViewModel : ObservableObject
{
    private const int ColumnsPerPage = 4;
    private readonly PublicationWorkOption[] works;
    private readonly PublicationAccountOption[] accounts;
    private readonly Dictionary<(string WorkId, string AccountId), PublicationPairRestriction> restrictions;
    private readonly HashSet<(string WorkId, string AccountId)> selected = [];
    private PublicationWorkOption? editingWork;
    private int accountPage;
    private bool finished;

    [ObservableProperty] private PublicationWorkRow[] rows = [];
    [ObservableProperty] private PublicationAccountColumn[] columns = [];
    [ObservableProperty] private PublicationWorkRow? selectedRow;
    [ObservableProperty] private bool hasManyTagsWarning;

    public event Action<PublicationArrangement?>? Close;
    public PublicationPairRestriction? RequestedExistingPlan { get; private set; }
    public bool RestrictionsUnavailable { get; }

    public string SelectionSummary => $"已选 {selected.Count} 份投稿，涉及 {selected.Select(pair => pair.AccountId).Distinct().Count()} 个账号";
    public string ConfirmLabel => selected.Count == 0 ? "确认并串行发布" : $"确认并串行发布 {selected.Count} 份";
    public bool HasOtherPages => accounts.Length > ColumnsPerPage;
    public bool HasPrevious => accountPage > 0;
    public bool HasNext => (accountPage + 1) * ColumnsPerPage < accounts.Length;
    public string PageLabel => $"{accountPage + 1} / {Math.Max(1, (accounts.Length + ColumnsPerPage - 1) / ColumnsPerPage)}";
    public string ManyTagsWarning => "这些稿件的标签数量大于五个，请重新处理。多出的标签将以纯文本形式输入。";

    internal PublicationArrangementViewModel(IEnumerable<PublicationWorkOption> works, IEnumerable<PublicationAccountOption> accounts,
        PublicationPairRestriction[]? restrictions = null, bool restrictionsUnavailable = false)
    {
        this.works = works.DistinctBy(work => work.Id).ToArray();
        this.accounts = accounts.DistinctBy(account => account.Id).ToArray();
        this.restrictions = (restrictions ?? []).ToDictionary(item => (item.WorkId, item.AccountId));
        RestrictionsUnavailable = restrictionsUnavailable;
        foreach (var work in this.works)
            work.PropertyChanged += WorkChanged;
        ShowPage();
        UpdateManyTagsWarning();
    }

    private void ShowPage()
    {
        CommitEdit();
        var page = accounts.Skip(accountPage * ColumnsPerPage).Take(ColumnsPerPage).ToArray();
        var pageRows = works.Select(work => new PublicationWorkRow(work, page.Select(account => new PublicationChoice(
            $"{work.Label} · {account.Label}", selected.Contains((work.Id, account.Id)), restrictions.GetValueOrDefault((work.Id, account.Id)),
            value => SetSelection(work.Id, account.Id, value), OpenExistingPlan)).ToArray())).ToArray();
        Columns = page.Select((account, index) => new PublicationAccountColumn(account, pageRows.Any(row => row.Choices[index].CanSelect),
            () => ToggleColumn(index))).ToArray();
        Rows = pageRows;
        UpdateSelection();
        OnPropertyChanged(nameof(HasPrevious));
        OnPropertyChanged(nameof(HasNext));
        OnPropertyChanged(nameof(PageLabel));
    }

    private void WorkChanged(object? sender, PropertyChangedEventArgs args)
    {
        if (args.PropertyName == nameof(PublicationWorkOption.HasManyTags))
            UpdateManyTagsWarning();
    }

    private void UpdateManyTagsWarning() => HasManyTagsWarning = works.Any(work => work.HasManyTags);

    partial void OnSelectedRowChanged(PublicationWorkRow? value)
    {
        if (editingWork is not null && !ReferenceEquals(editingWork, value?.Work))
            CommitEdit();
    }

    /// <summary>First click selects the row; a second click on its title or tags opens the editor.</summary>
    internal void Activate(PublicationWorkOption work, PublicationCell cell)
    {
        if (finished || Rows.FirstOrDefault(row => ReferenceEquals(row.Work, work)) is not { } row)
            return;
        if (SelectedRow?.Work.Id != work.Id)
        {
            CommitEdit();
            SelectedRow = row;
            return;
        }
        BeginEdit(work, cell);
    }

    private void BeginEdit(PublicationWorkOption work, PublicationCell cell)
    {
        bool alreadyEditing = ReferenceEquals(editingWork, work) &&
            (cell == PublicationCell.Title ? work.IsEditingTitle : work.IsEditingTags);
        if (alreadyEditing)
            return;
        CommitEdit();
        editingWork = work;
        if (cell == PublicationCell.Title)
            work.BeginTitleEdit();
        else
            work.BeginTagsEdit();
    }

    internal void CommitEdit()
    {
        if (editingWork is not { } work)
            return;
        editingWork = null;
        work.CommitEdit();
    }

    internal void CancelEdit()
    {
        if (editingWork is not { } work)
            return;
        editingWork = null;
        work.CancelEdit();
    }

    private void SetSelection(string workId, string accountId, bool value)
    {
        if (value)
            selected.Add((workId, accountId));
        else
            selected.Remove((workId, accountId));
        UpdateSelection();
    }

    private void ToggleColumn(int index)
    {
        var account = Columns[index].Account;
        var available = Rows.Where(row => row.Choices[index].CanSelect).ToArray();
        bool select = available.Any(row => !row.Choices[index].IsChecked);
        foreach (var row in available)
        {
            if (select)
                selected.Add((row.Work.Id, account.Id));
            else
                selected.Remove((row.Work.Id, account.Id));
            row.Choices[index].ReflectSelection(select);
        }
        UpdateSelection();
    }

    private void UpdateSelection()
    {
        for (int index = 0; index < Columns.Length; index++)
        {
            var column = Columns[index];
            column.SelectionAction = !column.CanToggle ? "无可安排" : Rows.All(row =>
                !row.Choices[index].CanSelect || row.Choices[index].IsChecked) ? "取消全选" : "全选";
        }
        OnPropertyChanged(nameof(SelectionSummary));
        OnPropertyChanged(nameof(ConfirmLabel));
        ConfirmCommand.NotifyCanExecuteChanged();
    }

    private void OpenExistingPlan(PublicationPairRestriction restriction)
    {
        if (finished)
            return;
        RequestedExistingPlan = restriction;
        finished = true;
        Close?.Invoke(null);
    }

    [RelayCommand]
    private void PreviousAccounts()
    {
        if (!HasPrevious)
            return;
        accountPage--;
        ShowPage();
    }

    [RelayCommand]
    private void NextAccounts()
    {
        if (!HasNext)
            return;
        accountPage++;
        ShowPage();
    }

    private bool HasSelection() => !finished && selected.Count > 0;

    [RelayCommand(CanExecute = nameof(HasSelection))]
    private void Confirm()
    {
        if (!HasSelection())
            return;
        CommitEdit();
        finished = true;
        var targets = (from work in works
                       from account in accounts
                       where selected.Contains((work.Id, account.Id))
                       select new PublicationTarget(work.Id, account.Id, work.Revision, work.Overrides)).ToArray();
        Close?.Invoke(new PublicationArrangement(Guid.NewGuid().ToString("N"), targets));
    }

    [RelayCommand]
    private void Cancel()
    {
        if (finished)
            return;
        CancelEdit();
        finished = true;
        Close?.Invoke(null);
    }
}
