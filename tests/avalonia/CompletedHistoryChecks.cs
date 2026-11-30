using Avalonia;
using Avalonia.Automation;
using Avalonia.Controls;
using Avalonia.Headless;
using Avalonia.Threading;
using Avalonia.VisualTree;
using CommunityToolkit.Mvvm.Input;
using Xuzuo.Desktop;

internal static class CompletedHistoryChecks
{
    internal static async Task VerifyAsync(Window window, ShellViewModel model, WorkspaceClient client)
    {
        double width = window.Width, height = window.Height, scale = window.RenderScaling;
        try
        {
            window.Width = 1076;
            window.Height = 536;
            window.SetRenderScaling(1.25);
            await VerifyHistoryAsync(window, model, client);
        }
        finally
        {
            window.SetRenderScaling(scale);
            window.Width = width;
            window.Height = height;
        }
    }

    private static async Task VerifyHistoryAsync(Window window, ShellViewModel model, WorkspaceClient client)
    {
        const string folder = "批次历史验收";
        var catalog = await client.GetAsync<ItemsResponse<WorkItem>>("/api/v2/works");
        string asset = catalog.Items.Where(work => work.Kind == "image").SelectMany(work => work.Assets ?? [])
            .First(item => item.Mime?.StartsWith("image/", StringComparison.Ordinal) == true).Id;
        var accounts = (await client.GetAsync<ItemsResponse<AccountItem>>("/api/v2/accounts")).Items;
        var older = await CreateBatchAsync("旧一批", accounts[0], "2024-01-15T12:00:00+08:00");
        var newer = await CreateBatchAsync("新一批", accounts[1], "2024-01-02T12:00:00+08:00");

        var legacyWork = await CreateWorkAsync("原未分批");
        var legacy = await client.WriteAsync<LibraryFolderChangeResult>(HttpMethod.Post, "/api/v2/publication-plans", new
        {
            WorkId = legacyWork.Id, AccountId = accounts[0].Id, ExpectedRevision = legacyWork.Revision, IdempotencyKey = Key()
        });
        await RecordAsync(legacy.Id!, "2024-01-05T12:00:00+08:00");

        await model.SeeRecentPublicationsCommand.ExecuteAsync(null);
        model.QueueFolderTree.Selected = model.QueueFolderTree.Roots.Single().Children.Single(node => node.Name == folder);
        await model.QueueFilterLoad;
        Require(Headings().Select(header => header.Group.Id).SequenceEqual([newer.BatchId, older.BatchId, "legacy"]) &&
                Headings().Select(header => header.Expanded).SequenceEqual([true, false, false]) &&
                model.QueueRows.Single().Item.Id == newer.TaskId && model.QueueRange == "批次 1–3 / 3",
            "The newest actual batch must open by batch creation, with older and unbatched history folded regardless of acceptance order.");
        model.ClearQueueChecksCommand.Execute(null);
        model.CheckQueuePageCommand.Execute(null);
        Require(model.QueueRows.Single().IsChecked && model.QueueSelectionLabel == "已勾选 1 条",
            "Select-all on the displayed member page must never check folded work.");

        await ClickHeadingAsync(older.BatchId);
        Require(Headings().Select(header => header.Expanded).SequenceEqual([false, true, false]) &&
                model.QueueRows.Single().Item.Id == older.TaskId && !model.QueueRows[0].IsChecked &&
                model.QueueSelectionLabel.Contains("1 条在其他页或筛选外"),
            "Expanding a historical heading must fetch its exact task and preserve explicit prior checks.");
        var queueList = window.GetVisualDescendants().OfType<ListBox>().Single(control => control.IsEffectivelyVisible &&
            AutomationProperties.GetName(control) == "发布队列任务");
        queueList.SelectedItem = model.QueueRows.Single();
        Dispatcher.UIThread.RunJobs();
        Require(model.CurrentQueueRow?.Item.Id == older.TaskId && model.CanViewQueueSnapshot,
            "A grouped child must remain selectable and retain its normal row actions.");
        await ClickHeadingAsync(older.BatchId);
        await model.ReloadCommand.ExecuteAsync(null);
        Require(Headings().All(header => !header.Expanded) && model.QueueRows.Length == 0 && model.CurrentQueueRow is null &&
                model.HasQueueChecks, "Explicitly closing a batch must survive refresh without discarding remembered checks.");

        await ClickHeadingAsync("legacy");
        Require(model.QueueRows.Single().Item.Id == legacy.Id, "The unbatched heading must show only historical unbatched tasks.");
        model.SelectedQueueAccount = model.QueueAccountOptions.Single(option => option.Id == accounts[1].Id);
        await model.QueueFilterLoad;
        Require(Headings() is [{ Expanded: true } single] && single.Group.Id == newer.BatchId && single.Group.Total == 1 &&
                model.QueueRows.Single().IsChecked, "Account plus folder filtering must scope headings and restore previously checked members by ID.");
        model.ClearQueueChecksCommand.Execute(null);
        await model.ShowQueueSectionCommand.ExecuteAsync("processing");
        Require(Headings().Length == 0 && model.QueueEntries.All(entry => entry is QueueRow),
            "The processing list must remain flat.");

        async Task<FixtureBatch> CreateBatchAsync(string title, AccountItem account, string receivedAt)
        {
            var work = await CreateWorkAsync(title);
            var batch = await client.WriteAsync<FixtureBatchResponse>(HttpMethod.Post, "/api/v3/publication-batches", new
            {
                OperationId = Key(), ExpectedTargets = 1, ChunkOffset = 0, IdempotencyKey = Key(), Start = false,
                Targets = new[] { new PublicationTarget(work.Id!, account.Id, work.Revision) }
            });
            string task = batch.Items.Single().TaskId;
            await RecordAsync(task, receivedAt);
            return new(batch.BatchId, task);
        }

        Task<LibraryFolderChangeResult> CreateWorkAsync(string title) => client.WriteAsync<LibraryFolderChangeResult>(
            HttpMethod.Post, "/api/v2/works", new { Body = title, Kind = "image", AssetIds = new[] { asset },
                CategoryPath = new[] { folder }, IdempotencyKey = Key() });

        Task<LibraryFolderChangeResult> RecordAsync(string taskId, string time) => client.WriteAsync<LibraryFolderChangeResult>(
            HttpMethod.Post, "/api/v2/receipts", new { TaskId = taskId, SubmittedAt = time, IdempotencyKey = Key() });

        CompletedQueueHeading[] Headings() => model.QueueEntries.OfType<CompletedQueueHeading>().ToArray();

        async Task ClickHeadingAsync(string batchId)
        {
            Dispatcher.UIThread.RunJobs();
            var control = window.GetVisualDescendants().OfType<Button>().Single(item => item.IsEffectivelyVisible &&
                Equals(item.CommandParameter, batchId));
            Point? edge = control.TranslatePoint(new Point(control.Bounds.Width, control.Bounds.Height), window);
            Require(control.IsEnabled && edge is { } bottom && bottom.X <= window.ClientSize.Width + 1 &&
                    bottom.Y <= window.ClientSize.Height + 1,
                "Older group headings must be directly operable at the compact 125% client size.");
            await ((IAsyncRelayCommand)control.Command!).ExecuteAsync(batchId);
            Dispatcher.UIThread.RunJobs();
        }
    }

    private sealed record FixtureBatch(string BatchId, string TaskId);
    private sealed record FixtureBatchResponse(string BatchId, FixtureTask[] Items);
    private sealed record FixtureTask(string TaskId);
    private static string Key() => Guid.NewGuid().ToString("N");
    private static void Require(bool condition, string message)
    {
        if (!condition)
            throw new InvalidOperationException(message);
    }
}
