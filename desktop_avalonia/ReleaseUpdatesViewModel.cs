using System.Diagnostics;
using System.Text.Json;
using CommunityToolkit.Mvvm.ComponentModel;
using CommunityToolkit.Mvvm.Input;

namespace Xuzuo.Desktop;

internal enum ReleaseUpdatePhase
{
    Idle,
    Checking,
    UpToDate,
    Available,
    Postponed,
    Skipped,
    Downloading,
    Verifying,
    ReadyToInstall,
    Installing,
    Failed,
}

/// <summary>Manual and background update flow for「运行设置 → 软件更新」.</summary>
internal sealed partial class ReleaseUpdatesViewModel : ObservableObject
{
    private const int ProgressIntervalMilliseconds = 90;
    private const int AutoCheckDelaySeconds = 3;
    private const int RemindLaterDays = 3;
    private const string FailureAdvice = "\n\n可先关闭系统代理后重试，或打开 GitHub 发布页手动下载安装。";

    private readonly ReleaseUpdateClient client;
    private readonly IUpdatePreferences preferences;
    private readonly Func<Version, string> downloadFolder;
    private CancellationTokenSource? operation;
    private bool autoChecked;
    private bool closed;
    private long lastProgressTick;
    private long lastSampleTick;
    private long lastSampleBytes;
    private double transferRate;

    internal ReleaseUpdatesViewModel(ReleaseUpdateClient client, IUpdatePreferences? preferences = null,
        Func<Version, string>? downloadFolder = null, Action<Uri>? downloadPageLauncher = null)
    {
        this.client = client;
        this.preferences = preferences ?? new RegistryUpdatePreferences();
        this.downloadFolder = downloadFolder ?? ReleaseUpdateClient.DownloadFolder;
        DownloadPageLauncher = downloadPageLauncher;
    }

    /// <summary>Set by the window: verifies the saved installer, asks the launcher to install it and exits.</summary>
    internal Func<string, CancellationToken, Task<bool>>? InstallRequest { get; set; }
    internal Func<Task<bool>>? ConfirmInstall { get; set; }
    /// <summary>Set by the view (or injected in tests): opens the public releases/tag page for a manual download.</summary>
    internal Action<Uri>? DownloadPageLauncher { get; set; }

    [ObservableProperty] private Version? installed;
    [ObservableProperty] private ReleaseUpdate? update;
    [ObservableProperty] private ReleaseUpdatePhase phase;
    [ObservableProperty] private string message = "";
    [ObservableProperty] private string phaseLabel = "";
    [ObservableProperty] private string progressDetail = "";
    [ObservableProperty] private string percentText = "";
    [ObservableProperty] private double progressPercent;
    [ObservableProperty] private bool progressVisible;

    public string CurrentVersion => Installed?.ToString() ?? "读取中";
    public string UpdateVersion => Update is { } release
        ? $"可更新至 {release.Version} · Windows x64（当前 {CurrentVersion}）" : "";
    public string ReleaseNotes => Update?.NotesText is { Length: > 0 } notes ? notes : "更新日志暂缺。";
    public bool HasUpdate => Update is not null;
    public bool HasUnseenUpdate => Phase == ReleaseUpdatePhase.Available;
    public bool IsBusy => Phase is ReleaseUpdatePhase.Checking or ReleaseUpdatePhase.Downloading or
        ReleaseUpdatePhase.Verifying or ReleaseUpdatePhase.Installing;
    public bool CanCheck => Installed is not null && !IsBusy;
    public bool CanCancel => Phase is ReleaseUpdatePhase.Checking or ReleaseUpdatePhase.Downloading or
        ReleaseUpdatePhase.Verifying;
    public bool CanInstall => HasUpdate && !IsBusy;
    public bool CanSkip => HasUpdate && !IsBusy;
    public bool CanOpenDownloadPage => HasUpdate;
    public string PrimaryActionLabel => Phase switch
    {
        ReleaseUpdatePhase.Downloading => "正在下载…",
        ReleaseUpdatePhase.Verifying => "正在校验…",
        ReleaseUpdatePhase.Installing => "正在安装…",
        ReleaseUpdatePhase.Failed => "重试下载并安装",
        _ => "下载并安装更新",
    };
    public string StatusLabel => Phase switch
    {
        ReleaseUpdatePhase.Checking => "检查中",
        ReleaseUpdatePhase.UpToDate => "已是最新正式版",
        ReleaseUpdatePhase.Available => $"发现新版本 {Update?.Version}",
        ReleaseUpdatePhase.Postponed => "已稍后提醒",
        ReleaseUpdatePhase.Skipped => "已跳过此版本",
        ReleaseUpdatePhase.Downloading => "正在下载",
        ReleaseUpdatePhase.Verifying => "正在校验",
        ReleaseUpdatePhase.ReadyToInstall => "待安装",
        ReleaseUpdatePhase.Installing => "安装中",
        ReleaseUpdatePhase.Failed => "更新失败",
        _ => "",
    };

    public bool AutoCheckEnabled
    {
        get => preferences.AutoCheck;
        set
        {
            if (preferences.AutoCheck == value)
                return;
            preferences.SetAutoCheck(value);
            OnPropertyChanged();
        }
    }

    partial void OnInstalledChanged(Version? value) => NotifyComputed();

    partial void OnUpdateChanged(ReleaseUpdate? value) => NotifyComputed();

    partial void OnPhaseChanged(ReleaseUpdatePhase value)
    {
        ProgressVisible = value is ReleaseUpdatePhase.Downloading or ReleaseUpdatePhase.Verifying;
        NotifyComputed();
    }

    private void NotifyComputed()
    {
        OnPropertyChanged(nameof(CurrentVersion));
        OnPropertyChanged(nameof(UpdateVersion));
        OnPropertyChanged(nameof(ReleaseNotes));
        OnPropertyChanged(nameof(HasUpdate));
        OnPropertyChanged(nameof(HasUnseenUpdate));
        OnPropertyChanged(nameof(IsBusy));
        OnPropertyChanged(nameof(CanCheck));
        OnPropertyChanged(nameof(CanCancel));
        OnPropertyChanged(nameof(CanInstall));
        OnPropertyChanged(nameof(CanSkip));
        OnPropertyChanged(nameof(PrimaryActionLabel));
        OnPropertyChanged(nameof(StatusLabel));
        CheckCommand.NotifyCanExecuteChanged();
        InstallCommand.NotifyCanExecuteChanged();
        CancelCommand.NotifyCanExecuteChanged();
        SkipVersionCommand.NotifyCanExecuteChanged();
        RemindLaterCommand.NotifyCanExecuteChanged();
        OpenDownloadPageCommand.NotifyCanExecuteChanged();
    }

    [RelayCommand(CanExecute = nameof(CanCheck))]
    private Task CheckAsync() => RunAsync(automatic: false, async token =>
    {
        Phase = ReleaseUpdatePhase.Checking;
        PhaseLabel = "正在检查更新";
        ProgressVisible = false;
        ResetProgress();
        Message = "正在检查更新…";
        ApplyFound(await client.CheckAsync(Installed!, token), automatic: false);
    });

    [RelayCommand(CanExecute = nameof(CanInstall))]
    private Task InstallAsync() => Update is { } release && !IsBusy ? RunAsync(automatic: false, async token =>
    {
        if (ConfirmInstall is { } confirm && !await confirm())
        {
            Message = "已取消更新安装。";
            return;
        }
        Phase = ReleaseUpdatePhase.Downloading;
        PhaseLabel = "正在下载安装包";
        Message = "";
        ResetProgress();
        string folder = downloadFolder(release.Version);
        string path = await client.DownloadAsync(release, folder, ApplyProgress, token);
        token.ThrowIfCancellationRequested();
        // Re-hash the file on disk right before it can reach the installer.
        Phase = ReleaseUpdatePhase.Verifying;
        PhaseLabel = "正在校验安装包 SHA-256";
        ResetProgress();
        await client.VerifyFileAsync(path, release, ApplyProgress, token);
        token.ThrowIfCancellationRequested();
        Phase = ReleaseUpdatePhase.ReadyToInstall;
        Message = "安装包已通过 SHA-256 校验。";
        if (InstallRequest is not { } request)
        {
            Message = "安装包已通过 SHA-256 校验，保存在：" + path +
                "\n当前启动方式不支持自动安装，请退出序作后手动运行安装包。";
            return;
        }
        Phase = ReleaseUpdatePhase.Installing;
        PhaseLabel = "正在启动安装程序";
        Message = "序作将退出并安装更新，完成后会自动重新打开。本地工作区、账号和登录数据都会保留；" +
            "如果发布队列正在执行投稿，请等本条完成后再更新。";
        if (await request(path, token))
            return;
        token.ThrowIfCancellationRequested();
        NativeDesktopSession.CancelUpdateInstall();
        Fail("无法安排自动安装。请重试，或退出序作后手动运行已校验的安装包：" + path);
    }) : Task.CompletedTask;

    [RelayCommand(CanExecute = nameof(CanSkip))]
    private void SkipVersion()
    {
        if (Update is not { } release)
            return;
        preferences.SetSkippedVersion(release.Version);
        Phase = ReleaseUpdatePhase.Skipped;
        Message = $"已跳过 {release.Version} 的更新提醒。下一个正式版发布后仍会提示。";
    }

    [RelayCommand(CanExecute = nameof(CanSkip))]
    private void RemindLater()
    {
        if (Update is not { } release)
            return;
        var after = DateTimeOffset.UtcNow.AddDays(RemindLaterDays);
        preferences.SetReminder(release.Version, after);
        Phase = ReleaseUpdatePhase.Postponed;
        Message = $"已设置稍后提醒：{after.ToLocalTime():M月d日 HH:mm} 后再次检查。也可以现在下载安装。";
    }

    [RelayCommand(CanExecute = nameof(CanCancel))]
    private void Cancel() => operation?.Cancel();

    /// <summary>Manual download entry: opens the published releases/tag page instead of the in-app installer.</summary>
    [RelayCommand(CanExecute = nameof(CanOpenDownloadPage))]
    private void OpenDownloadPage()
    {
        if (Update is not { } release || DownloadPageLauncher is not { } launch)
        {
            Message = "暂时无法打开下载页，请在浏览器中访问 GitHub 发布页手动下载安装。";
            return;
        }
        launch(release.Notes);
    }

    /// <summary>Stops any background work when the settings page or window is being closed.</summary>
    internal void Close()
    {
        closed = true;
        operation?.Cancel();
    }

    /// <summary>One silent check per session; errors never become a visible interruption.</summary>
    internal async Task AutoCheckAsync()
    {
        if (closed || autoChecked || !preferences.AutoCheck || Installed is null || IsBusy)
            return;
        autoChecked = true;
        await RunAsync(automatic: true, async token =>
        {
            Phase = ReleaseUpdatePhase.Checking;
            ApplyFound(await client.CheckAsync(Installed!, token), automatic: true);
        });
    }

    /// <summary>Waits out the initial window load before the background check starts.</summary>
    internal async Task AutoCheckAfterStartupAsync()
    {
        try { await Task.Delay(TimeSpan.FromSeconds(AutoCheckDelaySeconds)); }
        catch (OperationCanceledException) { return; }
        await AutoCheckAsync();
    }

    private void ApplyFound(ReleaseUpdate? found, bool automatic)
    {
        Update = found;
        if (found is null)
        {
            Phase = ReleaseUpdatePhase.UpToDate;
            Message = "当前已是最新正式版。";
            return;
        }
        if (!automatic)
        {
            Phase = ReleaseUpdatePhase.Available;
            Message = "";
            return;
        }
        if (preferences.SkippedVersion is { } skipped && skipped >= found.Version)
        {
            Phase = ReleaseUpdatePhase.Skipped;
            Message = $"已跳过 {found.Version} 的更新提醒。下一个正式版发布后仍会提示。";
            return;
        }
        if (preferences.Reminder is { } reminder && reminder.Version >= found.Version &&
            reminder.After > DateTimeOffset.UtcNow)
        {
            Phase = ReleaseUpdatePhase.Postponed;
            Message = $"已稍后提醒：{reminder.After.ToLocalTime():M月d日 HH:mm} 后再次检查。";
            return;
        }
        Phase = ReleaseUpdatePhase.Available;
        Message = $"发现新版本 {found.Version}，可下载并由软件完成校验和安装。";
    }

    private async Task RunAsync(bool automatic, Func<CancellationToken, Task> action)
    {
        if (operation is not null)
            return;
        using var cancellation = new CancellationTokenSource();
        operation = cancellation;
        try
        {
            await action(cancellation.Token);
        }
        catch (OperationCanceledException) when (cancellation.IsCancellationRequested)
        {
            if (!automatic)
                SetCancelled();
        }
        catch (OperationCanceledException)
        {
            if (!automatic)
                Fail("连接 GitHub 超时，请稍后再试。");
        }
        catch (Exception error) when (error is InvalidDataException or InvalidOperationException)
        {
            if (!automatic)
                Fail(error.Message);
        }
        catch (JsonException error)
        {
            if (!automatic)
                Fail("GitHub 返回的发行信息无法读取：" + Describe(error));
        }
        catch (HttpRequestException error)
        {
            if (!automatic)
                Fail("连接 GitHub 或下载更新失败：" + Describe(error));
        }
        catch (Exception error) when (error is IOException or UnauthorizedAccessException)
        {
            if (!automatic)
                Fail("无法保存安装包，请检查网络、剩余空间和本机文件夹权限：" + Describe(error));
        }
        catch (Exception error)
        {
            Trace.TraceError("Update operation failed: {0}", error.GetType().Name);
            if (!automatic)
                Fail("更新过程中遇到问题：" + Describe(error));
        }
        finally
        {
            operation = null;
            if (automatic && Phase == ReleaseUpdatePhase.Checking)
            {
                Phase = Update is null ? ReleaseUpdatePhase.Idle : ReleaseUpdatePhase.Available;
                Message = "";
            }
            if (Phase is not (ReleaseUpdatePhase.Downloading or ReleaseUpdatePhase.Verifying))
            {
                ProgressVisible = false;
                if (Phase is not ReleaseUpdatePhase.ReadyToInstall)
                    ResetProgress();
            }
            NotifyComputed();
        }
    }

    private void SetCancelled()
    {
        Message = "操作已取消。";
        ResetProgress();
        Phase = Update is null ? ReleaseUpdatePhase.Idle : ReleaseUpdatePhase.Available;
    }

    private void Fail(string message)
    {
        // Keep the specific status text (e.g. 「没有可公开访问」「GitHub 限制访问」) intact and add an
        // actionable way out: disable the intercepting proxy and retry, or download from the release page.
        Message = message + FailureAdvice;
        ResetProgress();
        Phase = ReleaseUpdatePhase.Failed;
    }

    /// <summary>Flatten the full exception chain, including SSL/network inner errors and aggregates, into one readable reason.</summary>
    private static string Describe(Exception error)
    {
        var messages = new List<string>();
        Collect(error, messages, 0);
        return string.Join("；", messages);
    }

    private static void Collect(Exception error, List<string> messages, int depth)
    {
        if (depth > 8)
            return;
        if (error is not AggregateException && !string.IsNullOrWhiteSpace(error.Message) &&
            !messages.Contains(error.Message))
            messages.Add(error.Message);
        if (error is AggregateException aggregate)
        {
            foreach (var inner in aggregate.InnerExceptions)
                Collect(inner, messages, depth + 1);
        }
        else if (error.InnerException is { } inner)
        {
            Collect(inner, messages, depth + 1);
        }
    }

    private void ApplyProgress(ReleaseUpdateProgress value)
    {
        if (Phase is not (ReleaseUpdatePhase.Downloading or ReleaseUpdatePhase.Verifying))
            return;
        long now = Environment.TickCount64;
        bool final = value.Total > 0 && value.Bytes >= value.Total;
        if (!final && now - lastProgressTick < ProgressIntervalMilliseconds)
            return;
        lastProgressTick = now;
        if (value.Stage == ReleaseUpdateStage.Verifying && Phase == ReleaseUpdatePhase.Downloading)
        {
            Phase = ReleaseUpdatePhase.Verifying;
            PhaseLabel = "正在校验安装包 SHA-256";
            transferRate = 0;
            lastSampleTick = 0;
            lastSampleBytes = 0;
        }
        double percent = value.Total <= 0 ? 0 : Math.Clamp(value.Bytes * 100d / value.Total, 0, 100);
        if (value.Stage == ReleaseUpdateStage.Downloading)
        {
            if (lastSampleTick == 0)
            {
                lastSampleTick = now;
                lastSampleBytes = value.Bytes;
            }
            else if (now - lastSampleTick >= 250)
            {
                double instant = (value.Bytes - lastSampleBytes) * 1000d / (now - lastSampleTick);
                transferRate = transferRate <= 0 ? instant : transferRate * 0.6 + instant * 0.4;
                lastSampleTick = now;
                lastSampleBytes = value.Bytes;
            }
            string rate = transferRate >= 1024 ? $" · {FormatBytes((long)transferRate)}/s" : "";
            ProgressDetail = $"{FormatBytes(value.Bytes)} / {FormatBytes(value.Total)}{rate}{RemainingText(value.Total - value.Bytes)}";
        }
        else
        {
            ProgressDetail = $"已校验 {FormatBytes(value.Bytes)} / {FormatBytes(value.Total)}";
        }
        ProgressPercent = percent;
        PercentText = $"{percent:0}%";
    }

    private string RemainingText(long remaining)
    {
        if (transferRate < 1024 || remaining <= 0)
            return "";
        long seconds = (long)Math.Ceiling(remaining / transferRate);
        return seconds >= 60 ? $" · 剩余约 {seconds / 60} 分 {seconds % 60} 秒" : $" · 剩余约 {seconds} 秒";
    }

    private static string FormatBytes(long bytes)
    {
        if (bytes >= 1024L * 1024 * 1024)
            return $"{bytes / 1073741824d:0.00} GB";
        if (bytes >= 1024L * 1024)
            return $"{bytes / 1048576d:0.0} MB";
        if (bytes >= 1024)
            return $"{bytes / 1024d:0} KB";
        return $"{Math.Max(0, bytes)} B";
    }

    private void ResetProgress()
    {
        lastProgressTick = 0;
        lastSampleTick = 0;
        lastSampleBytes = 0;
        transferRate = 0;
        ProgressPercent = 0;
        PercentText = "";
        ProgressDetail = "";
    }
}
