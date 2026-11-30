using System.Text.Json;
using CommunityToolkit.Mvvm.ComponentModel;
using CommunityToolkit.Mvvm.Input;

namespace Xuzuo.Desktop;

internal sealed partial class ReleaseUpdatesViewModel(ReleaseUpdateClient client) : ObservableObject
{
    private CancellationTokenSource? operation;

    [ObservableProperty]
    [NotifyPropertyChangedFor(nameof(CurrentVersion))]
    [NotifyCanExecuteChangedFor(nameof(CheckCommand))]
    private Version? installed;

    [ObservableProperty]
    [NotifyPropertyChangedFor(nameof(HasUpdate), nameof(UpdateVersion), nameof(CanDownload), nameof(ReleaseNotes))]
    private ReleaseUpdate? update;

    [ObservableProperty]
    [NotifyPropertyChangedFor(nameof(CanDownload))]
    [NotifyCanExecuteChangedFor(nameof(CheckCommand))]
    private bool busy;

    [ObservableProperty] private string message = "";

    public string CurrentVersion => Installed?.ToString() ?? "读取中";
    public string UpdateVersion => Update is { } release ? $"可更新至 {release.Version} · Windows x64" : "";
    public string ReleaseNotes => Update?.NotesText is { Length: > 0 } notes ? notes : "更新日志暂缺。";
    public bool HasUpdate => Update is not null;
    public bool CanDownload => HasUpdate && !Busy;
    private bool CanCheck => Installed is not null && !Busy;

    [RelayCommand(CanExecute = nameof(CanCheck))]
    private Task CheckAsync() => Installed is { } current && !Busy ? RunAsync(async token =>
    {
        Update = null;
        Message = "正在检查更新…";
        Update = await client.CheckAsync(current, token);
        Message = Update is null ? "当前已是最新正式版。" : "";
    }) : Task.CompletedTask;

    internal Task DownloadAsync(Func<Task<string?>> pickFolder) => Update is { } release && !Busy ? RunAsync(async token =>
    {
        var folder = await pickFolder();
        if (folder is null)
            return;
        token.ThrowIfCancellationRequested();
        Message = "正在下载安装包并核对 SHA-256…";
        var path = await client.DownloadAsync(release, folder, token);
        Message = $"安装包已保存并通过 SHA-256 校验。请在发布队列空闲时退出序作，再运行安装包。\n{path}";
    }) : Task.CompletedTask;

    [RelayCommand]
    internal void Cancel() => operation?.Cancel();

    private async Task RunAsync(Func<CancellationToken, Task> action)
    {
        using var cancellation = new CancellationTokenSource();
        operation = cancellation;
        Busy = true;
        Message = "";
        try { await action(cancellation.Token); }
        catch (OperationCanceledException)
        {
            Message = cancellation.IsCancellationRequested ? "操作已取消。" : "连接 GitHub 超时，请稍后再试。";
        }
        catch (Exception error) when (error is InvalidDataException or InvalidOperationException)
        {
            Message = error.Message;
        }
        catch (JsonException) { Message = "GitHub 返回的发行信息无法读取。"; }
        catch (HttpRequestException) { Message = "暂时无法连接 GitHub 或读取更新，请稍后再试。"; }
        catch (Exception error) when (error is IOException or UnauthorizedAccessException)
        {
            Message = "无法保存安装包。请检查网络、剩余空间，并选择可写入的本机 NTFS 文件夹。";
        }
        finally
        {
            operation = null;
            Busy = false;
        }
    }
}
