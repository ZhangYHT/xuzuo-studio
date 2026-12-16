using System.Text.Json;
using CommunityToolkit.Mvvm.ComponentModel;
using CommunityToolkit.Mvvm.Input;

namespace Xuzuo.Desktop;

internal sealed record RuntimeSettings(string DispatchMode, bool DispatchEnabled, bool PreviewEnabled,
    string? ExecutionError, string? CaptureError, string? CollectionError, CollectionSettings Collection,
    bool PostDelayEnabled, int PostDelayMinSeconds, int PostDelayMaxSeconds);

internal sealed record CollectionSettings(string Endpoint, string DeviceId, bool Enabled, bool CredentialSaved,
    string? CheckedAt, int Revision, int AccountCount, Dictionary<string, int> Counts);

internal sealed partial class RuntimeSettingsViewModel(WorkspaceClient client) : ObservableObject
{
    // Leave the 15-second bridge connection time for the service to return its result.
    private static readonly TimeSpan CollectionCheckTimeout = TimeSpan.FromSeconds(25);

    public CollectionNotificationsViewModel Notifications { get; } = new(client);
    public StorageRetentionViewModel Retention { get; } = new(client);
    public ReleaseUpdatesViewModel Updates { get; } = new(ReleaseUpdateClient.Public);

    [ObservableProperty] private RuntimeSettings? settings;
    [ObservableProperty] private string endpoint = "";
    [ObservableProperty] private string deviceId = "";
    [ObservableProperty] private bool collectionEnabled;
    [ObservableProperty] private bool postDelayEnabled;
    [ObservableProperty] private decimal? minimumDelay;
    [ObservableProperty] private decimal? maximumDelay;
    [ObservableProperty] private string message = "";
    [ObservableProperty] private bool changing;

    public string ExecutorState => Settings switch
    {
        { DispatchMode: "isolated" } => "隔离验收 · 投稿执行器已关闭",
        { DispatchMode: "starting" } => "投稿执行器正在启动",
        { DispatchEnabled: true } => "正在接领队列任务",
        { DispatchEnabled: false } => "已暂停接领 · 从队列选择任务可继续",
        _ => "正在读取运行状态"
    };
    /// <summary>Short form for the workbench health card, where the full sentence would wrap.</summary>
    public string ExecutorSummary => Settings switch
    {
        { DispatchMode: "isolated" } => "隔离验收 · 已关闭",
        { DispatchMode: "starting" } => "正在启动",
        { DispatchEnabled: true } => "正在接领任务",
        { DispatchEnabled: false } => "已暂停接领",
        _ => "未读取"
    };

    public string CredentialState => Settings?.Collection.CredentialSaved == true
        ? "凭据已配置"
        : "首次核对连接时自动登记本机；也可粘贴管理员提供的设备凭据";
    public string LastConnection => Settings?.Collection.CheckedAt is { Length: > 0 } checkedAt
        ? $"最近连接 {QueueRow.TimeLabel(checkedAt)} · {Settings.Collection.AccountCount} 个可用账号"
        : "尚未核对联动连接";
    public string CollectionProgress => Settings?.Collection.Counts is { } counts
        ? $"待发送 {counts.GetValueOrDefault("pending")} · 已同步 {counts.GetValueOrDefault("synced")}" : "";
    public string RuntimeErrors => string.Join("\n", new[] { Settings?.ExecutionError, Settings?.CaptureError, Settings?.CollectionError }
        .Where(error => !string.IsNullOrWhiteSpace(error)));
    public bool CanPause => !Changing && Settings is { DispatchMode: "ready", DispatchEnabled: true };
    public string PreviewButtonLabel => Settings?.PreviewEnabled == true ? "关闭画面采集" : "开启画面采集";
    public bool CanConfigure => !Changing && Settings is not null;
    public bool CanCheckConnection => !Changing && !string.IsNullOrWhiteSpace(Settings?.Collection.Endpoint);

    partial void OnSettingsChanged(RuntimeSettings? value)
    {
        OnPropertyChanged(nameof(ExecutorState));
        OnPropertyChanged(nameof(ExecutorSummary));
        OnPropertyChanged(nameof(CredentialState));
        OnPropertyChanged(nameof(LastConnection));
        OnPropertyChanged(nameof(CollectionProgress));
        OnPropertyChanged(nameof(RuntimeErrors));
        OnPropertyChanged(nameof(PreviewButtonLabel));
        UpdateActions();
    }

    partial void OnChangingChanged(bool value) => UpdateActions();

    private void UpdateActions()
    {
        OnPropertyChanged(nameof(CanConfigure));
        OnPropertyChanged(nameof(CanPause));
        OnPropertyChanged(nameof(CanCheckConnection));
    }

    public async Task LoadAsync(CancellationToken cancellation = default)
    {
        var runtime = await client.GetAsync<RuntimeSettings>("/api/v4/runtime-settings", cancellation);
        cancellation.ThrowIfCancellationRequested();
        Settings = runtime;
        Endpoint = runtime.Collection.Endpoint;
        DeviceId = runtime.Collection.DeviceId;
        CollectionEnabled = runtime.Collection.Enabled;
        PostDelayEnabled = runtime.PostDelayEnabled;
        MinimumDelay = runtime.PostDelayMinSeconds;
        MaximumDelay = runtime.PostDelayMaxSeconds;
        if (Retention.IsOpen)
            await Retention.LoadAsync(cancellation);
    }

    [RelayCommand]
    private Task SavePostDelayAsync() => CanConfigure ? RunAsync(async () =>
    {
        if (PostDelayEnabled && (MinimumDelay is not { } min || MaximumDelay is not { } max ||
            min < 0 || max > 3600 || min > max || min != decimal.Truncate(min) || max != decimal.Truncate(max)))
            throw new InvalidOperationException("请输入 0 至 3600 的整数秒，最长间隔须大于等于最短间隔。");
        await client.WriteAsync<ActionResult>(HttpMethod.Post, "/api/v2/executor", new
        {
            PostDelayEnabled,
            PostDelayMinSeconds = PostDelayEnabled ? (int)MinimumDelay!.Value : Settings!.PostDelayMinSeconds,
            PostDelayMaxSeconds = PostDelayEnabled ? (int)MaximumDelay!.Value : Settings!.PostDelayMaxSeconds
        });
        return PostDelayEnabled ? "已保存作品间隔，将从下一次作品结束时使用。" : "已关闭作品间隔。";
    }) : Task.CompletedTask;

    [RelayCommand]
    private Task PauseClaimingAsync() => CanPause ? RunAsync(async () =>
    {
        await client.WriteAsync<ActionResult>(HttpMethod.Post, "/api/v2/executor", new { Enabled = false });
        return "后续任务已暂停接领。正在执行的稿件会继续处理。";
    }) : Task.CompletedTask;

    [RelayCommand]
    private Task TogglePreviewAsync() => CanConfigure ? RunAsync(async () =>
    {
        bool enabled = Settings?.PreviewEnabled != true;
        await client.WriteAsync<ActionResult>(HttpMethod.Post, "/api/v2/executor", new { PreviewEnabled = enabled });
        return enabled ? "已开启投稿画面采集。" : "已关闭投稿画面采集。";
    }) : Task.CompletedTask;

    public Task SaveCollectionAsync(string? credential) => CanConfigure ? RunAsync(async () =>
    {
        var data = new Dictionary<string, object>
        {
            ["endpoint"] = Endpoint.Trim(), ["device_id"] = DeviceId.Trim(), ["enabled"] = CollectionEnabled,
            ["expected_revision"] = Settings!.Collection.Revision
        };
        if (!string.IsNullOrWhiteSpace(credential))
            data["token"] = credential.Trim();
        await client.WriteAsync<ActionResult>(HttpMethod.Post, "/api/v2/integration/config", data);
        return "联动配置已保存。";
    }) : Task.CompletedTask;

    [RelayCommand]
    private Task CheckCollectionAsync() => CanCheckConnection ? RunAsync(async () =>
    {
        await client.WriteAsync<ActionResult>(HttpMethod.Post, "/api/v2/integration/accounts", new { }, timeout: CollectionCheckTimeout);
        return "采集账号列表已刷新。";
    }, "正在核对采集连接…") : Task.CompletedTask;

    private async Task RunAsync(Func<Task<string>> action, string progress = "")
    {
        Changing = true;
        Message = progress;
        try
        {
            Message = await action();
            await LoadAsync();
        }
        catch (InvalidOperationException error) { Message = error.Message; }
        catch (Exception error) when (error is HttpRequestException or JsonException or OperationCanceledException)
        {
            Message = "操作结果暂未返回，请刷新运行设置核对。";
        }
        finally { Changing = false; }
    }
}
