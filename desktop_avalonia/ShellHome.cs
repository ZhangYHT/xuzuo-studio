using System.Windows.Input;
using CommunityToolkit.Mvvm.ComponentModel;
using CommunityToolkit.Mvvm.Input;

namespace Xuzuo.Desktop;

/// <summary>A workbench metric tile: the number, its icon and the page it leads to.</summary>
internal sealed record Statistic(string Label, string Value, string IconKey = "Icon.clock", string Link = "",
    ICommand? Command = null, object? Parameter = null);

/// <summary>A one-click action in the workbench right rail.</summary>
internal sealed record HomeAction(string Label, string Detail, string IconKey, ICommand Command, object? Parameter = null);

/// <summary>One line of the workbench health card.</summary>
internal sealed record HomeStatus(string Label, string Value, string Tone = "")
{
    public bool Success => Tone == "success";
    public bool Warning => Tone == "warning";
    public bool Danger => Tone == "danger";
}

/// <summary>The workbench attention banner; its tone follows the most urgent real condition.</summary>
internal sealed record HomeBanner(string Title, string Body, string ActionLabel, ICommand Action, string Tone)
{
    public static HomeBanner Idle { get; } = new("", "", "", new RelayCommand(() => { }), "");
    public bool Success => Tone == "success";
    public bool Warning => Tone == "warning";
    public bool Danger => Tone == "danger";
    public bool Primary => Tone == "primary";
}

internal sealed partial class ShellViewModel
{
    private string serviceVersion = "";

    [ObservableProperty] private HomeBanner homeBanner = HomeBanner.Idle;
    [ObservableProperty] private HomeAction[] homeActions = [];
    [ObservableProperty] private HomeStatus[] homeStatuses = [];
    [ObservableProperty] private string homeRecentCaption = "最近接收";

    public bool HasHomeBanner => HomeBanner.Title.Length > 0;

    partial void OnHomeBannerChanged(HomeBanner value) => OnPropertyChanged(nameof(HasHomeBanner));

    /// <summary>Builds the cockpit from the same real responses the workbench page already loads.</summary>
    private void ApplyHomeCockpit(Overview overview, QueuePage recent, RuntimeSettings? runtime)
    {
        Statistics =
        [
            new("处理中", recent.Counts.Processing.ToString(Chinese), "Icon.clock", "队列空间", NavigateCommand, "queue"),
            new("今日已接收", overview.ReceivedToday.ToString(Chinese), "Icon.download", "查看记录", NavigateCommand, "receipts"),
            new("作品库", overview.Works.ToString(Chinese), "Icon.library", "管理作品", NavigateCommand, "works"),
            new("启用账号", overview.Accounts.ToString(Chinese), "Icon.account", "管理账号", NavigateCommand, "accounts"),
        ];
        HomeActions =
        [
            new("导入素材", "导入图文、视频或 ZIP 到作品库", "Icon.upload", ImportCommand, "files"),
            new("发布队列", $"{recent.Counts.Processing} 条处理中", "Icon.queue", new RelayCommand(() => Navigate("queue"))),
            new("账号管理", $"{overview.Accounts} 个启用账号", "Icon.account", new RelayCommand(() => Navigate("accounts"))),
            new("发布记录", $"{overview.ReceivedToday} 条今日接收", "Icon.receipt", new RelayCommand(() => Navigate("receipts"))),
        ];
        HomeStatuses =
        [
            new("本机工作区", Connection == "本机已连接" ? "已连接" : Connection, Connection == "本机已连接" ? "success" : "warning"),
            new("投稿执行器", RuntimePage?.ExecutorSummary ?? "未读取",
                runtime is { DispatchMode: "ready", DispatchEnabled: true } ? "success" : "warning"),
            CollectionStatus(runtime),
            new("客户端", serviceVersion.Length > 0 ? "v" + serviceVersion : "版本未知"),
        ];
        HomeBanner = DeriveHomeBanner(recent, runtime);
        HomeRecentCaption = $"最近接收 · 最近 {RecentPublications.Length} 条投稿结果";
    }

    private static HomeStatus CollectionStatus(RuntimeSettings? runtime)
    {
        if (runtime is null)
            return new("采集联动", "未读取", "warning");
        if (runtime.CollectionError is { Length: > 0 })
            return new("采集联动", "连接异常", "danger");
        if (runtime.Collection.Endpoint.Length == 0)
            return new("采集联动", "未配置", "warning");
        if (!runtime.Collection.Enabled)
            return new("采集联动", "已暂停");
        int pending = runtime.Collection.Counts.GetValueOrDefault("pending");
        int synced = runtime.Collection.Counts.GetValueOrDefault("synced");
        return new("采集联动", $"待发送 {pending} · 已同步 {synced}", "success");
    }

    private HomeBanner DeriveHomeBanner(QueuePage recent, RuntimeSettings? runtime)
    {
        string[] problems = [runtime?.ExecutionError ?? "", runtime?.CaptureError ?? "", runtime?.CollectionError ?? ""];
        if (problems.FirstOrDefault(text => text.Length > 0) is { Length: > 0 } problem)
            return new("运行需要处理", problem, "打开运行设置", new RelayCommand(() => Navigate("settings")), "danger");
        int failed = recent.Items.Count(item => !string.IsNullOrEmpty(item.Error));
        if (failed > 0)
            return new($"{failed} 条投稿需要核对", "打开发布队列查看失败原因并重试。", "打开队列",
                new RelayCommand(() => Navigate("queue")), "warning");
        if (recent.Counts.Processing > 0)
            return new($"队列正在处理 {recent.Counts.Processing} 条", "执行器按顺序接领任务，完成后会自动接收。",
                "打开队列", new RelayCommand(() => Navigate("queue")), "primary");
        return new("队列空闲，没有需要处理的任务", "新的投稿任务开始后会出现在这里。",
            "打开队列", new RelayCommand(() => Navigate("queue")), "success");
    }
}
