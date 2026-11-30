using Avalonia.Controls;
using Avalonia.Threading;
using Avalonia.VisualTree;
using Xuzuo.Desktop;

internal static class ArrangementRestrictionChecks
{
    internal static async Task VerifyAsync(Window owner, ShellViewModel shell, WorkspaceClient client)
    {
        await VerifyMatrixAsync(owner);

        const string label = "确认窗口已有计划验收";
        var accounts = await client.GetAsync<ItemsResponse<AccountItem>>("/api/v2/accounts");
        var account = accounts.Items.Single();
        var works = await client.GetAsync<ItemsResponse<WorkItem>>("/api/v2/works");
        string asset = works.Items.Where(work => work.Kind == "image").SelectMany(work => work.Assets ?? [])
            .First(item => item.Mime?.StartsWith("image/", StringComparison.Ordinal) == true).Id;
        var work = await client.WriteAsync<LibraryFolderChangeResult>(HttpMethod.Post, "/api/v2/works", new
        {
            Body = label, Kind = "image", AssetIds = new[] { asset }, IdempotencyKey = Guid.NewGuid().ToString("N")
        });
        var existing = await client.WriteAsync<LibraryFolderChangeResult>(HttpMethod.Post, "/api/v2/publication-plans", new
        {
            WorkId = work.Id, AccountId = account.Id, ExpectedRevision = work.Revision, IdempotencyKey = Guid.NewGuid().ToString("N")
        });
        await shell.SeeProcessingPublicationsCommand.ExecuteAsync(null);
        shell.QueueRows.First(row => row.Item.Id != existing.Id).IsChecked = true;
        await OpenWorksAsync();
        var chosen = shell.Rows.Single(row => row.Id == work.Id);
        chosen.IsChecked = true;
        var previousDialog = shell.ShowArrangement;
        try
        {
            shell.ShowArrangement = async matrix =>
            {
                var dialog = new PublishWindow(matrix);
                var closed = dialog.ShowDialog<PublicationArrangement?>(owner);
                try
                {
                    Dispatcher.UIThread.RunJobs();
                    var link = dialog.GetVisualDescendants().OfType<Button>().Single(control => control.IsEffectivelyVisible &&
                        Equals(control.Content, "已有计划"));
                    Require(!matrix.ConfirmCommand.CanExecute(null) && link.IsEnabled,
                        "The actual active pair must show its queue link, with no possible authorization in this window.");
                    link.Command!.Execute(null);
                    return await closed;
                }
                finally
                {
                    if (!closed.IsCompleted)
                        dialog.Close();
                }
            };
            await shell.ArrangeCommand.ExecuteAsync(null);
            Require(shell.IsRelatedQueue && shell.IsQueue && shell.QueueRows.Single().Item.Id == existing.Id &&
                    shell.CurrentQueueRow?.Item.Id == existing.Id && shell.SelectedQueueAccount?.Id == account.Id &&
                    shell.QueueSelectionLabel.Contains("1 条在其他页或筛选外") && shell.ActionMessage == "已定位原计划。",
                "The direct link must locate the exact original task under its account, preserving prior queue checks.");
            var pending = await client.GetAsync<PendingArrangement>("/api/v4/native-arrangements/pending");
            Require(pending.Arrangement is null, "Opening the existing plan must not confirm or authorize any new posting.");
            shell.ClearQueueChecksCommand.Execute(null);
            await OpenWorksAsync();
            Require(shell.Rows.Single(row => row.Id == work.Id).IsChecked, "Leaving the matrix must keep catalog selections.");
            shell.ClearWorkSelectionCommand.Execute(null);
        }
        finally
        {
            shell.ShowArrangement = previousDialog;
        }

        async Task OpenWorksAsync()
        {
            shell.NavigateCommand.Execute("works");
            await shell.NavigationLoad;
            shell.WorksFolderTree.Selected = shell.WorksFolderTree.Roots.Single();
        }
    }

    private static async Task VerifyMatrixAsync(Window owner)
    {
        PublicationWorkOption[] works = [new("one", "第一份", 1), new("two", "第二份", 2), new("three", "第三份", 3)];
        PublicationAccountOption[] accounts = [new("a", "甲"), new("b", "乙"), new("c", "丙")];
        PublicationPairRestriction[] restrictions = [new("one", "a", "task-one-a", "active", true),
            new("two", "a", "task-two-a", "verification", true), .. works.Select(work =>
                new PublicationPairRestriction(work.Id, "c", "task-" + work.Id + "-c", "finishing", false))];
        var model = new PublicationArrangementViewModel(works, accounts, restrictions);
        var dialog = new PublishWindow(model);
        var closed = dialog.ShowDialog<PublicationArrangement?>(owner);
        try
        {
            Dispatcher.UIThread.RunJobs();
            var boxes = dialog.GetVisualDescendants().OfType<CheckBox>().Where(control => control.IsEffectivelyVisible).ToArray();
            Require(boxes.Length == 4 && boxes.All(box => box.IsChecked == false),
                "Only eligible pairs have a checkbox and none start checked.");
            Require(!model.Columns[2].ToggleCommand.CanExecute(null) && model.Columns[2].SelectionAction == "无可安排",
                "An entirely occupied account column must have no select-all action.");
            model.Rows[0].Choices[0].IsChecked = true;
            Require(!model.Rows[0].Choices[0].IsChecked && !model.ConfirmCommand.CanExecute(null),
                "Direct binding changes cannot check a restricted pair.");
            model.Columns[0].ToggleCommand.Execute(null);
            Require(model.Rows.Select(row => row.Choices[0].IsChecked).SequenceEqual([false, false, true]) &&
                    model.Columns[0].SelectionAction == "取消全选", "Account selection must skip active and uncertain pairs.");
            model.Columns[0].ToggleCommand.Execute(null);
            Require(!model.ConfirmCommand.CanExecute(null), "Cancelling select-all must clear the only newly selected pair.");
            model.Columns[0].ToggleCommand.Execute(null);
            model.Rows[0].Choices[1].IsChecked = true;
            model.ConfirmCommand.Execute(null);
            var confirmed = await closed;
            Require(confirmed is not null && confirmed.Targets.SequenceEqual([
                new PublicationTarget("one", "b", 1), new PublicationTarget("three", "a", 3)]),
                "Another account for the same work and the available pair must remain independently confirmable.");
        }
        finally
        {
            if (!closed.IsCompleted)
                dialog.Close();
        }
    }

    private static void Require(bool condition, string message)
    {
        if (!condition)
            throw new InvalidOperationException(message);
    }
}
