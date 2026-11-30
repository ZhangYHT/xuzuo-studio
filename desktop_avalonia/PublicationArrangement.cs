using CommunityToolkit.Mvvm.ComponentModel;
using CommunityToolkit.Mvvm.Input;

namespace Xuzuo.Desktop;

internal sealed record PublicationWorkOption(string Id, string Label, int Revision, string ScheduleLabel = "沿用作品安排");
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
internal sealed record PublicationTarget(string WorkId, string AccountId, int ExpectedRevision);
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
    private int accountPage;
    private bool finished;

    [ObservableProperty] private PublicationWorkRow[] rows = [];
    [ObservableProperty] private PublicationAccountColumn[] columns = [];

    public event Action<PublicationArrangement?>? Close;
    public PublicationPairRestriction? RequestedExistingPlan { get; private set; }
    public bool RestrictionsUnavailable { get; }

    public string SelectionSummary => $"已选 {selected.Count} 份投稿，涉及 {selected.Select(pair => pair.AccountId).Distinct().Count()} 个账号";
    public string ConfirmLabel => selected.Count == 0 ? "确认并串行发布" : $"确认并串行发布 {selected.Count} 份";
    public bool HasOtherPages => accounts.Length > ColumnsPerPage;
    public bool HasPrevious => accountPage > 0;
    public bool HasNext => (accountPage + 1) * ColumnsPerPage < accounts.Length;
    public string PageLabel => $"{accountPage + 1} / {Math.Max(1, (accounts.Length + ColumnsPerPage - 1) / ColumnsPerPage)}";

    internal PublicationArrangementViewModel(IEnumerable<PublicationWorkOption> works, IEnumerable<PublicationAccountOption> accounts,
        PublicationPairRestriction[]? restrictions = null, bool restrictionsUnavailable = false)
    {
        this.works = works.DistinctBy(work => work.Id).ToArray();
        this.accounts = accounts.DistinctBy(account => account.Id).ToArray();
        this.restrictions = (restrictions ?? []).ToDictionary(item => (item.WorkId, item.AccountId));
        RestrictionsUnavailable = restrictionsUnavailable;
        ShowPage();
    }

    private void ShowPage()
    {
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
        finished = true;
        var targets = (from work in works
                       from account in accounts
                       where selected.Contains((work.Id, account.Id))
                       select new PublicationTarget(work.Id, account.Id, work.Revision)).ToArray();
        Close?.Invoke(new PublicationArrangement(Guid.NewGuid().ToString("N"), targets));
    }

    [RelayCommand]
    private void Cancel()
    {
        if (finished)
            return;
        finished = true;
        Close?.Invoke(null);
    }
}
