using Avalonia.Automation;
using Avalonia.Controls;
using Avalonia.Threading;
using Avalonia.VisualTree;
using CommunityToolkit.Mvvm.Input;
using Xuzuo.Desktop;

internal static class QueueBulkControlChecks
{
    internal static async Task VerifyAsync(Window window, ShellViewModel model, Uri endpoint)
    {
        using var client = new WorkspaceClient(endpoint);
        var paused = model.QueueRows.Single(row => row.Item.State == "paused");
        var cancelled = model.QueueRows.Single(row => row.Item.State == "cancelled");
        var remove = window.GetVisualDescendants().OfType<Button>()
            .Single(button => ReferenceEquals(button.Command, model.RemoveQueueCommand));
        model.CurrentQueueRow = null;
        Dispatcher.UIThread.RunJobs();
        Require(!remove.IsEnabled, "An empty remove scope must disable the button.");
        model.CurrentQueueRow = paused;
        Dispatcher.UIThread.RunJobs();
        Require(remove.IsEnabled && Equals(remove.Content, "移出本条"), "The current-row action must state its scope before clicking.");

        cancelled.IsChecked = true;
        model.SelectedQueueState = model.QueueStateOptions.Single(item => item.Id == "paused");
        await model.QueueFilterLoad;
        model.CurrentQueueRow = model.QueueRows.Single();
        Dispatcher.UIThread.RunJobs();
        Require(remove.IsEnabled && Equals(remove.Content, "移出所选 1 条（含未显示 1 条）"),
            "A hidden check must be counted explicitly; the highlighted item must not replace the checked scope.");
        model.SelectedQueueState = model.QueueStateOptions[0];
        await model.QueueFilterLoad;
        model.ClearQueueChecksCommand.Execute(null);

        var work = await client.GetAsync<WorkItem>($"/api/v2/works/{cancelled.Item.WorkId}");
        var temporary = await client.WriteAsync<TemporaryTask>(HttpMethod.Post, "/api/v2/publication-plans", new
        {
            WorkId = work.Id,
            ExpectedRevision = work.Revision,
            AccountId = cancelled.Item.AccountId,
            IdempotencyKey = Guid.NewGuid().ToString("N")
        });
        var current = await client.GetAsync<QueuePage>("/api/v4/publication-queue?section=processing");
        model.DisplayQueue(current with
        {
            Items = current.Items.Select(item => item.Id == paused.Item.Id
                ? item with { ControlRevision = item.ControlRevision - 1, AllowedActions = ["view"] } : item).ToArray()
        });
        model.QueueRows.Single(row => row.Item.Id == paused.Item.Id).IsChecked = true;
        model.CurrentQueueRow = model.QueueRows.Single(row => row.Item.Id == cancelled.Item.Id);
        Dispatcher.UIThread.RunJobs();
        Require(!remove.IsEnabled && Equals(remove.Content, "移出所选"),
            "An unavailable checked scope must not fall back to a different eligible highlighted row.");
        model.QueueRows.Single(row => row.Item.Id == cancelled.Item.Id).IsChecked = true;
        model.QueueRows.Single(row => row.Item.Id == temporary.Id).IsChecked = true;

        var previous = model.ShowBatchActionReport;
        bool shown = false;
        model.ShowBatchActionReport = async report =>
        {
            var dialog = new BatchActionReportWindow(report);
            var closed = dialog.ShowDialog(window);
            try
            {
                Dispatcher.UIThread.RunJobs();
                var list = dialog.GetVisualDescendants().OfType<ListBox>()
                    .Single(control => AutomationProperties.GetName(control) == "批量处理结果");
                Require(dialog.Title == "取消结果" && list.IsVisible && list.ItemCount == 3 && report.Rows.All(row => row.Item.Length > 0 &&
                        row.Account == paused.Account && row.Reason.Length > 0),
                    "Every requested row must be listed with its work, account and explanation.");
                Require(report.Rows.Select(row => row.Outcome).SequenceEqual(new[] { "失败", "已跳过", "已取消" }),
                    "A stale row must remain distinguishable from a skipped historical item and a successfully cancelled item.");
                shown = true;
            }
            finally { dialog.Close(); }
            await closed;
        };
        try { await model.CancelCheckedQueueCommand.ExecuteAsync(null); }
        finally { model.ShowBatchActionReport = previous; }

        Require(shown && model.QueueRows.Count(row => row.Item.State == "cancelled") == 2 &&
                model.QueueRows.Single(row => row.IsChecked).Item.Id == paused.Item.Id,
            "Cancellation must retain historical rows, clear successful/skipped checks, and keep the failed row checked.");
        model.ClearQueueChecksCommand.Execute(null);
        model.CurrentQueueRow = model.QueueRows.Single(row => row.Item.Id == temporary.Id);
        await ((IAsyncRelayCommand)remove.Command!).ExecuteAsync(null);
        Require(model.QueueRows.Length == 2 && model.QueueRows.All(row => row.Item.Id != temporary.Id),
            "The explicit current-row removal must affect only its labeled row.");
    }

    private static void Require(bool condition, string message)
    {
        if (!condition)
            throw new InvalidOperationException(message);
    }

    private sealed record TemporaryTask(string Id);
}
