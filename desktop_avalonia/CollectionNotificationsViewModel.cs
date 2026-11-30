using System.Text.Json;
using CommunityToolkit.Mvvm.ComponentModel;
using CommunityToolkit.Mvvm.Input;

namespace Xuzuo.Desktop;

internal sealed record CollectionNotificationPage(int Offset, int Limit, int Total, CollectionNotification[] Events);

internal sealed record CollectionNotification(string Id, string WorkLabel, string AccountName, string StateLabel,
    int Attempts, string? UpdatedAt, string? Message, bool CanRetry, string? RetryBlockReason)
{
    public string Updated => QueueRow.TimeLabel(UpdatedAt);

    public string Detail => string.Join(" · ", new[] { RetryBlockReason, Message, $"已尝试 {Attempts} 次" }
        .Where(text => !string.IsNullOrWhiteSpace(text)));
}

internal sealed partial class CollectionNotificationsViewModel(WorkspaceClient client) : ObservableObject
{
    private const int PageSize = 30;
    private int offset;
    private int total;

    [ObservableProperty] private CollectionNotification[] rows = [];
    [ObservableProperty] private CollectionNotification? selected;
    [ObservableProperty] private string message = "";
    [ObservableProperty] private string range = "";
    [ObservableProperty] private bool busy;

    private bool CanPrevious() => !Busy && offset > 0;
    private bool CanNext() => !Busy && offset + PageSize < total;
    private bool CanRetry() => !Busy && Selected is { CanRetry: true };

    partial void OnSelectedChanged(CollectionNotification? value) => RetryCommand.NotifyCanExecuteChanged();
    partial void OnBusyChanged(bool value)
    {
        PreviousCommand.NotifyCanExecuteChanged();
        NextCommand.NotifyCanExecuteChanged();
        RetryCommand.NotifyCanExecuteChanged();
    }

    [RelayCommand]
    private Task RefreshAsync() => LoadAsync(offset);

    [RelayCommand(CanExecute = nameof(CanPrevious))]
    private Task PreviousAsync() => LoadAsync(Math.Max(0, offset - PageSize));

    [RelayCommand(CanExecute = nameof(CanNext))]
    private Task NextAsync() => LoadAsync(offset + PageSize);

    [RelayCommand(CanExecute = nameof(CanRetry))]
    private Task RetryAsync() => Selected is { CanRetry: true } item ? RunAsync(async () =>
    {
        await client.WriteAsync<ActionResult>(HttpMethod.Post, $"/api/v2/integration/events/{item.Id}/retry", new { });
        Message = "已安排重试";
        await ReadPageAsync(offset);
    }) : Task.CompletedTask;

    private Task LoadAsync(int start) => RunAsync(() => ReadPageAsync(start));

    private async Task ReadPageAsync(int start)
    {
        async Task<CollectionNotificationPage> ReadAsync(int first) =>
            await client.GetAsync<CollectionNotificationPage>($"/api/v4/collection?offset={first}&limit={PageSize}",
                workspaceAuth: true);

        var page = await ReadAsync(start);
        if (page.Offset > 0 && page.Events.Length == 0)
            page = await ReadAsync(page.Total == 0 ? 0 : (page.Total - 1) / PageSize * PageSize);
        string? selectedId = Selected?.Id;
        offset = page.Offset;
        total = page.Total;
        Rows = page.Events;
        Selected = Rows.FirstOrDefault(item => item.Id == selectedId);
        Range = total == 0 ? "暂无采集通知" : $"第 {offset + 1}–{offset + Rows.Length} 条 · 共 {total} 条";
    }

    private async Task RunAsync(Func<Task> action)
    {
        if (Busy)
            return;
        Busy = true;
        Message = "";
        try { await action(); }
        catch (InvalidOperationException error)
        {
            Message = Message.Length == 0 ? error.Message : Message + "，列表暂未刷新。";
        }
        catch (Exception error) when (error is HttpRequestException or JsonException or OperationCanceledException)
        {
            Message = Message.Length == 0 ? "操作结果暂未返回，请刷新核对。" : Message + "，列表暂未刷新。";
        }
        finally { Busy = false; }
    }
}
