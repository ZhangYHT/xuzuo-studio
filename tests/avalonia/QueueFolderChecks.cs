using Avalonia.Controls;
using Avalonia.Threading;
using Avalonia.VisualTree;
using CommunityToolkit.Mvvm.Input;
using Xuzuo.Desktop;

internal static class QueueFolderChecks
{
    internal static async Task VerifyAsync(Window window, ShellViewModel shell, WorkspaceClient client)
    {
        var works = await client.GetAsync<ItemsResponse<WorkItem>>("/api/v2/works");
        string asset = works.Items.Where(work => work.Kind == "image").SelectMany(work => work.Assets ?? [])
            .First(item => item.Mime?.StartsWith("image/", StringComparison.Ordinal) == true).Id;
        var accounts = await client.GetAsync<ItemsResponse<AccountItem>>("/api/v2/accounts");
        string account = accounts.Items.First(item => item.Status == "active").Id;
        string parent = "队列目录验收";
        var outside = await CreateAsync("目录外验收", ["其他队列目录"]);
        var direct = await CreateAsync("目录直属稿", [parent]);
        var nested = await CreateAsync("目录子稿", [parent, "子目录"]);
        var cancelled = await CreateAsync("目录取消稿", [parent]);
        var unfiled = await CreateAsync("队列未分类", []);
        await client.WriteAsync<ActionResult>(HttpMethod.Post, $"/api/v2/publication-plans/{cancelled.Id}/cancel",
            new { ExpectedRevision = 1 });

        shell.SelectedPage = shell.Navigation.Single(page => page.Id == "home");
        await shell.NavigationLoad;
        await shell.SeeProcessingPublicationsCommand.ExecuteAsync(null);
        shell.ClearQueueChecksCommand.Execute(null);
        shell.QueueRows.Single(row => row.Item.Id == outside.Id).IsChecked = true;
        Require(!shell.QueueFolderTree.ShowFolders, "Queue directory pane must initially be collapsed.");
        Dispatcher.UIThread.RunJobs();
        var toggle = window.GetVisualDescendants().OfType<Button>().Single(button => button.IsEffectivelyVisible &&
            ReferenceEquals(button.Command, shell.QueueFolderTree.ToggleVisibilityCommand));
        toggle.Command!.Execute(null);
        var root = shell.QueueFolderTree.Roots.Single();
        shell.QueueFolderTree.Selected = root.Children.Single(folder => folder.Name == parent);
        await shell.QueueFilterLoad;
        shell.SelectedQueueAccount = shell.QueueAccountOptions.Single(option => option.Id == account);
        await shell.QueueFilterLoad;
        shell.SelectedQueueState = shell.QueueStateOptions.Single(option => option.Id == "awaiting_start");
        await shell.QueueFilterLoad;
        Require(Ids().SetEquals([direct.Id, nested.Id]), "The visible directory must intersect account and state and include nested matches.");

        shell.QueueFolderTree.IncludeDescendants = false;
        await shell.QueueFilterLoad;
        Require(Ids().SetEquals([direct.Id]), "An exact directory must exclude descendant rows.");
        shell.QueueFolderTree.IncludeDescendants = true;
        await shell.QueueFilterLoad;
        Dispatcher.UIThread.RunJobs();
        var check = window.GetVisualDescendants().OfType<Button>().Single(button => button.IsEffectivelyVisible &&
            Equals(button.Content, "勾选当前目录"));
        Require(check.IsEnabled, "The visible directory action must be available with matching results.");
        await ((IAsyncRelayCommand)check.Command!).ExecuteAsync(null);
        Require(shell.QueueRows.All(row => row.IsChecked) && shell.QueueSelectionLabel.Contains("已勾选 3 条") &&
                shell.QueueSelectionLabel.Contains("1 条在其他页或筛选外"),
            "Adding directory matches must preserve the existing hidden check and exclude the cancelled row.");

        shell.QueueFolderTree.Selected = shell.QueueFolderTree.Roots.Single().Children.Single(folder => folder.Name == "未分类");
        await shell.QueueFilterLoad;
        Require(Ids().Contains(unfiled.Id) && !Ids().Overlaps([direct.Id, nested.Id, outside.Id]),
            "未分类 must be an explicit leaf and must not show named directories.");
        shell.QueueFolderTree.Selected = shell.QueueFolderTree.Roots.Single();
        await shell.QueueFilterLoad;
        Require(shell.QueueRows.Where(row => row.IsChecked).Select(row => row.Item.Id).ToHashSet()
                .SetEquals([outside.Id, direct.Id, nested.Id]), "Changing folder must never rewrite the prior check scope.");
        shell.ClearQueueChecksCommand.Execute(null);
        shell.QueueRows.Single(row => row.Item.Id == outside.Id).IsChecked = true;
        shell.QueueFolderTree.Selected = shell.QueueFolderTree.Roots.Single().Children.Single(folder => folder.Name == parent);
        await shell.QueueFilterLoad;
        Require(!Ids().Contains(outside.Id) && shell.CanContinueCheckedQueue, "The hidden task starts as runnable.");
        await client.WriteAsync<ActionResult>(HttpMethod.Post, $"/api/v2/publication-plans/{outside.Id}/cancel",
            new { ExpectedRevision = 1 });
        await shell.LoadAsync();
        Require(shell.HasQueueChecks && !shell.CanContinueCheckedQueue, "A hidden cancellation must update batch eligibility.");
        await shell.RemoveQueueCommand.ExecuteAsync(null);
        Require(!shell.HasQueueChecks && shell.ActionMessage.Contains("已移出 1"), "Hidden removal must use the refreshed revision.");

        HashSet<string> Ids() => shell.QueueRows.Select(row => row.Item.Id).ToHashSet();

        async Task<FixtureEntry> CreateAsync(string title, string[] path)
        {
            var work = await client.WriteAsync<FixtureEntry>(HttpMethod.Post, "/api/v2/works", new
            {
                Body = title, Kind = "image", CategoryPath = path, AssetIds = new[] { asset }, IdempotencyKey = Guid.NewGuid().ToString("N")
            });
            return await client.WriteAsync<FixtureEntry>(HttpMethod.Post, "/api/v2/publication-plans", new
            {
                WorkId = work.Id, ExpectedRevision = work.Revision, AccountId = account, IdempotencyKey = Guid.NewGuid().ToString("N")
            });
        }
    }

    private static void Require(bool condition, string message)
    {
        if (!condition)
            throw new InvalidOperationException(message);
    }

    private sealed record FixtureEntry(string Id, int Revision);
}
