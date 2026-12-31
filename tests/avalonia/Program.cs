using Avalonia;
using Avalonia.Controls;
using Avalonia.Headless;
using Avalonia.Media.Imaging;
using Avalonia.Threading;
using Avalonia.VisualTree;
using Xuzuo.Desktop;

if (args is ["--design-preview", var designEndpoint, var designOutput])
    return DesignPreview.Run(designEndpoint, designOutput);

if (args is ["--windows-layout", var layoutEndpoint])
    return WindowsLayoutChecks.Run(layoutEndpoint);

if (args is ["--account-smoke", var accountEndpoint])
    return AccountManagementSmoke.Run(accountEndpoint);

if (args is ["--queue-catch-up-smoke", var catchUpEndpoint])
    return QueueCatchUpChecks.Run(catchUpEndpoint);

if (args is ["--fresh-workspace-smoke", var freshEndpoint, var installMarker])
    return FreshWorkspaceSmoke.Run(freshEndpoint, installMarker);

if (args is ["--folder-import-smoke"])
{
    FolderImportChecks.Verify();
    Console.WriteLine("folder import intake passed");
    return 0;
}

if (args is ["--import-review-checks"])
    return ImportGroupingChecks.RunReviewChecks();

if (args is ["--release-update-smoke"])
{
    await ReleaseUpdateChecks.VerifyAsync();
    Console.WriteLine("release update checks passed");
    return 0;
}

if (args is ["--tooltip-check"])
    return TooltipChecks.Run();

if (args is ["--connect", _, NativeDesktopSession.Flag])
{
    return AppBuilder.Configure<App>()
        .UseSkia()
        .UseHeadless(new AvaloniaHeadlessPlatformOptions { UseHeadlessDrawing = false })
        .StartWithClassicDesktopLifetime(args);
}

if (args.Length is < 1 or > 3 || WorkspaceClient.ParseEndpoint(["--connect", args[0]]) is not { } endpoint)
{
    Console.Error.WriteLine("Provide the loopback address of the isolated Python fixture service and an optional screenshot path.");
    return 2;
}

AppBuilder.Configure<App>()
    .UseSkia()
    .UseHeadless(new AvaloniaHeadlessPlatformOptions { UseHeadlessDrawing = false })
    .SetupWithoutStarting();
using var deadline = new CancellationTokenSource(TimeSpan.FromSeconds(100));
int exitCode = 1;
Dispatcher.UIThread.Post(async () =>
{
    using var viewModel = new ShellViewModel(endpoint);
    var window = new MainWindow { DataContext = viewModel, Width = 1140, Height = 690 };
    try
    {
        window.Show();
        LibraryFoldersChecks.Verify();
        FolderImportChecks.Verify();
        await ArrangementChecks.VerifyAsync(window);
        await ReceiptExportChecks.VerifyAsync(endpoint);
        if (args.Length == 3)
        {
            using var previewClient = new WorkspaceClient(endpoint);
            string videoId = new('f', 32);
            using var video = new WorkAssetsViewModel(previewClient,
                [new(videoId, "隔离视频.mp4", videoId + ".mp4", "video/mp4")], canReorder: false);
            for (int retry = 0; retry < 80 && !video.HasImage; retry++)
                await Task.Delay(20, deadline.Token);
            Require(video.IsVideo && video.Preview?.PixelSize == new PixelSize(320, 180),
                "The native media control must preview the saved video's first frame via the normal endpoint.");
        }
        await viewModel.LoadAsync();
        Dispatcher.UIThread.RunJobs();
        Require(viewModel.Connection == "本机已连接" && viewModel.Message.Length == 0, viewModel.Message);
        Require(viewModel.Statistics.Length == 4 && viewModel.Statistics.Any(s => s.Label == "处理中" && s.Value == "2"),
                "Overview must show counts from the fixture backend.");
        Require(viewModel.HomeActions.Length == 4 && viewModel.HomeStatuses.Length == 4 && viewModel.HomeBanner.Title.Length > 0 &&
                viewModel.HomeStatuses.Any(status => status.Label == "客户端" && status.Value.StartsWith("v")),
                "The workbench cockpit must fill its actions, health rows and attention banner from real responses.");
        Require(VisibleText(window).Contains("今日已接收"), "Overview summary must appear in the visible control tree.");
        if (args.Length >= 2)
        {
            using var frame = window.CaptureRenderedFrame() ?? throw new InvalidOperationException("No rendered window frame");
            frame.Save(args[1], PngBitmapEncoderOptions.Default);
        }
        await HomeGuideChecks.VerifyAsync(window, viewModel);
        await OpenPageAsync("queue");
        Require(VisibleText(window).Contains("发布队列"), "Queue heading must be visible.");
        Require(viewModel.QueueRows.Any(r => r.Status == "已取消") &&
                viewModel.QueueRows.Any(r => r.Status == "需处理"), "Cancelled and failed fixture plans must both stay in processing.");
        await QueueFilterChecks.VerifyControlsAsync(window, viewModel);
        await QueueBulkControlChecks.VerifyAsync(window, viewModel, endpoint);
        if (args.Length == 3)
        {
            viewModel.ToggleExecutionPreviewCommand.Execute(null);
            await viewModel.PreviewPage!.RefreshAsync(() => viewModel.QueueRows, deadline.Token);
            Require(viewModel.PreviewPage.HasFrame && viewModel.PreviewPage.Progress == 20,
                "Execution preview must display the bounded frame from a task in the current list.");
            await viewModel.PreviewPage.RefreshAsync(() => [], deadline.Token);
            Require(!viewModel.PreviewPage.HasFrame, "Frames must be cleared when the running task is outside the queue scope.");
            viewModel.ToggleExecutionPreviewCommand.Execute(null);
        }
        viewModel.CurrentQueueRow = viewModel.QueueRows.Single(row => row.Status == "需处理");
        Dispatcher.UIThread.RunJobs();
        Require(VisibleText(window).Contains("选择音乐 · 测试选曲失败"),
            "The selected failure must show its complete persisted reason and stage below the queue.");
        Require(viewModel.ContinueCaption == "重试本条" && viewModel.CanContinueQueue,
            "A selected pre-submit failure with an enabled serial executor must have a direct single-item retry.");
        await QueueSnapshotChecks.VerifyAsync(window, viewModel, endpoint);
        viewModel.ShowEditor = async editor =>
        {
            var dialog = new WorkEditorWindow(editor);
            var closed = dialog.ShowDialog<bool>(window);
            Dispatcher.UIThread.RunJobs();
            Require(VisibleText(dialog).Contains("作品描述"), "The shared native work editor must be visible.");
            editor.Title = "隔离测试：投稿暂停后已编辑";
            editor.Body = "编辑后的正文";
            await editor.SaveCommand.ExecuteAsync(null);
            Require(editor.Error.Length == 0, editor.Error);
            return await closed;
        };
        await viewModel.EditQueueCommand.ExecuteAsync(null);
        Require(viewModel.QueueRows.Any(row => row.Work.EndsWith("已编辑") && row.Item.State == "paused"),
            "Saving the queue editor must update the selected work while leaving it paused.");
        viewModel.CheckQueuePageCommand.Execute(null);
        await viewModel.RemoveQueueCommand.ExecuteAsync(null);
        Require(viewModel.QueueRows.Length == 0 && viewModel.ActionMessage == "已移出 2 项", "Checked rows should be removed from the queue in one action.");
        await viewModel.ShowQueueSectionCommand.ExecuteAsync("completed");
        Require(viewModel.QueueRows.Length == 1 && viewModel.QueueRows[0].Status.StartsWith("已完成") &&
                viewModel.QueueRows[0].Received.Length > 0 && viewModel.QueueRows[0].PublicAt.Length == 0,
                "Only the accepted fixture should be completed.");
        if (args.Length == 3)
        {
            viewModel.CurrentQueueRow = viewModel.QueueRows[0];
            Dispatcher.UIThread.RunJobs();
            Require(viewModel.CanOpenRejected, "The associated account's review link must be available from the queue actions.");
            await viewModel.OpenRejectedCommand.ExecuteAsync(null);
            Require(viewModel.ActionMessage == "隔离测试：已筛选未通过", "The link must call the selected account backend endpoint.");
        }
        await OpenPageAsync("works");
        Require(viewModel.Rows.Length == 3 && VisibleText(window).Contains("作品库"), "Works must be read through the API.");
        var accepted = viewModel.Rows.Single(row => row.Name.EndsWith("已接收"));
        Require(accepted.PublicationCount == "1 个账号 · 1 次" && accepted.LatestPublication.Length > 0,
            "An accepted work must show the platform acceptance count and latest time.");
        viewModel.Search = "暂停";
        Require(viewModel.Rows.Length == 1, "Library filter must scope the visible list.");
        viewModel.Search = "";
        if (args.Length == 3)
        {
            viewModel.PickImportFiles = _ => Task.FromResult<UploadFile[]>([new(args[2], "隔离素材/图文/封面#隔离验收.png")]);
            viewModel.ShowImportReview = async review =>
            {
                var dialog = new ImportReviewWindow(review);
                var closed = dialog.ShowDialog<ImportResult?>(window);
                Dispatcher.UIThread.RunJobs();
                Require(review.Rows.Single().Folder == "隔离素材 / 图文", "The preview must keep the selected relative folder hierarchy.");
                await review.ConfirmCommand.ExecuteAsync(null);
                Require(closed.IsCompleted, review.Message);
                return await closed;
            };
            await viewModel.ImportCommand.ExecuteAsync("folder");
            Require(viewModel.Rows.Any(row => row.Category == "隔离素材 / 图文") && viewModel.ActionMessage.Contains("新增 1 条"),
                $"The reviewed native import must save a Chinese relative path in the work library. {viewModel.ActionMessage} " +
                string.Join(", ", viewModel.Rows.Select(row => row.Category)));
            viewModel.ShowImportReview = async review =>
            {
                var dialog = new ImportReviewWindow(review);
                var closed = dialog.ShowDialog<ImportResult?>(window);
                await review.ConfirmCommand.ExecuteAsync(null);
                Require(review.Replacements.Length == 1 && review.Replacements[0].Options.Length == 3,
                    "A same-path reimport must ask whether to replace content.");
                await review.ConfirmCommand.ExecuteAsync(null);
                Require(closed.IsCompleted, review.Message);
                return await closed;
            };
            await viewModel.ImportCommand.ExecuteAsync("folder");
            Require(viewModel.Rows.Count(row => row.Category == "隔离素材 / 图文") == 1 && viewModel.ActionMessage.Contains("跳过 1 条"),
                "The default reimport decision must preserve the existing work.");
            viewModel.CurrentCatalogRow = viewModel.Rows.Single(row => row.Category == "隔离素材 / 图文");
            viewModel.ConfirmAction = (_, _, _) => Task.FromResult(true);
            await viewModel.RecycleWorksCommand.ExecuteAsync(null);
            Require(viewModel.Rows.All(row => row.Category != "隔离素材 / 图文"), "Work recycling must remove the last work from the library.");
            await OpenPageAsync("trash");
            Require(viewModel.TrashRows.Any(row => row.Type == "文件夹") && viewModel.TrashRows.Any(row => row.Type == "作品"),
                "The emptied import folder and its work must be recoverable in trash.");
            var recycled = viewModel.TrashRows.Single(row => row.Type == "作品");
            viewModel.CurrentTrashRow = recycled;
            await viewModel.RestoreTrashCommand.ExecuteAsync(null);
            await OpenPageAsync("works");
            Require(viewModel.Rows.Any(row => row.Category == "隔离素材 / 图文"), "Restoring the work must restore its original folder.");
        }
        viewModel.CurrentCatalogRow = viewModel.Rows.Single(row => row.Name.EndsWith("已接收"));
        viewModel.ShowArrangement = choice =>
        {
            choice.Rows.Single().Choices.Single().IsChecked = true;
            PublicationArrangement? selected = null;
            choice.Close += result => selected = result;
            choice.ConfirmCommand.Execute(null);
            return Task.FromResult(selected);
        };
        await viewModel.ArrangeCommand.ExecuteAsync(null);
        Require(viewModel.IsQueue && viewModel.IsBatchView && viewModel.QueueRows.Length == 1 &&
                viewModel.QueueRows.Single().Status == "等待执行" && viewModel.ActionMessage.Contains("已入队 1 条"),
            "An explicit repeat of a previously accepted work must go to the new batch only. " + viewModel.ActionMessage);
        await viewModel.ShowQueueSectionCommand.ExecuteAsync("completed");
        Require(viewModel.IsBatchView && viewModel.QueueEntries.All(entry => entry is QueueRow),
            "Completed within the active batch scope must remain flat.");
        await viewModel.ShowQueueSectionCommand.ExecuteAsync("processing");
        using (var http = new WorkspaceClient(endpoint))
        {
            var works = await http.GetAsync<ItemsResponse<WorkItem>>("/api/v2/works");
            var edited = works.Items.Single(work => work.Body == "编辑后的正文");
            var account = (await http.GetAsync<ItemsResponse<AccountItem>>("/api/v2/accounts")).Items.Single();
            var confirmation = new PublicationArrangement(Guid.NewGuid().ToString("N"), [new(edited.Id, account.Id, edited.Revision)]);
            await http.WriteAsync<ActionResult>(HttpMethod.Post, "/api/v4/native-arrangements", confirmation);
            await http.WriteAsync<ArrangementResult>(HttpMethod.Post, "/api/v3/publication-batches", confirmation.Requests().Single());
            using var restarted = new ShellViewModel(endpoint);
            await restarted.LoadAsync();
            Require(restarted.HasPendingArrangement, "Restart must recover the confirmation that did not return to the desktop.");
            await restarted.ArrangeCommand.ExecuteAsync(null);
            var received = await http.GetAsync<QueuePage>($"/api/v4/publication-queue?batch_id={confirmation.OperationId}");
            Require(!restarted.HasPendingArrangement && received.Items.Length == 1 && received.Items[0].WorkId == edited.Id,
                "Recover by replaying the original operation without scheduling the work again.");
        }
        await viewModel.ClearBatchViewCommand.ExecuteAsync(null);
        viewModel.CheckQueuePageCommand.Execute(null);
        await viewModel.CancelCheckedQueueCommand.ExecuteAsync(null);
        Require(viewModel.QueueRows.Length == 2 && viewModel.QueueRows.All(row => row.Status == "已取消" && !row.IsChecked),
            "Batch cancellation must leave both tasks in place and clear their checkboxes.");
        await OpenPageAsync("accounts");
        Require(viewModel.AccountsPage?.Rows.Single().Login == "登录状态未核实", "Fixture browser login is unknown.");
        await OpenPageAsync("receipts");
        Require(viewModel.Rows.Length == 1, "The receipt list must contain the accepted fixture.");
        viewModel.CurrentCatalogRow = viewModel.Rows.Single();
        await viewModel.CaptureReceiptCommand.ExecuteAsync(null);
        Require(viewModel.ActionMessage.Contains("等待补充作品链接"), "A capture waiting for a link must report that exact state.");
        var receiptRow = viewModel.Rows.Single();
        viewModel.CurrentCatalogRow = receiptRow;
        viewModel.ShowReceiptDetails = async details =>
        {
            var dialog = new ReceiptDetailsWindow(details);
            var closed = dialog.ShowDialog(window);
            try
            {
                Dispatcher.UIThread.RunJobs();
                Require(VisibleText(dialog).Contains("平台已接收") && VisibleText(dialog).Contains("隔离测试：投稿已接收") &&
                    details.Kind == "图文" && details.SubmissionTime.Length > 0 && !details.HasExpectedPublicAt,
                    "Receipt detail must display the original work, accepted time, and media type.");
                Require(details.CaptureStatus.Contains("等待补充作品链接") && details.EvidenceIndex == 1 &&
                    details.Originals.Items.Single().Name == "测试图.png",
                    "Receipt detail must show the actual screenshot status and default to the original image.");
                var collection = dialog.GetVisualDescendants().OfType<TextBlock>().Single(item => item.IsEffectivelyVisible &&
                    item.Text == "需要处理");
                Require(VisibleText(dialog).Contains("采集联动") &&
                    Equals(ToolTip.GetTip(collection), "隔离测试：采集服务暂不可用") &&
                    Avalonia.Automation.AutomationProperties.GetName(collection)!.Contains("隔离测试：采集服务暂不可用"),
                    "The exact persisted collection state and detail must be shown separately from platform reception.");
                for (int retry = 0; retry < 40 && !details.Originals.HasImage; retry++)
                    await Task.Delay(20, deadline.Token);
                Require(details.Originals.HasImage, "The saved image must be previewable through the local service.");
            }
            finally
            {
                dialog.Close();
                await closed;
            }
        };
        await viewModel.OpenReceiptCommand.ExecuteAsync(null);
        Require(ReferenceEquals(receiptRow, viewModel.CurrentCatalogRow), "Viewing a receipt must preserve the selected row.");
        await OpenPageAsync("settings");
        Require(VisibleText(window).Contains("采集联动") && viewModel.RuntimePage?.Settings?.DispatchMode == "ready",
            "Runtime settings must show the connection and dispatch policy.");
        if (viewModel.RuntimePage!.Settings!.Collection.CredentialSaved)
        {
            var check = viewModel.RuntimePage.CheckCollectionCommand.ExecuteAsync(null);
            Require(viewModel.RuntimePage.Message == "正在核对采集连接…",
                "The form must show that it is waiting on the sync service.");
            await check;
            Require(viewModel.RuntimePage.Message == "采集账号列表已刷新。" &&
                viewModel.RuntimePage.Settings.Collection.CheckedAt is not null,
                "A valid bridge response must be reported after the local API persists it.");
        }
        await viewModel.RuntimePage!.PauseClaimingCommand.ExecuteAsync(null);
        Require(viewModel.RuntimePage.Settings?.DispatchEnabled == false, "Pausing must stop claiming new tasks.");
        var settings = window.GetVisualDescendants().OfType<RuntimeSettingsView>().Single();
        var settingsTabs = settings.FindControl<TabControl>("SettingsTabs")!;
        settingsTabs.SelectedIndex = 3;
        Dispatcher.UIThread.RunJobs();
        Require(settings.FindControl<TextBlock>("InstalledReleaseVersion")?.Text == viewModel.RuntimePage.Updates.CurrentVersion &&
                settings.FindControl<Button>("CheckForUpdates")?.IsEnabled == true &&
                VisibleText(window).Contains("当前版本"), "Settings must show the installed version and a manual check action.");
        var updates = viewModel.RuntimePage.Updates;
        updates.Update = new(new Version(99, 0, 0), "fixture.exe", 1, "",
            new Uri("https://github.com/"), new Uri("https://github.com/"), "隔离发行日志");
        Dispatcher.UIThread.RunJobs();
        var releaseNotes = settings.FindControl<SelectableTextBlock>("UpdateReleaseNotes");
        Require(releaseNotes is { IsEffectivelyVisible: true, Text: "隔离发行日志" },
            "The update tab must display release notes without a browser.");
        Require(settings.FindControl<CheckBox>("AutoCheckUpdates") is { IsChecked: not null },
            "The update tab must expose the automatic check switch.");
        Require(settings.FindControl<Button>("InstallUpdate") is { IsEffectivelyVisible: true, IsEnabled: true },
            "A discovered release must offer the one-click install action.");
        updates.Phase = ReleaseUpdatePhase.Downloading;
        updates.PhaseLabel = "正在下载安装包";
        updates.ProgressPercent = 37;
        updates.PercentText = "37%";
        updates.ProgressDetail = "12.0 MB / 32.0 MB · 2.0 MB/s · 剩余约 10 秒";
        Dispatcher.UIThread.RunJobs();
        var updateProgress = settings.FindControl<ProgressBar>("UpdateDownloadProgress");
        Require(updateProgress is { IsEffectivelyVisible: true } && Math.Abs(updateProgress.Value - 37) < 0.5,
            "Download progress must be bound to the real byte count on a visible progress bar.");
        Require(settings.FindControl<TextBlock>("UpdateProgressDetail")?.Text is { } detail &&
            detail.Contains("12.0 MB") && detail.Contains("37%") == false && updates.PercentText == "37%",
            "The progress panel must show downloaded and total size separately from the percentage.");
        updates.Phase = ReleaseUpdatePhase.Available;
        Dispatcher.UIThread.RunJobs();
        Require(updateProgress is { IsEffectivelyVisible: false },
            "The progress bar must disappear once downloading ends.");
        updates.Update = null;
        updates.Phase = ReleaseUpdatePhase.Idle;
        await StorageRetentionChecks.VerifyAsync(settings, viewModel.RuntimePage.Retention, endpoint);
        settings.FindControl<TabControl>("SettingsTabs")!.SelectedIndex = 1;
        var notifications = viewModel.RuntimePage.Notifications;
        await notifications.RefreshCommand.ExecutionTask!;
        Dispatcher.UIThread.RunJobs();
        Require(notifications.Rows.Single().StateLabel == "需要处理", "The notification tab must load the actual failed notification.");
        Require(!notifications.RetryCommand.CanExecute(null), "A visible notification must be selected before retrying.");
        notifications.Selected = notifications.Rows.Single();
        Require(notifications.Selected.Detail.Contains("采集服务暂不可用") && notifications.RetryCommand.CanExecute(null),
            "The selected notification must show its issue and enable retry.");
        await notifications.RetryCommand.ExecuteAsync(null);
        Require(notifications.Message == "已安排重试" && notifications.Selected?.StateLabel == "待通知",
            "Retry must schedule and refresh the selected notification in place.");
        window.Width = 900;
        window.Height = 610;
        Dispatcher.UIThread.RunJobs();
        CheckVisibleControl<Button>("重试所选");
        await OpenPageAsync("works");
        Require(!viewModel.WorksFolderTree.ShowFolders, "The folder tree should collapse automatically on a compact desktop.");
        CheckVisibleControl<SplitButton>("导入文件／ZIP");
        CheckVisibleControl<Button>("发布作品");
        var search = window.GetVisualDescendants().OfType<TextBox>().Single(control => control.IsEffectivelyVisible &&
            control.PlaceholderText == "搜索文案、话题、文件名或账号");
        Require(search.Bounds.Width >= 170, "Work search must retain usable width at 900 × 610.");
        await OpenPageAsync("queue");
        CheckVisibleControl<Button>("移出本条");
        if (viewModel.QueueRows.Length > 0)
            viewModel.QueueRows[0].IsChecked = true;
        Dispatcher.UIThread.RunJobs();
        CheckVisibleControl<Button>("继续所选");
        CheckVisibleControl<Button>("取消所选");
        viewModel.ClearQueueChecksCommand.Execute(null);
        await OpenPageAsync("receipts");
        CheckVisibleControl<Button>("查看记录");
        if (viewModel.Rows.Length > 0)
            viewModel.Rows.First().IsChecked = true;
        Dispatcher.UIThread.RunJobs();
        CheckVisibleControl<Button>(viewModel.ExportSelectionCaption);
        viewModel.ClearReceiptSelectionCommand.Execute(null);
        viewModel.CurrentCatalogRow = viewModel.Rows.Single(row => row.Id == receiptRow.Id);
        viewModel.ShowReceiptDetails = details => ReceiptLinkChecks.VerifyAsync(window, details, endpoint, receiptRow.Id!);
        await viewModel.OpenReceiptCommand.ExecuteAsync(null);
        Require(viewModel.ActionMessage.Length == 0, "Receipt link workflow failed: " + viewModel.ActionMessage);
        viewModel.StartGuideCommand.Execute(null);
        await viewModel.NavigationLoad;
        Dispatcher.UIThread.RunJobs();
        Require(viewModel.IsGuiding && viewModel.GuideSteps.Length == viewModel.GuideStepTotal &&
                viewModel.GuideCompletedCount == 3 &&
                viewModel.SelectedGuideStep is { Number: 1 } &&
                viewModel.GuideStepPosition == $"第 1 / {viewModel.GuideStepTotal} 步",
            "The tour must resume on the first unfinished step of the saved workspace.");
        Require(viewModel.SelectedPage.Id == "accounts" &&
                VisibleText(window).Contains("退出引导") &&
                VisibleText(window).Contains("已有启用账号。打开账号管理，核验抖音号与登录状态。"),
            "The tour must open the account screen and explain the outstanding account step.");
        Require(viewModel.GuideSteps[0].Body == "已有启用账号。打开账号管理，核验抖音号与登录状态。" &&
                viewModel.GuideSteps[3].Body == "已有平台接收记录。可预览原图、截图并打包导出。",
            "Guide advice must reflect the saved accounts and received records.");
        viewModel.StopGuideCommand.Execute(null);
        Dispatcher.UIThread.RunJobs();
        using var guideClient = new WorkspaceClient(endpoint);
        var health = await guideClient.GetAsync<ServiceHealth>("/api/health");
        Require(window.Title == $"序作 · 投稿工作台 {health.Version}", "Guide must show the upgraded release title.");
        await CompactWindowChecks.VerifyAsync(window, viewModel);
        await TaskDialogLayoutChecks.VerifyAsync(window, endpoint);
        Console.WriteLine("Short client fits workbench, navigation and newcomer actions at simulated 125% work-area dimensions.");
        await ScheduleChecks.VerifyAsync(window);
        await MergeChecks.VerifyAsync(window);
        Console.WriteLine("Native scheduling keeps the chosen minute and merge dialogs keep explicit choices.");
        using (var batchClient = new WorkspaceClient(endpoint))
            await BatchEditChecks.VerifyAsync(window, batchClient);
        if (args.Length == 3)
        {
            await ImportGroupingChecks.VerifyAsync(window, endpoint, args[2]);
            await NewWorkChecks.VerifyAsync(window, viewModel, endpoint, args[2]);
        }
        await ReceiptCategoryChecks.VerifyAsync(window, viewModel, guideClient);
        Console.WriteLine("Receipt classification, original path search and immutable snapshot verified.");
        await QueueFolderChecks.VerifyAsync(window, viewModel, guideClient);
        Console.WriteLine("Queue folders, scoped selection, and preserved checks verified.");
        await LibraryDragChecks.VerifyAsync(window, viewModel, endpoint);
        await CatalogSearchChecks.VerifyAsync(viewModel, guideClient);
        await ReceiptSelectionChecks.VerifyAsync(viewModel, guideClient);
        await ArrangementRestrictionChecks.VerifyAsync(window, viewModel, guideClient);
        await CatalogSortChecks.VerifyAsync(window, viewModel, guideClient);
        Console.WriteLine("Native work and receipt sort options honor their acceptance, account, edit time and Pinyin keys.");
        await WorkSelectionChecks.VerifyAsync(window, viewModel, guideClient);
        Console.WriteLine("Native works recycling discloses the hidden check and preserves the visible highlighted work.");
        await CompletedHistoryChecks.VerifyAsync(window, viewModel, guideClient);
        Console.WriteLine("Native Completed history groups real batches, preserves picks and keeps processing queues flat.");
        await CatalogRefreshChecks.VerifyAsync(window, viewModel, guideClient);
        if (args.Length == 3)
        {
            await OpenPageAsync("home");
            string offline = Path.Combine(Path.GetDirectoryName(args[2])!, "offline.fixture");
            await File.WriteAllTextAsync(offline, "");
            try
            {
                await viewModel.RefreshProgressAsync(deadline.Token);
                Require(viewModel.Connection == "本机已连接", "One failed poll must not interrupt the workspace.");
                await viewModel.RefreshProgressAsync(deadline.Token);
                Require(viewModel.Connection == "连接暂不可用" && viewModel.ReloadCaption == "重新连接" && !viewModel.CanDispatch,
                    "Repeated failures must disable dispatch and expose reconnection.");
            }
            finally { File.Delete(offline); }
            await viewModel.RefreshProgressAsync(deadline.Token);
            Require(viewModel.Connection == "本机已连接" && viewModel.CanDispatch && viewModel.Message.Length == 0,
                "A recovered service must reload page data and restore its dispatch mode.");
        }
        exitCode = 0;
        Console.WriteLine("Avalonia rendered and verified home, queue, works, accounts, records and guide.");
    }
    catch (Exception error)
    {
        Console.Error.WriteLine(error);
    }
    finally
    {
        window.Close();
        deadline.Cancel();
    }

    async Task OpenPageAsync(string key)
    {
        viewModel.NavigateCommand.Execute(key);
        await viewModel.NavigationLoad;
        Dispatcher.UIThread.RunJobs();
        Require(viewModel.Message.Length == 0, viewModel.Message);
    }

    void CheckVisibleControl<T>(string caption) where T : ContentControl
    {
        var control = window.GetVisualDescendants().OfType<T>()
            .Single(item => item.IsEffectivelyVisible && Equals(item.Content, caption));
        var start = control.TranslatePoint(default, window);
        var end = control.TranslatePoint(new Point(control.Bounds.Width, control.Bounds.Height), window);
        Require(start is { X: >= 0, Y: >= 0 } && end is { } bottom && bottom.X <= window.Bounds.Width + 1 &&
            bottom.Y <= window.Bounds.Height + 1, $"{caption} must fit in the compact window.");
    }
});
Dispatcher.UIThread.MainLoop(deadline.Token);
return exitCode;

static HashSet<string?> VisibleText(Window window) => window.GetVisualDescendants().OfType<TextBlock>()
    .Where(text => text.IsEffectivelyVisible).Select(text => text.Text).ToHashSet();

static void Require(bool success, string message)
{
    if (!success)
        throw new InvalidOperationException(message);
}
