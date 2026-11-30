using CommunityToolkit.Mvvm.ComponentModel;
using CommunityToolkit.Mvvm.Input;

namespace Xuzuo.Desktop;

internal sealed partial class ReceiptDetailsViewModel : ObservableObject, IDisposable
{
    private readonly WorkspaceClient client;
    private ReceiptItem current;
    private SupplyLinkRequest? pendingLink;

    [ObservableProperty]
    [NotifyPropertyChangedFor(nameof(HasLinkControls))]
    private bool editingLink;

    [ObservableProperty]
    [NotifyCanExecuteChangedFor(nameof(SaveLinkCommand))]
    private string linkText = "";

    [ObservableProperty]
    [NotifyPropertyChangedFor(nameof(CanClose))]
    [NotifyCanExecuteChangedFor(nameof(SaveLinkCommand))]
    private bool savingLink;

    [ObservableProperty]
    [NotifyPropertyChangedFor(nameof(HasLinkMessage))]
    private string linkMessage = "";

    public ReceiptDetailsViewModel(ReceiptItem receipt, WorkspaceClient client)
    {
        this.client = client;
        current = receipt;
        var snapshot = receipt.Snapshot;
        Title = string.IsNullOrWhiteSpace(snapshot?.PlatformTitle) ? snapshot?.Label ?? "历史作品" : snapshot.PlatformTitle;
        Description = snapshot?.DescriptionBody ?? snapshot?.Body ?? "";
        Topics = string.Join(" ", (snapshot?.Tags ?? []).Select(tag => "#" + tag.TrimStart('#')));
        var directories = receipt.CatalogCategoryPath ?? [];
        Directory = DisplayDirectory(directories);
        OriginalDirectory = receipt.OriginalCategoryPath is { } original && !original.SequenceEqual(directories)
            ? DisplayDirectory(original) : "";
        Kind = snapshot?.Kind switch { "video" => "视频", "image" => "图文", _ => "类型待核实" };
        Account = string.Join(" / ", new[] { receipt.PlatformName, receipt.AccountName ?? "历史账号" }
            .Where(value => !string.IsNullOrEmpty(value)));
        bool confirmedManually = receipt.SubmissionEvidence?.Kind == "creator_center_user_confirmation";
        bool platformTime = receipt.Accepted && receipt.Source == "platform" && receipt.SubmittedAtSource != "published_at";
        TimeLabel = confirmedManually ? "本机提交时间" : platformTime ? "平台接收时间" : "登记投稿时间";
        string? timestamp = receipt.AcceptedAt ?? receipt.SubmittedAt;
        SubmissionTime = string.IsNullOrEmpty(timestamp) ? "待核实" : QueueRow.TimeLabel(timestamp);
        string? planned = receipt.PlatformPublishAt ?? (receipt.ExecutionMethod == "local_scheduled" ? receipt.LocalDueAt : null);
        ExpectedPublicAt = string.IsNullOrWhiteSpace(planned) ? receipt.RequestedPublishDate ?? "" : QueueRow.TimeLabel(planned);
        HistoricalStatus = receipt.Status switch
        {
            "reviewing" => "审核中",
            "rejected" => "审核未通过",
            "public" => "公开",
            "unavailable" => "不可见",
            _ => ""
        };
        Screenshots = new WorkAssetsViewModel(client, receipt.Screenshots, canReorder: false);
        Originals = new WorkAssetsViewModel(client, snapshot?.Assets, canReorder: false);
    }

    public string WindowTitle => string.IsNullOrEmpty(current.TrashedAt) ? "发布记录" : "回收站 · 发布记录";
    public string Title { get; }
    public string Description { get; }
    public string Topics { get; }
    public string Account { get; }
    public string Kind { get; }
    public string Directory { get; }
    public string OriginalDirectory { get; }
    public bool HasDifferentOriginalDirectory => OriginalDirectory.Length > 0;
    public string TimeLabel { get; }
    public string SubmissionTime { get; }
    public string ExpectedPublicAt { get; }
    public bool HasExpectedPublicAt => ExpectedPublicAt.Length > 0;
    public string SubmissionStatus => current.PlanCancelled ? "关联投稿已取消" : current.Accepted ? "平台已接收"
        : current.Status == "failed" ? "投稿未完成" : "接收状态待核实";
    public string HistoricalStatus { get; }
    public bool HasHistoricalStatus => HistoricalStatus.Length > 0;
    public string HistoricalStatusAccessibilityName => $"历史登记状态，{HistoricalStatus}";
    public bool HasCollectionStatus => current.Collection is not null || current.Accepted;
    public string CollectionStatus => current.Collection is { } collection
        ? collection.StateLabel ?? "状态待核对" : "暂无采集通知";
    public string? CollectionMessage => string.IsNullOrWhiteSpace(current.Collection?.Message) ? null : current.Collection.Message;
    public string CollectionAccessibilityName => CollectionMessage is null
        ? $"采集联动，{CollectionStatus}" : $"采集联动，{CollectionStatus}。{CollectionMessage}";
    public string CaptureStatus => current.Capture?.Label ?? (Screenshots.Items.Length > 0 ? "已保存截图"
        : Kind == "图文" ? "可查看原图" : "尚无页面截图");
    public WorkAssetsViewModel Screenshots { get; }
    public WorkAssetsViewModel Originals { get; }
    public string ScreenshotTab => $"页面截图 {Screenshots.Items.Length}";
    public string OriginalTab => $"原始素材 {Originals.Items.Length}";
    public int EvidenceIndex => Screenshots.Items.Length > 0 ? 0 : 1;
    public string? RecordedPublicationUrl => current.RecordedPublicationUrl;
    public bool HasRecordedPublicationUrl => !string.IsNullOrEmpty(RecordedPublicationUrl);
    public bool HasLinkControls => EditingLink || HasRecordedPublicationUrl;
    public bool CanSupplyLink => current.Accepted && !current.PlanCancelled && string.IsNullOrEmpty(current.TrashedAt)
        && !HasRecordedPublicationUrl && current.AllowedActions?.Contains("supply-link") == true;
    public bool CanClose => !SavingLink;
    public bool HasLinkMessage => LinkMessage.Length > 0;

    partial void OnEditingLinkChanged(bool value) => SaveLinkCommand.NotifyCanExecuteChanged();

    [RelayCommand]
    private void EditLink()
    {
        if (CanSupplyLink)
            EditingLink = true;
    }

    [RelayCommand]
    private void CancelLink()
    {
        if (SavingLink)
            return;
        EditingLink = false;
        LinkText = LinkMessage = "";
    }

    private bool CanSaveLink() => CanSupplyLink && EditingLink && !SavingLink && !string.IsNullOrWhiteSpace(LinkText);

    [RelayCommand(CanExecute = nameof(CanSaveLink))]
    private async Task SaveLinkAsync()
    {
        if (!CanSaveLink())
            return;
        string url = LinkText.Trim();
        if (pendingLink is not { } request || request.Url != url || request.ExpectedRevision != current.Revision)
            pendingLink = request = new(url, current.Revision, Guid.NewGuid().ToString("N"));

        SavingLink = true;
        LinkMessage = "正在保存作品链接…";
        try
        {
            var result = await client.WriteAsync<ActionResult>(HttpMethod.Post, $"/api/v4/receipts/{current.Id}/supply-link", request);
            if (!result.Ok)
                throw new InvalidOperationException("本机服务没有确认保存链接");
            ClearLinkAction();
            LinkMessage = await RefreshLinkStateAsync() ? "已保存作品链接。" : "已保存作品链接。重新打开可查看最新进度。";
        }
        catch (ServiceException error)
        {
            if (error.Code is "receipt_target_readonly" or "receipt_link_unavailable" or "not_found")
            {
                ClearLinkAction();
                await RefreshLinkStateAsync();
            }
            else if (error.Code == "revision_conflict")
                await RefreshLinkStateAsync();
            LinkMessage = error.Message;
        }
        catch (Exception error) when (IsLinkConnectionError(error))
        {
            LinkMessage = "暂未收到保存结果。可以再次保存以核对结果。";
        }
        finally
        {
            SavingLink = false;
        }
    }

    private void ClearLinkAction()
    {
        current = current with { AllowedActions = current.AllowedActions?.Where(action => action != "supply-link").ToArray() };
        OnPropertyChanged(nameof(CanSupplyLink));
        EditingLink = false;
        LinkText = "";
    }

    private async Task<bool> RefreshLinkStateAsync()
    {
        try
        {
            current = await client.GetAsync<ReceiptItem>($"/api/v2/receipts/{current.Id}");
        }
        catch (Exception error) when (IsLinkConnectionError(error))
        {
            return false;
        }
        if (!CanSupplyLink)
            ClearLinkAction();
        OnPropertyChanged(nameof(CanSupplyLink));
        OnPropertyChanged(nameof(RecordedPublicationUrl));
        OnPropertyChanged(nameof(HasRecordedPublicationUrl));
        OnPropertyChanged(nameof(HasLinkControls));
        SaveLinkCommand.NotifyCanExecuteChanged();
        OnPropertyChanged(nameof(WindowTitle));
        OnPropertyChanged(nameof(SubmissionStatus));
        OnPropertyChanged(nameof(HasCollectionStatus));
        OnPropertyChanged(nameof(CollectionStatus));
        OnPropertyChanged(nameof(CollectionMessage));
        OnPropertyChanged(nameof(CollectionAccessibilityName));
        OnPropertyChanged(nameof(CaptureStatus));
        return true;
    }

    private static bool IsLinkConnectionError(Exception error) =>
        error is HttpRequestException or OperationCanceledException or InvalidOperationException or System.Text.Json.JsonException;

    private sealed record SupplyLinkRequest(string Url, int ExpectedRevision, string IdempotencyKey);

    private static string DisplayDirectory(string[] path) => path.Length > 0 ? string.Join(" / ", path) : "未分类";

    public void Dispose()
    {
        Screenshots.Dispose();
        Originals.Dispose();
    }
}
