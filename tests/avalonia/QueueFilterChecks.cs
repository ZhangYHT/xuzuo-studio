using Avalonia.Automation;
using Avalonia.Controls;
using Avalonia.Threading;
using Avalonia.VisualTree;
using System.Text.Json;
using Xuzuo.Desktop;

internal static class QueueFilterChecks
{
    internal static async Task VerifyControlsAsync(Window window, ShellViewModel model)
    {
        Dispatcher.UIThread.RunJobs();
        var controls = window.GetVisualDescendants().OfType<ComboBox>().Where(control => control.IsEffectivelyVisible).ToArray();
        var accountFilter = controls.Single(control => AutomationProperties.GetName(control) == "按账号筛选发布队列");
        var stateFilter = controls.Single(control => AutomationProperties.GetName(control) == "按处理状态筛选发布队列");
        var account = model.QueueAccountOptions.Single(option => option.Id is not null);
        accountFilter.SelectedItem = account;
        await model.QueueFilterLoad;
        Require(model.SelectedQueueAccount?.Id == account.Id && model.QueueRows.All(row => row.Item.AccountId == account.Id),
            "The native account selector must retain the selected owner and refresh the queue from the service.");

        stateFilter.SelectedItem = model.QueueStateOptions.Single(option => option.Id == "cancelled");
        await model.QueueFilterLoad;
        Require(model.QueueRows is [{ Item.State: "cancelled" }], "The native state selector must scope the service page and count.");
        model.CheckQueuePageCommand.Execute(null);
        stateFilter.SelectedItem = model.QueueStateOptions.Single(option => option.Id == "paused");
        await model.QueueFilterLoad;
        Require(model.QueueRows is [{ Item.State: "paused", IsChecked: false }] && model.HasQueueChecks,
            "Changing the state selector must preserve the old check and leave the newly shown work unselected.");
        model.CheckQueuePageCommand.Execute(null);

        stateFilter.SelectedItem = model.QueueStateOptions[0];
        await model.QueueFilterLoad;
        accountFilter.SelectedItem = model.QueueAccountOptions[0];
        await model.QueueFilterLoad;
        Require(model.QueueRows.Length == 2 && model.QueueRows.All(row => row.IsChecked),
            "Returning to the full scope must show exactly the previously checked filtered rows.");
        model.QueueRows.Single(row => row.Item.State == "paused").IsChecked = false;
        model.SelectedPage = model.Navigation.Single(page => page.Id == "works");
        await model.NavigationLoad;
        model.CurrentCatalogRow = model.Rows.Single(row => row.Name.EndsWith("投稿已接收"));
        Require(!model.HasRelatedPlans, "Work with only completed plans must offer no related-plan shortcut.");
        model.CurrentCatalogRow = model.Rows.Single(row => row.Name.EndsWith("投稿暂停"));
        Require(model.HasRelatedPlans, "Work still having a paused plan must offer the related-plan shortcut.");
        await model.ViewRelatedPlansCommand.ExecuteAsync(null);
        Require(model.IsQueue && model.IsRelatedQueue && model.QueueRows is [{ Item.State: "paused", IsChecked: false }] && model.HasQueueChecks,
            "Viewing related plans must scope the queue to the highlighted work without altering existing checks.");
        await model.ClearRelatedQueueCommand.ExecuteAsync(null);
        Require(!model.IsRelatedQueue && model.QueueRows.Length == 2 && model.QueueRows.Single(row => row.IsChecked).Item.State == "cancelled",
            "Clearing the related scope must restore all rows and preserve the earlier selection.");
        model.ClearQueueChecksCommand.Execute(null);
        await VerifyEditorCleanupAsync(window, model);
    }

    private static async Task VerifyEditorCleanupAsync(Window window, ShellViewModel model)
    {
        const string waiting = "上一条编辑页仍在收尾，后续稿件等待中。请稍候；若持续等待，请核对原 Chrome 窗口。";
        var queued = Row("cleanup-waiting", "cleanup-account", "queued");
        var paused = Row("cleanup-paused", "cleanup-account", "paused") with { Error = "隔离测试：选曲失败", Phase = "music" };
        var page = new QueuePage("processing", new(2, 0), 0, 50, [queued, paused], "cleanup-fixture",
            WaitingForEditorCleanup: true);
        var footer = window.GetVisualDescendants().OfType<TextBlock>().Single(control =>
            AutomationProperties.GetName(control) == "队列状态与失败详情");
        model.DisplayQueue(page);
        model.CurrentQueueRow = model.QueueRows[0];
        Dispatcher.UIThread.RunJobs();
        Require(model.QueueIssue == waiting && footer.IsEffectivelyVisible && footer.Text == waiting,
            "A waiting processing queue must explain previous editor cleanup in the existing native footer.");
        model.CurrentQueueRow = model.QueueRows[1];
        Dispatcher.UIThread.RunJobs();
        Require(footer.Text == "选择音乐 · 隔离测试：选曲失败",
            "A selected work's persisted failure must take priority over the general cleanup wait.");
        model.CurrentQueueRow = null;
        Dispatcher.UIThread.RunJobs();
        Require(footer.Text == waiting, "Clearing the selected failure must restore the queue's cleanup explanation.");

        model.DisplayQueue(page with { WaitingForEditorCleanup = false });
        Dispatcher.UIThread.RunJobs();
        Require(!model.HasQueueIssue && !footer.IsEffectivelyVisible, "Resolved cleanup must remove the waiting explanation.");
        model.DisplayQueue(page with { ClaimingEnabled = false });
        Require(!model.HasQueueIssue, "Stopped claiming must not be described as waiting for editor cleanup.");
        model.DisplayQueue(page with { Section = "completed" });
        Require(!model.HasQueueIssue, "Completed history must never show a pending editor cleanup warning.");
        model.DisplayQueue(page);
        model.NavigateCommand.Execute("works");
        Require(!model.HasQueueIssue, "Leaving or unloading the queue must clear the previous cleanup status.");
        await model.NavigationLoad;
        model.NavigateCommand.Execute("queue");
        await model.NavigationLoad;
        Require(!model.HasQueueIssue, "Returning to the real queue must not retain the synthetic cleanup state.");
    }

    internal static void Verify()
    {
        var json = new JsonSerializerOptions { PropertyNamingPolicy = JsonNamingPolicy.SnakeCaseLower };
        const string legacy = "{\"section\":\"processing\",\"counts\":{\"processing\":0,\"completed\":0},\"offset\":0,\"limit\":50,\"items\":[],\"cursor\":\"fixture\"}";
        Require(JsonSerializer.Deserialize<QueuePage>(legacy, json)?.WaitingForEditorCleanup == false &&
                JsonSerializer.Deserialize<QueuePage>(legacy[..^1] + ",\"waiting_for_editor_cleanup\":true}", json)?.WaitingForEditorCleanup == true,
            "The queue contract must default missing cleanup status to false and read the optional snake-case flag.");
        using var model = new ShellViewModel(null);
        QueueFilterOption[] accounts = [new("a", "账号甲"), new("b", "账号乙")];
        var first = Row("1", "a", "queued");
        var second = Row("2", "a", "queued");
        var hidden = Row("3", "b", "paused");

        var cutoff = DateTimeOffset.Parse("2026-11-25T05:50:11+00:00");
        Require(new QueueRow(first, true, cutoff).Problem == "队列最早 13:50:11 接领" &&
                new QueueRow(first, false, cutoff).Problem.Length == 0 &&
                new QueueRow(second with { LocalDueAt = "2026-11-25T14:00:00+08:00" }, true, cutoff).Problem.Length == 0 &&
                new QueueRow(hidden with { Error = "上传中断" }, true, cutoff).Problem == "上传中断",
            "Only queued items held by the current interval should show the earliest next claim, preserving stronger reasons.");

        model.DisplayQueue(Page("processing", [hidden]));
        model.QueueRows[0].IsChecked = true;
        model.SelectedQueueAccount = model.QueueAccountOptions.Single(option => option.Id == "a");
        model.SelectedQueueState = model.QueueStateOptions.Single(option => option.Id == "queued");
        model.DisplayQueue(Page("processing", [first], claiming: false));
        Require(model.QueueRows[0].Status == "已暂停接领" && !model.QueueRows[0].IsChecked,
            "A filtered previously authorized row must be identified as waiting on stopped claiming, with no implicit check.");
        model.CheckQueuePageCommand.Execute(null);
        Require(model.QueueSelectionLabel.Contains("已勾选 2 条") && model.QueueSelectionLabel.Contains("1 条在其他页或筛选外"),
            "Selecting a filtered page must add its shown rows and preserve explicit earlier checks.");

        model.DisplayQueue(Page("processing", [second], offset: 1));
        Require(!model.QueueRows[0].IsChecked, "Changing pages must not implicitly mark newly presented rows.");
        model.CheckQueuePageCommand.Execute(null);
        model.DisplayQueue(Page("processing", [first with { ControlRevision = 2 }]));
        Require(model.QueueRows[0].IsChecked && model.QueueRows[0].Item.ControlRevision == 2 &&
                model.QueueSelectionLabel.Contains("已勾选 3 条"),
            "Returning to a page must restore its explicit check and show the refreshed revision.");

        model.DisplayQueue(Page("completed", [Row("4", "a", "completed")]));
        Require(!model.HasQueueChecks, "Completed and processing selections must be independent.");
        model.CheckQueuePageCommand.Execute(null);
        model.DisplayQueue(Page("processing", [hidden]));
        Require(model.QueueRows[0].IsChecked && model.QueueSelectionLabel.Contains("已勾选 3 条"),
            "Changing sections must preserve all explicit processing checks including out-of-scope rows.");
        model.ClearQueueChecksCommand.Execute(null);
        Require(!model.HasQueueChecks && !model.QueueRows[0].IsChecked, "Clear must apply to every page in this section.");
        model.DisplayQueue(Page("completed", [Row("4", "a", "completed")]));
        Require(model.QueueRows[0].IsChecked, "Clearing processing must preserve completed checks.");

        QueuePage Page(string section, QueueItem[] items, int offset = 0, bool claiming = true)
            => new(section, new(2, 1), offset, 1, items, "synthetic-cursor", accounts, claiming);
    }

    private static QueueItem Row(string id, string account, string state) => new(
        id, "work-" + id, "稿件" + id, account, "隔离账号", "douyin", state,
        null, null, null, null, 1, ["start"], null, null, null, false, null, null, null);

    private static void Require(bool condition, string message)
    {
        if (!condition)
            throw new InvalidOperationException(message);
    }
}
