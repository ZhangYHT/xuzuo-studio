using System.Globalization;
using System.Text.Json;
using CommunityToolkit.Mvvm.ComponentModel;
using CommunityToolkit.Mvvm.Input;
using ToolGood.Words.Pinyin;

namespace Xuzuo.Desktop;

internal sealed record NavigationItem(string Id, string Label);
internal sealed partial class CatalogRow(string name, string detail, string timestamp, string category,
    string? id = null, string latestPublication = "", string publicationCount = "", int revision = 0,
    string schedule = "立即发布", bool locked = false, string? folderId = null, string[]? categoryPath = null,
    string? latestAccount = null, bool hasRelatedQueueEntries = false, CatalogSearchFields? searchFields = null,
    bool receiptCanRecycle = false, string? receiptRecycleReason = null, string[]? tags = null) : ObservableObject
{
    private string? alphabeticName;

    public string Name { get; } = name;
    public string AlphabeticName => alphabeticName ??= WordsHelper.GetPinyin(Name.TrimStart());
    public string Detail { get; } = detail;
    public string Timestamp { get; } = QueueRow.TimeLabel(timestamp);
    public DateTimeOffset? SortTime { get; } = ParseTime(timestamp);
    public string Category { get; } = category;
    public string? Id { get; } = id;
    public string LatestPublication { get; } = QueueRow.TimeLabel(latestPublication);
    public DateTimeOffset? LatestPublicationTime { get; } = ParseTime(latestPublication);
    public string PublicationCount { get; } = publicationCount;
    public int Revision { get; } = revision;
    public string Schedule { get; } = schedule;
    public bool Locked { get; } = locked;
    public string? FolderId { get; } = folderId;
    public string[]? CategoryPath { get; } = categoryPath;
    public string? LatestAccount { get; } = latestAccount;
    public bool HasRelatedQueueEntries { get; } = hasRelatedQueueEntries;
    public CatalogSearchFields? SearchFields { get; } = searchFields;
    public bool ReceiptCanRecycle { get; } = receiptCanRecycle;
    public string? ReceiptRecycleReason { get; } = receiptRecycleReason;
    public string[]? Tags { get; } = tags;

    [ObservableProperty] private bool isChecked;

    private static DateTimeOffset? ParseTime(string value) => DateTimeOffset.TryParse(value, CultureInfo.InvariantCulture,
        DateTimeStyles.AssumeUniversal, out var timestamp) ? timestamp : null;
}
internal sealed partial class ShellViewModel : ObservableObject, IDisposable
{
    internal static readonly CultureInfo Chinese = CultureInfo.GetCultureInfo("zh-CN");
    private readonly WorkspaceClient? client;
    private CancellationTokenSource? currentLoad;
    private CancellationTokenSource? accountActivityScope;
    private bool polling;
    private int pollFailures;
    private string? workspaceCursor;
    private const long CatalogRefreshIntervalMs = 8_000;
    private long nextCatalogRefresh;
    private CatalogRow[] sourceRows = [];
    private int queueOffset;
    private int queueTotal;
    private const int QueuePageSize = 50;
    private string queueSection = "processing";
    private string? queueBatch;
    internal Task NavigationLoad { get; private set; } = Task.CompletedTask;

    public NavigationItem[] Navigation { get; } =
    [
        new("home", "工作台"), new("queue", "发布队列"), new("works", "作品库"),
        new("accounts", "账号管理"), new("receipts", "发布记录"), new("trash", "回收站"),
        new("settings", "运行设置")
    ];

    public string[] SortOptions => IsWorks ? ["最近修改", "按文件夹", "按名称首字母", "最近发布时间", "按最近发布账号"]
        : ["最近接收", "按账号", "按名称首字母"];
    public bool IsHome => SelectedPage.Id == "home";
    public bool IsQueue => SelectedPage.Id == "queue";
    public bool IsWorks => SelectedPage.Id == "works";
    public bool IsAccounts => SelectedPage.Id == "accounts";
    public bool IsTrash => SelectedPage.Id == "trash";
    public bool IsReceipts => SelectedPage.Id == "receipts";
    public bool IsSettings => SelectedPage.Id == "settings";
    public bool IsCatalog => IsWorks || SelectedPage.Id == "receipts";
    public AccountManagementViewModel? AccountsPage { get; }
    public RuntimeSettingsViewModel? RuntimePage { get; }
    public ExecutionPreviewViewModel? PreviewPage { get; }
    public bool CanDispatch => DispatchMode == "ready";

    internal async Task<bool> HasProcessingQueueAsync(CancellationToken token)
    {
        if (client is null)
            return false;
        QueuePage page = await client.GetAsync<QueuePage>(
            "/api/v4/publication-queue?section=processing&limit=1&offset=0", token);
        return page.Counts.Processing > 0;
    }
    public string DispatchNotice => DispatchMode switch
    {
        "isolated" => "隔离验收 · 投稿执行器已关闭", "starting" => "投稿执行器正在启动", _ => ""
    };
    public bool HasDispatchNotice => DispatchNotice.Length > 0;
    public LibraryFoldersViewModel WorksFolderTree { get; }
    public LibraryFoldersViewModel ReceiptFolderTree { get; } = new(historical: true);
    public LibraryFoldersViewModel ActiveFolderTree => IsWorks ? WorksFolderTree : ReceiptFolderTree;

    [ObservableProperty]
    [NotifyPropertyChangedFor(nameof(IsHome))]
    [NotifyPropertyChangedFor(nameof(IsQueue))]
    [NotifyPropertyChangedFor(nameof(IsWorks))]
    [NotifyPropertyChangedFor(nameof(IsAccounts))]
    [NotifyPropertyChangedFor(nameof(IsTrash))]
    [NotifyPropertyChangedFor(nameof(IsReceipts))]
    [NotifyPropertyChangedFor(nameof(IsSettings))]
    [NotifyPropertyChangedFor(nameof(IsCatalog))]
    [NotifyPropertyChangedFor(nameof(ActiveFolderTree))]
    private NavigationItem selectedPage;

    [ObservableProperty]
    [NotifyPropertyChangedFor(nameof(ReloadCaption))]
    private string connection = "尚未连接";
    public string ReloadCaption => Connection == "连接暂不可用" ? "重新连接" : "刷新";
    [ObservableProperty] private string windowTitle = "序作 · 投稿工作台";
    [ObservableProperty] private OnboardingProgress? guide;
    [ObservableProperty] private GuideStep[] guideSteps = [];
    [ObservableProperty]
    [NotifyPropertyChangedFor(nameof(GuideStepPosition))]
    [NotifyPropertyChangedFor(nameof(GuideNextCaption))]
    private GuideStep? selectedGuideStep;
    [ObservableProperty]
    [NotifyPropertyChangedFor(nameof(GuideProgressText))]
    private int guideCompletedCount;
    [ObservableProperty] private bool isGuiding;
    public int GuideStepTotal => 4;
    public string GuideProgressText => $"{GuideCompletedCount} / {GuideStepTotal}";
    public string GuideStepPosition => SelectedGuideStep is { } step ? $"第 {step.Number} / {GuideStepTotal} 步" : "";
    public string GuideNextCaption => SelectedGuideStep is { } step && step.Number >= GuideSteps.Length ? "完成" : "下一步";
    [ObservableProperty] private string dispatchMode = "";
    [ObservableProperty] private bool compactLayout;
    [ObservableProperty] private string message = "";
    [ObservableProperty] private Statistic[] statistics = [];
    [ObservableProperty] private QueueRow[] recentPublications = [];
    [ObservableProperty] private CatalogRow[] rows = [];
    [ObservableProperty] private string search = "";
    [ObservableProperty] private int sortIndex;
    [ObservableProperty] private string processingLabel = "处理中";
    [ObservableProperty] private string completedLabel = "已完成";
    [ObservableProperty] private string queueRange = "";

    public ShellViewModel(Uri? endpoint)
    {
        selectedPage = Navigation[0];
        if (endpoint is not null)
        {
            client = new WorkspaceClient(endpoint);
            AccountsPage = new AccountManagementViewModel(client);
            RuntimePage = new RuntimeSettingsViewModel(client);
            PreviewPage = new ExecutionPreviewViewModel(client);
            PreviewPage.PropertyChanged += (_, args) =>
            {
                if (args.PropertyName == nameof(ExecutionPreviewViewModel.IsOpen))
                    UpdatePreviewVisibility();
            };
        }
        else
            Message = "启动工作区服务后，使用 --connect 指定它的本机地址。";
        WorksFolderTree = new LibraryFoldersViewModel(client: client) { RefreshAfterMutation = LoadAsync };
        WorksFolderTree.SelectionChanged += DisplayRows;
        ReceiptFolderTree.SelectionChanged += DisplayRows;
        ObserveQueueFolders();
    }

    partial void OnSelectedPageChanged(NavigationItem value)
    {
        accountActivityScope?.Cancel();
        accountActivityScope?.Dispose();
        accountActivityScope = value.Id == "accounts" ? new CancellationTokenSource() : null;
        queueOffset = 0;
        ResetCompletedHistory();
        Search = "";
        OnPropertyChanged(nameof(SortOptions));
        SortIndex = 0;
        if (value.Id != "queue")
        {
            queueBatch = null;
            SetQueueWorkScope(null);
        }
        Rows = [];
        ClearDisplayedQueue();
        if (PreviewPage is not null)
            PreviewPage.IsOpen = false;
        CurrentCatalogRow = null;
        ActionMessage = "";
        workspaceCursor = null;
        nextCatalogRefresh = 0;
        NavigationLoad = LoadAsync();
    }

    partial void OnSearchChanged(string value) => DisplayRows();
    partial void OnSortIndexChanged(int value) => DisplayRows();
    partial void OnCompactLayoutChanged(bool value)
    {
        if (value)
        {
            WorksFolderTree.ShowFolders = false;
            ReceiptFolderTree.ShowFolders = false;
        }
        OnPropertyChanged(nameof(PreviewWidth));
    }
    partial void OnDispatchModeChanged(string value)
    {
        OnPropertyChanged(nameof(CanDispatch));
        OnPropertyChanged(nameof(DispatchNotice));
        OnPropertyChanged(nameof(HasDispatchNotice));
        UpdateActionState();
        UpdatePreviewVisibility();
    }

    [RelayCommand]
    private void Navigate(string id) => SelectedPage = Navigation.Single(page => page.Id == id);

    [RelayCommand]
    private void StartGuide()
    {
        if (GuideSteps.Length == 0)
            return;
        IsGuiding = true;
        SelectedGuideStep = GuideSteps[0];
        FocusGuideStep(SelectedGuideStep);
    }

    [RelayCommand]
    private void StopGuide() => IsGuiding = false;

    private int GuideIndex => SelectedGuideStep is { } step
        ? Array.FindIndex(GuideSteps, item => item.Number == step.Number) : -1;

    private bool CanGuidePrevious => GuideIndex > 0;

    [RelayCommand(CanExecute = nameof(CanGuidePrevious))]
    private void GuidePrevious()
    {
        int index = GuideIndex;
        if (index > 0)
            SelectedGuideStep = GuideSteps[index - 1];
    }

    [RelayCommand]
    private void GuideNext()
    {
        if (!IsGuiding)
            return;
        int index = GuideIndex;
        if (index >= 0 && index < GuideSteps.Length - 1)
            SelectedGuideStep = GuideSteps[index + 1];
        else
            FinishGuide();
    }

    private void FinishGuide()
    {
        IsGuiding = false;
        ActionMessage = "新手向导已完成，可从左侧「新手向导」随时重新打开。";
    }

    partial void OnGuideStepsChanged(GuideStep[] value)
    {
        OnPropertyChanged(nameof(GuideStepPosition));
        OnPropertyChanged(nameof(GuideNextCaption));
        GuidePreviousCommand.NotifyCanExecuteChanged();
    }

    partial void OnSelectedGuideStepChanged(GuideStep? value)
    {
        OnPropertyChanged(nameof(GuideStepPosition));
        OnPropertyChanged(nameof(GuideNextCaption));
        GuidePreviousCommand.NotifyCanExecuteChanged();
        FocusGuideStep(value);
    }

    /// <summary>Keeps the tour on the page whose control it highlights.</summary>
    private void FocusGuideStep(GuideStep? step)
    {
        if (!IsGuiding || step is null || SelectedPage.Id == step.Page)
            return;
        _ = FocusGuideStepAsync(step);
    }

    private async Task FocusGuideStepAsync(GuideStep step)
    {
        try
        {
            Navigate(step.Page);
            await NavigationLoad;
        }
        catch (Exception)
        {
            // A failing page load keeps the spotlight on the current screen; the next poll retries.
        }
    }

    internal void ApplyGuide(OnboardingProgress progress)
    {
        int? current = SelectedGuideStep?.Number;
        Guide = progress;
        GuideSteps =
        [
            new(1, "核实账号", progress.AccountAction,
                progress.ActiveAccount ? "选中账号后点「登录抖音」扫码，核验完成后自动继续。"
                    : "点右上角「添加账号」，在弹出的窗口里扫码登录。",
                progress.VerifiedAccount, "accounts", progress.ActiveAccount ? "accounts-login" : "accounts-add"),
            new(2, "整理素材", progress.LibraryAction,
                "点「导入文件／ZIP」选择图文、视频或整包 ZIP，在预览里确认后再导入。",
                progress.Works, "works", "works-import"),
            new(3, "安排投稿", progress.QueueAction,
                "在列表勾选作品，再点「发布作品」勾选账号并确认。",
                progress.OutstandingQueue || progress.CompletedQueue || progress.Received, "works", "works-arrange"),
            new(4, "查看投稿结果", progress.ReceiptAction,
                "点「查看记录」查看平台回执，可预览原图、截图并打包导出。",
                progress.Received, "receipts", "receipts-open")
        ];
        GuideCompletedCount = GuideSteps.Count(step => step.Complete);
        // A background refresh only refreshes the completion state shown in the callout.
        // The highlighted step and the lifetime of the tour belong to Next/Previous,
        // Finish and StopGuide alone; polling must never jump or close the tour.
        if (current is { } number)
            SelectedGuideStep = GuideSteps.FirstOrDefault(step => step.Number == number);
    }

    [RelayCommand]
    private Task ReloadAsync() => LoadAsync();

    [RelayCommand]
    private Task SeeProcessingPublicationsAsync() => OpenTopLevelQueueAsync("processing");

    [RelayCommand]
    private Task SeeRecentPublicationsAsync() => OpenTopLevelQueueAsync("completed");

    private Task OpenTopLevelQueueAsync(string section)
    {
        queueBatch = null;
        SetQueueWorkScope(null);
        queueSection = section;
        queueOffset = 0;
        ResetCompletedHistory();
        updatingQueueFilters = true;
        try
        {
            SelectedQueueAccount = AllQueueAccounts;
            SelectedQueueState = AllQueueStates;
            ResetQueueFolderFilter();
        }
        finally
        {
            updatingQueueFilters = false;
        }
        if (IsQueue)
            return LoadAsync();
        Navigate("queue");
        return NavigationLoad;
    }

    [RelayCommand]
    private Task ShowQueueSectionAsync(string section)
    {
        if (section != queueSection)
        {
            queueSection = section;
            queueOffset = 0;
            ResetCompletedHistory();
            ClearDisplayedQueue();
        }
        QueueCompleted = section == "completed";
        return LoadAsync();
    }

    [RelayCommand]
    private Task MoveQueuePageAsync(string step)
    {
        int pageSize = QueueDisplayPageSize;
        int next = queueOffset + (step == "next" ? pageSize : -pageSize);
        if (next < 0 || next >= queueTotal)
            return Task.CompletedTask;
        queueOffset = next;
        completedMemberOffset = 0;
        ClearDisplayedQueue();
        return LoadAsync();
    }

    public Task LoadAsync() => LoadAsync(null);

    private async Task LoadAsync(string? observedCatalogCursor)
    {
        currentLoad?.Cancel();
        if (client is null)
            return;

        using var load = new CancellationTokenSource();
        currentLoad = load;
        string page = SelectedPage.Id;
        Message = "";
        try
        {
            if (Connection != "本机已连接")
            {
                var health = await client.GetAsync<ServiceHealth>("/api/health", load.Token);
                if (health.Service != "XuzuoStudio")
                    throw new InvalidOperationException("指定地址不是序作工作区服务");
                var service = await client.GetAsync<WorkspaceChanges>("/api/v4/workspace-changes", load.Token);
                await RecoverArrangementAsync(load.Token);
                load.Token.ThrowIfCancellationRequested();
                DispatchMode = service.DispatchMode;
                MusicCatalog.Load((await client.GetAsync<MusicCategoriesResponse>("/api/v4/music-categories", load.Token)).Categories);
                serviceVersion = health.Version;
                WindowTitle = $"序作 · 投稿工作台 {health.Version}";
                RuntimePage!.Updates.Installed = ReleaseUpdateClient.ParseVersion(health.Version);
                // The launcher supervises installed releases; an isolated smoke window never calls GitHub.
                if (NativeDesktopSession.IsSupervised)
                    _ = RuntimePage.Updates.AutoCheckAfterStartupAsync();
                Connection = "本机已连接";
            }

            switch (page)
            {
                case "home":
                    var overviewTask = client.GetAsync<Overview>("/api/v4/overview", load.Token);
                    var recentTask = client.GetAsync<QueuePage>("/api/v4/publication-queue?section=completed&limit=5", load.Token);
                    var guideTask = client.GetAsync<OnboardingProgress>("/api/v4/onboarding", load.Token);
                    var runtimeTask = RuntimePage!.LoadAsync(load.Token);
                    await Task.WhenAll(overviewTask, recentTask, guideTask, runtimeTask);
                    load.Token.ThrowIfCancellationRequested();
                    var overview = await overviewTask;
                    var recent = await recentTask;
                    workspaceCursor = overview.Cursor;
                    RecentPublications = recent.Items.Select(item => new QueueRow(item)).ToArray();
                    ApplyHomeCockpit(overview, recent, RuntimePage.Settings);
                    ApplyGuide(await guideTask);
                    break;
                case "queue":
                    string scope = QueueFilterQuery();
                    var queue = await client.GetAsync<QueuePage>(
                        $"/api/v4/publication-queue?section={queueSection}&offset={queueOffset}&limit={QueueDisplayPageSize}{scope}{CompletedHistoryQuery()}", load.Token);
                    await RefreshHiddenChecksAsync(queue.Section, queue.Items.Select(item => item.Id), load.Token);
                    load.Token.ThrowIfCancellationRequested();
                    workspaceCursor = queue.Cursor;
                    ProcessingLabel = $"处理中  {queue.Counts.Processing}";
                    CompletedLabel = $"已完成  {queue.Counts.Completed}";
                    OnPropertyChanged(nameof(IsBatchView));
                    queueTotal = queue.GroupTotal ?? (queueSection == "completed" ? queue.Counts.Completed : queue.Counts.Processing);
                    int pageCount = queue.Groups?.Length ?? queue.Items.Length;
                    if (queueOffset > 0 && pageCount == 0)
                    {
                        queueOffset = Math.Max(0, (queueTotal - 1) / QueueDisplayPageSize) * QueueDisplayPageSize;
                        await LoadAsync();
                        break;
                    }
                    QueueRange = queue.Groups is not null
                        ? pageCount == 0 ? "暂无完成批次" : $"批次 {queue.Offset + 1}–{queue.Offset + pageCount} / {queueTotal}"
                        : pageCount == 0 ? "暂无任务" : $"{queue.Offset + 1}–{queue.Offset + pageCount} / {queueTotal}";
                    if (queue.Groups is not null)
                        completedMemberOffset = queue.MemberOffset;
                    DisplayQueue(queue);
                    break;
                case "accounts":
                    await AccountsPage!.LoadAsync(load.Token);
                    break;
                case "guide":
                    var progress = await client.GetAsync<OnboardingProgress>("/api/v4/onboarding", load.Token);
                    load.Token.ThrowIfCancellationRequested();
                    ApplyGuide(progress);
                    break;
                case "settings":
                    await RuntimePage!.LoadAsync(load.Token);
                    DispatchMode = RuntimePage.Settings!.DispatchMode;
                    break;
                case "trash":
                    var trash = await client.GetAsync<ItemsResponse<TrashItem>>("/api/v4/trash", load.Token);
                    load.Token.ThrowIfCancellationRequested();
                    var checkedTrash = TrashRows.Where(row => row.IsChecked).Select(row => (row.Item.Resource, row.Item.Id)).ToHashSet();
                    TrashRows = trash.Items.Select(item => new TrashRow(item) { IsChecked = checkedTrash.Contains((item.Resource, item.Id)) }).ToArray();
                    break;
                default:
                    // Sample before reading the catalog so a concurrent write remains observable.
                    string catalogCursor = observedCatalogCursor ??
                        (await client.GetAsync<WorkspaceChanges>("/api/v4/workspace-changes", load.Token)).Cursor;
                    var loaded = await LoadCatalogAsync(page, load.Token);
                    load.Token.ThrowIfCancellationRequested();
                    SetCatalogRows(loaded);
                    DisplayRows();
                    workspaceCursor = catalogCursor;
                    break;
            }
            if (!load.IsCancellationRequested)
                pollFailures = 0;
        }
        catch (OperationCanceledException) when (load.IsCancellationRequested) { }
        catch (ServiceException error) when (error.Code == "workspace_instance_changed")
        {
            MarkDisconnected();
            Message = error.Message;
        }
        catch (ServiceException error) when ((int)error.StatusCode >= 500 || Connection != "本机已连接")
        {
            MarkDisconnected();
        }
        catch (InvalidOperationException error) { Message = error.Message; }
        catch (Exception error) when (error is HttpRequestException or JsonException or OperationCanceledException)
        {
            MarkDisconnected();
        }
        finally
        {
            if (currentLoad == load)
                currentLoad = null;
        }
    }

    private void MarkDisconnected()
    {
        Connection = "连接暂不可用";
        DispatchMode = "offline";
        workspaceCursor = null;
        Message = "无法连接本机工作区，正在重试。也可以点击“重新连接”。";
    }

    internal async Task RefreshProgressAsync(CancellationToken cancellation)
    {
        string page = SelectedPage.Id;
        bool catalog = IsCatalog;
        bool monitor = workspaceCursor is not null && (IsQueue || IsHome || catalog);
        bool checkDispatch = monitor || DispatchMode == "starting";
        var accountScope = accountActivityScope;
        if (client is null || currentLoad is not null || Changing || polling || cancellation.IsCancellationRequested)
            return;
        polling = true;
        string? cursor = workspaceCursor;
        try
        {
            if (!checkDispatch || Connection != "本机已连接")
            {
                var health = await client.GetAsync<ServiceHealth>("/api/health", cancellation);
                if (health.Service != "XuzuoStudio")
                    throw new InvalidOperationException("指定地址不是序作工作区服务");
                if (Connection != "本机已连接")
                {
                    if (currentLoad is null && !Changing && !cancellation.IsCancellationRequested)
                        await LoadAsync();
                    pollFailures = 0;
                    return;
                }
            }
            if (accountScope is not null && AccountsPage is { } accounts)
            {
                using var accountRead = CancellationTokenSource.CreateLinkedTokenSource(cancellation, accountScope.Token);
                await accounts.RefreshActivityAsync(accountRead.Token);
            }
            if (checkDispatch)
            {
                var update = await client.GetAsync<WorkspaceChanges>("/api/v4/workspace-changes", cancellation);
                DispatchMode = update.DispatchMode;
                if (monitor && SelectedPage.Id == page && workspaceCursor == cursor && update.Cursor != cursor &&
                    !Changing && currentLoad is null)
                {
                    if (!catalog)
                        await LoadAsync();
                    else if (Environment.TickCount64 >= nextCatalogRefresh)
                    {
                        nextCatalogRefresh = Environment.TickCount64 + CatalogRefreshIntervalMs;
                        await LoadAsync(update.Cursor);
                    }
                }
                if (IsQueue && CanShowExecutionPreview && PreviewPage is { IsOpen: true } preview)
                    await preview.RefreshAsync(() => QueueRows, cancellation);
            }
            if (IsGuiding && !cancellation.IsCancellationRequested)
                ApplyGuide(await client.GetAsync<OnboardingProgress>("/api/v4/onboarding", cancellation));
            pollFailures = 0;
        }
        catch (OperationCanceledException) when (cancellation.IsCancellationRequested || accountScope?.IsCancellationRequested == true) { }
        catch (ServiceException error) when (error.Code == "workspace_instance_changed")
        {
            MarkDisconnected();
            Message = error.Message;
        }
        catch (Exception error) when (error is HttpRequestException or JsonException or InvalidOperationException or OperationCanceledException)
        {
            if (SelectedPage.Id == page && currentLoad is null && ++pollFailures >= 2)
                MarkDisconnected();
        }
        finally
        {
            polling = false;
        }
    }

    private async Task<CatalogRow[]> LoadCatalogAsync(string page, CancellationToken cancellation)
    {
        if (page == "works")
        {
            var works = client!.GetAsync<ItemsResponse<WorkItem>>("/api/v2/works", cancellation);
            var library = client.GetAsync<LibraryFolderSnapshot>("/api/v2/library-folders", cancellation);
            await Task.WhenAll(works, library);
            cancellation.ThrowIfCancellationRequested();
            var folders = await library;
            var data = await works;
            var counts = new Dictionary<string, int>(StringComparer.Ordinal)
            {
                ["all"] = data.Items.Count(),
                ["unfiled"] = data.Items.Count(work => string.IsNullOrEmpty(work.FolderId) &&
                                                       (work.CategoryPath is null || work.CategoryPath.Length == 0))
            };
            foreach (var group in data.Items.Where(work => !string.IsNullOrEmpty(work.FolderId))
                         .GroupBy(work => work.FolderId!))
                counts["work:" + group.Key] = group.Count();
            WorksFolderTree.LoadWorks(folders.Items, folders.Revision, counts);
            return data.Items.Select(work => new CatalogRow(WorkName(work), work.Kind == "video" ? "视频" : "图文",
                work.UpdatedAt ?? "", Category(work.CategoryPath), work.Id,
                work.LatestAcceptedAt ?? "", $"{work.AcceptedAccountCount} 个账号 · {work.AcceptedSubmissionCount} 次",
                work.Revision, work.Publication?.Mode == "platform_scheduled" ? $"定时 {work.Publication.ScheduledLabel}" : "立即发布",
                work.Locked, work.FolderId, work.CategoryPath, work.LatestAcceptedAccountName, work.HasRelatedQueueEntries,
                new CatalogSearchFields([work.Body], work.Tags, work.Assets, work.CategoryPath, work.AcceptedAccountNames),
                tags: work.Tags)).ToArray();
        }
        if (page == "receipts")
        {
            var data = await client!.GetAsync<ItemsResponse<ReceiptItem>>("/api/v2/receipts", cancellation);
            cancellation.ThrowIfCancellationRequested();
            var records = data.Items.Select(receipt =>
            {
                var snapshot = receipt.Snapshot;
                var path = receipt.CatalogCategoryPath;
                return new CatalogRow(snapshot?.Label ?? "历史作品", receipt.AccountName ?? "历史账号",
                    receipt.AcceptedAt ?? receipt.SubmittedAt ?? receipt.CreatedAt ?? "", Category(path), receipt.Id,
                    revision: receipt.Revision, categoryPath: path,
                    searchFields: new CatalogSearchFields([snapshot?.Body, snapshot?.DescriptionBody, snapshot?.PlatformTitle],
                        snapshot?.Tags, snapshot?.Assets, path, originalCategory: receipt.OriginalCategoryPath),
                    receiptCanRecycle: receipt.AllowedActions?.Contains("trash", StringComparer.Ordinal) == true,
                    receiptRecycleReason: receipt.TrashBlockReason);
            }).ToArray();
            ReceiptFolderTree.LoadReceipts(records.Select(row => row.CategoryPath));
            return records;
        }
        return [];
    }

    private void DisplayRows()
    {
        if (!IsCatalog)
            return;
        string? selectedId = CurrentCatalogRow?.Id;
        IEnumerable<CatalogRow> result = sourceRows.Where(row => ActiveFolderTree.Includes(row.FolderId, row.CategoryPath));
        string query = Search.Trim();
        if (query.Length > 0)
        {
            string topicQuery = query.Replace('＃', '#');
            string pathQuery = query.Replace('\\', '/');
            result = result.Where(row => row.Name.Contains(query, StringComparison.OrdinalIgnoreCase)
                || row.Detail.Contains(query, StringComparison.OrdinalIgnoreCase)
                || row.Category.Contains(query, StringComparison.OrdinalIgnoreCase)
                || row.LatestAccount?.Contains(query, StringComparison.OrdinalIgnoreCase) == true
                || row.SearchFields?.Matches(query, topicQuery, pathQuery) == true);
        }
        var comparison = StringComparer.Create(Chinese, ignoreCase: true);
        Rows = SortIndex switch
        {
            1 => result.OrderBy(row => SelectedPage.Id == "works" ? row.Category : row.Detail, comparison)
                .ThenBy(row => row.Name, comparison).ToArray(),
            2 => result.OrderBy(row => row.AlphabeticName, StringComparer.OrdinalIgnoreCase)
                .ThenBy(row => row.Name, comparison).ToArray(),
            3 when IsWorks => result.OrderByDescending(row => row.LatestPublicationTime).ThenBy(row => row.Name, comparison).ToArray(),
            4 when IsWorks => result.OrderBy(row => string.IsNullOrEmpty(row.LatestAccount)).ThenBy(row => row.LatestAccount, comparison)
                .ThenBy(row => row.Name, comparison).ToArray(),
            _ => result.OrderByDescending(row => row.SortTime).ToArray()
        };
        if (selectedId is not null)
            CurrentCatalogRow = Rows.FirstOrDefault(row => row.Id == selectedId);
    }

    private static string Category(string[]? path) => path is { Length: > 0 } ? string.Join(" / ", path) : "未分类";

    private static string WorkName(WorkItem? work) =>
        work is null ? "历史作品" : string.IsNullOrWhiteSpace(work.Title)
            ? work.Body?.Split('\n', StringSplitOptions.RemoveEmptyEntries | StringSplitOptions.TrimEntries).FirstOrDefault() ?? "未填写文案"
            : work.Title;

    public void Dispose()
    {
        currentLoad?.Cancel();
        accountActivityScope?.Cancel();
        accountActivityScope?.Dispose();
        PreviewPage?.Dispose();
        AccountsPage?.Dispose();
        RuntimePage?.Updates.Close();
        client?.Dispose();
    }
}
