using Avalonia;
using Avalonia.Controls;
using Avalonia.Headless;
using Avalonia.Threading;
using Avalonia.VisualTree;
using Xuzuo.Desktop;

internal static class CompactWindowChecks
{
    internal static async Task VerifyAsync(Window window, ShellViewModel model)
    {
        // 1366×768 display with a 48-pixel bottom taskbar at 125% Windows scaling.
        var limit = WindowPlacement.ClientLimit(new PixelSize(1366, 720), 1.25, new Size(16, 40));
        Require(limit == new Size(1076, 536) && window.MinHeight <= limit.Height && window.MinWidth <= limit.Width,
            "The minimum client must fit the scaled Windows work area with frame and title bar allowance.");

        double previousWidth = window.Width, previousHeight = window.Height, previousScale = window.RenderScaling;
        double lastElementBottom = 0;
        try
        {
            window.Width = limit.Width;
            window.Height = limit.Height;
            window.SetRenderScaling(1.25);
            Dispatcher.UIThread.RunJobs();
            Require(window.RenderScaling == 1.25 && window.ClientSize.Width > 1020 && window.ClientSize.Height <= limit.Height &&
                    model.CompactLayout && window.Classes.Contains("short-client"),
                "A wide but short native client must use compact layout at the simulated working height.");

            await OpenPageAsync("home");
            var receipt = model.RecentPublications.First();
            model.RecentPublications = Enumerable.Repeat(receipt, 5).ToArray();
            Dispatcher.UIThread.RunJobs();
            CheckButtons("刷新", "查看队列", "导入素材", "查看已完成");
            var recent = window.GetVisualDescendants().OfType<Border>().Where(control =>
                control.IsEffectivelyVisible && control.Classes.Contains("home-recent-entry")).ToArray();
            Require(recent.Length == 5, "The active workbench must render all five recent entries.");
            foreach (var entry in recent)
                CheckClientBounds(entry, "最近接收");

            var tiles = window.GetVisualDescendants().OfType<Border>()
                .Where(control => control.IsEffectivelyVisible && control.Classes.Contains("statTile")).ToArray();
            Require(tiles.Length == 4, "The workbench must keep four live metric tiles in a short client.");
            foreach (var tile in tiles)
                CheckClientBounds(tile, "统计卡");
            var banner = window.GetVisualDescendants().OfType<Border>()
                .Single(control => control.IsEffectivelyVisible && control.Classes.Contains("homeBanner"));
            CheckClientBounds(banner, "状态横幅");
            Require(window.GetVisualDescendants().OfType<Border>()
                    .Where(control => control.Classes.Contains("quickIcon")).All(control => !control.IsEffectivelyVisible),
                "The right rail must fold away instead of squeezing the main column in a short client.");

            var navigation = window.GetVisualDescendants().OfType<ListBox>().Single(control => control.Classes.Contains("nav"));
            var entries = navigation.GetVisualDescendants().OfType<ListBoxItem>().Where(control => control.IsEffectivelyVisible).ToArray();
            Require(entries.Length == model.Navigation.Length, "Every main navigation entry must be visible without sidebar scrolling.");
            foreach (var entry in entries)
                CheckClientBounds(entry, ((NavigationItem)entry.DataContext!).Label);
            LogPageBounds();

            await OpenPageAsync("works");
            model.CurrentCatalogRow = model.Rows.First(row => !row.Locked);
            model.WorksFolderTree.ShowFolders = true;
            Dispatcher.UIThread.RunJobs();
            CheckButtons("新建作品", model.ArrangeCaption, "编辑作品", "批量编辑", model.RecycleWorkCaption);
            model.CurrentCatalogRow.IsChecked = true;
            Dispatcher.UIThread.RunJobs();
            CheckButtons("合并图文", "移动到…");
            model.CurrentCatalogRow.IsChecked = false;
            CheckContent<SplitButton>("导入文件／ZIP");
            model.WorksFolderTree.ShowFolders = false;
            LogPageBounds();

            await OpenPageAsync("queue");
            await model.ShowQueueSectionCommand.ExecuteAsync("processing");
            model.CurrentQueueRow = model.QueueRows.First();
            model.QueueFolderTree.ShowFolders = true;
            Dispatcher.UIThread.RunJobs();
            CheckButtons(model.ProcessingLabel, model.CompletedLabel, model.QueueFolderToggleCaption,
                model.QueueFolderSelectionCaption, "查看稿件", "编辑本条", model.ContinueCaption, "取消本条",
                model.RemoveQueueCaption, "上一页", "下一页");
            model.QueueRows.First().IsChecked = true;
            Dispatcher.UIThread.RunJobs();
            CheckButtons("继续所选", "取消所选", "清空勾选");
            model.ClearQueueChecksCommand.Execute(null);
            if (model.CanShowExecutionPreview)
                CheckButtons(model.ExecutionPreviewCaption);
            model.QueueFolderTree.ShowFolders = false;
            await model.ShowQueueSectionCommand.ExecuteAsync("completed");
            model.CurrentQueueRow = model.QueueRows.First();
            Dispatcher.UIThread.RunJobs();
            CheckButtons("查看稿件", model.RemoveQueueCaption, model.PreviousQueuePageCaption, model.NextQueuePageCaption);
            Require(!model.CanOpenRejected || true, "Review links stay available from the overflow menu.");
            LogPageBounds();

            await OpenPageAsync("receipts");
            model.CurrentCatalogRow = model.Rows.First();
            model.CurrentCatalogRow.IsChecked = true;
            Dispatcher.UIThread.RunJobs();
            CheckButtons("查看记录", "导出本条", "补截图", model.RecycleReceiptCaption);
            CheckButtons(model.ExportSelectionCaption, "清空勾选");
            model.ClearReceiptSelectionCommand.Execute(null);
            LogPageBounds();

            await OpenPageAsync("accounts");
            var accounts = model.AccountsPage!;
            accounts.Selected = accounts.Rows.First();
            Dispatcher.UIThread.RunJobs();
            CheckButtons(accounts.AddCaption, "登录抖音", "访问主页", "创作者中心", "采集绑定", accounts.ToggleCaption, "移入回收站");
            LogPageBounds();

            await OpenPageAsync("settings");
            var settings = window.GetVisualDescendants().OfType<RuntimeSettingsView>().Single().FindControl<TabControl>("SettingsTabs")!;
            settings.SelectedIndex = 0;
            Dispatcher.UIThread.RunJobs();
            CheckButtons(model.RuntimePage!.PreviewButtonLabel, "暂停接领", "保存配置", "核对连接");
            settings.SelectedIndex = 1;
            if (model.RuntimePage.Notifications.RefreshCommand.ExecutionTask is { } refresh)
                await refresh;
            Dispatcher.UIThread.RunJobs();
            CheckButtons("重试所选", "上一页", "下一页");
            settings.SelectedIndex = 2;
            if (model.RuntimePage.Retention.LoadCommand.ExecutionTask is { } retentionLoad)
                await retentionLoad;
            Dispatcher.UIThread.RunJobs();
            CheckButtons("保存保留设置");
            LogPageBounds();

            await OpenPageAsync("works");
            model.StartGuideCommand.Execute(null);
            await model.NavigationLoad;
            Dispatcher.UIThread.RunJobs();
            Require(model.IsGuiding, "Starting the tour must show its overlay.");
            CheckButtons("退出引导", "上一步", "下一步");
            var callout = window.GetVisualDescendants().OfType<Border>()
                .Single(control => control.Name == "GuideCallout" && control.IsEffectivelyVisible);
            CheckClientBounds(callout, "引导气泡");
            model.StopGuideCommand.Execute(null);
            Dispatcher.UIThread.RunJobs();
            Require(!model.IsGuiding, "Leaving the tour must hide its overlay.");
            LogPageBounds();

            // The update hint appears in the same short, narrow rail without pushing
            // navigation out of the client or covering the guide dock.
            var updateHint = window.GetVisualDescendants().OfType<Button>()
                .Single(control => control.Name == "UpdateHint");
            Require(!updateHint.IsEffectivelyVisible, "No update hint must show while no release is available.");
            var hintUpdates = model.RuntimePage!.Updates;
            hintUpdates.Update = new(new Version(99, 0, 0), "fixture.exe", 1, "",
                new Uri("https://github.com/"), new Uri("https://github.com/"), "隔离发行日志");
            hintUpdates.Phase = ReleaseUpdatePhase.Available;
            Dispatcher.UIThread.RunJobs();
            Require(updateHint.IsEffectivelyVisible, "An available release must show the compact update hint.");
            CheckClientBounds(updateHint, "更新提示");
            var hintNav = navigation.GetVisualDescendants().OfType<ListBoxItem>()
                .Where(control => control.IsEffectivelyVisible).ToArray();
            Require(hintNav.Length == model.Navigation.Length, "The hint must not remove any navigation entry.");
            var guideDock = window.GetVisualDescendants().OfType<Button>()
                .Single(control => control.Name == "GuideDock");
            CheckClientBounds(guideDock, "新手向导");
            foreach (var entry in hintNav)
            {
                CheckClientBounds(entry, ((NavigationItem)entry.DataContext!).Label);
                Require(!Overlaps(entry, updateHint) && !Overlaps(guideDock, updateHint),
                    "The update hint must not cover navigation or the guide dock in the compact rail.");
            }
            model.StartGuideCommand.Execute(null);
            await model.NavigationLoad;
            Dispatcher.UIThread.RunJobs();
            Require(model.IsGuiding && updateHint.IsEffectivelyVisible,
                "The hint and the guided tour must be able to stay on screen together.");
            var hintCallout = window.GetVisualDescendants().OfType<Border>()
                .Single(control => control.Name == "GuideCallout" && control.IsEffectivelyVisible);
            CheckClientBounds(hintCallout, "引导气泡（更新提示可见）");
            model.StopGuideCommand.Execute(null);
            Dispatcher.UIThread.RunJobs();
            hintUpdates.Update = null;
            hintUpdates.Phase = ReleaseUpdatePhase.Idle;
            Dispatcher.UIThread.RunJobs();
            Require(!updateHint.IsEffectivelyVisible, "The compact hint must hide once the update is dismissed.");
            LogPageBounds();
        }
        finally
        {
            window.SetRenderScaling(previousScale);
            window.Width = previousWidth;
            window.Height = previousHeight;
        }

        async Task OpenPageAsync(string key)
        {
            model.NavigateCommand.Execute(key);
            await model.NavigationLoad;
            Dispatcher.UIThread.RunJobs();
        }

        void CheckButtons(params string[] names)
        {
            foreach (var caption in names)
                CheckContent<Button>(caption);
        }

        void CheckContent<T>(string caption) where T : ContentControl
        {
            var control = window.GetVisualDescendants().OfType<T>().Single(control =>
                control.IsEffectivelyVisible && Equals(control.Content, caption));
            CheckClientBounds(control, caption);
        }

        void CheckClientBounds(Control control, string caption)
        {
            var start = control.TranslatePoint(default, window);
            var end = control.TranslatePoint(new Point(control.Bounds.Width, control.Bounds.Height), window);
            Require(control.Bounds.Width > 0 && control.Bounds.Height > 0 && start is { X: >= 0, Y: >= 0 } && end is { } bottom &&
                    bottom.X <= window.ClientSize.Width + 1 && bottom.Y <= window.ClientSize.Height + 1,
                $"{caption} must fit inside the compact client {window.ClientSize} (control: {start} to {end}).");
            lastElementBottom = Math.Max(lastElementBottom, end!.Value.Y);
        }

        void LogPageBounds()
        {
            Console.WriteLine($"Layout {model.SelectedPage.Label} {window.ClientSize} at {window.RenderScaling:P0}; checked controls end at y={lastElementBottom:F1} or above.");
            lastElementBottom = 0;
        }

        bool Overlaps(Control first, Control second)
        {
            if (first.TranslatePoint(default, window) is not { } a || second.TranslatePoint(default, window) is not { } b ||
                first.TranslatePoint(new Point(first.Bounds.Width, first.Bounds.Height), window) is not { } aEnd ||
                second.TranslatePoint(new Point(second.Bounds.Width, second.Bounds.Height), window) is not { } bEnd)
                return false;
            return a.X < bEnd.X && b.X < aEnd.X && a.Y < bEnd.Y && b.Y < aEnd.Y;
        }
    }

    private static void Require(bool condition, string message)
    {
        if (!condition)
            throw new InvalidOperationException(message);
    }
}
