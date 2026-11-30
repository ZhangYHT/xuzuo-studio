using System.Globalization;
using System.Text.Json;
using Avalonia.Media.Imaging;
using CommunityToolkit.Mvvm.ComponentModel;

namespace Xuzuo.Desktop;

internal sealed record ExecutionMonitorState(string Status, string? TaskId, string? AttemptId, int Progress,
    bool PreviewEnabled, bool PreviewAvailable, int PreviewRevision, string? PreviewError);

internal sealed partial class ExecutionPreviewViewModel(WorkspaceClient client) : ObservableObject, IDisposable
{
    private string? activeTask;
    private string? frameAttempt;
    private int frameRevision;
    private int scopeVersion;
    private bool refreshing;

    [ObservableProperty] private bool isOpen;
    [ObservableProperty] private Bitmap? frame;
    [ObservableProperty] private string currentWork = "";
    [ObservableProperty] private string progressLabel = "等待当前列表中的任务开始执行";
    [ObservableProperty] private int progress;

    public string ToggleLabel => IsOpen ? "收起执行画面" : "执行画面";
    public bool HasFrame => Frame is not null;

    partial void OnFrameChanged(Bitmap? oldValue, Bitmap? newValue)
    {
        oldValue?.Dispose();
        OnPropertyChanged(nameof(HasFrame));
    }

    partial void OnIsOpenChanged(bool value)
    {
        OnPropertyChanged(nameof(ToggleLabel));
        if (!value)
            ResetScope();
    }

    public void KeepScope(IEnumerable<QueueRow> rows)
    {
        if (activeTask is not null && !rows.Any(row => row.Item.Id == activeTask))
            ResetScope();
    }

    public void ResetScope()
    {
        scopeVersion++;
        activeTask = null;
        ClearFrame();
        CurrentWork = "";
        Progress = 0;
        ProgressLabel = "等待当前列表中的任务开始执行";
    }

    private void ClearFrame()
    {
        Frame = null;
        frameAttempt = null;
        frameRevision = 0;
    }

    public async Task RefreshAsync(Func<QueueRow[]> visibleRows, CancellationToken cancellation)
    {
        if (!IsOpen || refreshing)
            return;
        refreshing = true;
        int currentScope = scopeVersion;
        try
        {
            var state = await client.GetAsync<ExecutionMonitorState>("/api/v4/execution-monitor", cancellation, workspaceAuth: true);
            if (!IsOpen || currentScope != scopeVersion)
                return;
            var row = visibleRows().FirstOrDefault(item => item.Item.Id == state.TaskId);
            if (state.Status != "running" || row is null || !Guid.TryParseExact(state.AttemptId, "N", out var attempt))
            {
                ResetScope();
                return;
            }
            activeTask = row.Item.Id;
            CurrentWork = $"{row.Work} · {row.Account}";
            Progress = Math.Clamp(state.Progress, 0, 100);
            if (!state.PreviewEnabled || !state.PreviewAvailable || state.PreviewRevision <= 0)
            {
                ClearFrame();
                ProgressLabel = !state.PreviewEnabled ? "已在运行设置关闭画面采集"
                    : string.IsNullOrEmpty(state.PreviewError) ? "执行中，等待浏览器画面" : state.PreviewError;
                return;
            }
            if (frameAttempt != state.AttemptId)
                ClearFrame();
            ProgressLabel = row.Problem.Length > 0 ? row.Problem : "执行中";
            if (frameAttempt == state.AttemptId && frameRevision == state.PreviewRevision)
                return;

            string revision = state.PreviewRevision.ToString(CultureInfo.InvariantCulture);
            var bytes = await client.GetBytesAsync($"/api/v2/execution/preview?attempt_id={attempt:N}&revision={revision}",
                600_000, cancellation, workspaceAuth: true);
            cancellation.ThrowIfCancellationRequested();
            if (!IsOpen || currentScope != scopeVersion || !visibleRows().Any(item => item.Item.Id == state.TaskId))
                return;
            using var stream = new MemoryStream(bytes);
            Frame = new Bitmap(stream);
            frameAttempt = state.AttemptId;
            frameRevision = state.PreviewRevision;
        }
        catch (ServiceException error) when (error.Code is "preview_unavailable" or "preview_changed")
        {
            if (error.Code == "preview_unavailable" && currentScope == scopeVersion)
                ClearFrame();
        }
        catch (OperationCanceledException) when (cancellation.IsCancellationRequested) { }
        catch (Exception error) when (error is HttpRequestException or JsonException or IOException or InvalidOperationException or OperationCanceledException or ArgumentException)
        {
            if (IsOpen && currentScope == scopeVersion)
            {
                ClearFrame();
                ProgressLabel = "执行画面暂不可用，队列进度仍可查看";
            }
        }
        finally { refreshing = false; }
    }

    public void Dispose() => IsOpen = false;
}
