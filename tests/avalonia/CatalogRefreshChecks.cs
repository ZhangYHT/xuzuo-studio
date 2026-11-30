using Avalonia.Controls;
using Avalonia.Threading;
using Avalonia.VisualTree;
using Xuzuo.Desktop;

internal static class CatalogRefreshChecks
{
    internal static async Task VerifyAsync(Window window, ShellViewModel model, WorkspaceClient client)
    {
        const string prefix = "自动刷新验收";
        const string visibleFolder = "刷新验收目录甲", hiddenFolder = "刷新验收目录乙";
        var works = await client.GetAsync<ItemsResponse<WorkItem>>("/api/v2/works");
        string asset = works.Items.Where(work => work.Kind == "image").SelectMany(work => work.Assets ?? [])
            .First(item => item.Mime?.StartsWith("image/", StringComparison.Ordinal) == true).Id;
        var account = (await client.GetAsync<ItemsResponse<AccountItem>>("/api/v2/accounts")).Items[0];
        var first = await CreateWorkAsync("甲", visibleFolder);
        var second = await CreateWorkAsync("乙", hiddenFolder);
        var planned = await PlanAsync(first);

        await OpenAsync("works");
        var root = model.WorksFolderTree.Roots.Single();
        model.WorksFolderTree.Selected = root;
        model.ClearWorkSelectionCommand.Execute(null);
        model.Rows.Single(row => row.Id == second.Id).IsChecked = true;
        model.WorksFolderTree.Selected = root.Children.Single(folder => folder.Name == visibleFolder);
        model.Search = prefix;
        var held = model.Rows.Single();
        window.FindControl<ListBox>("WorksCatalogList")!.SelectedItem = held;
        Dispatcher.UIThread.RunJobs();
        Require(held.Locked && !model.CanEditWork && model.HasRelatedPlans,
            "Fixture must start with the selected work locked by its unpublished task.");
        await model.RefreshProgressAsync(CancellationToken.None);
        Require(ReferenceEquals(model.Rows.Single(), held), "An unchanged workspace cursor must not reload the catalog.");
        model.Changing = true;
        var receipt = await ReceiveAsync(planned.Id!);
        await model.RefreshProgressAsync(CancellationToken.None);
        Require(ReferenceEquals(model.Rows.Single(), held), "A passive catalog refresh must wait for the active editor or action.");
        model.Changing = false;
        await model.RefreshProgressAsync(CancellationToken.None);
        Dispatcher.UIThread.RunJobs();
        Require(model.Rows is [{ Locked: false } updated] && updated.Id == first.Id && updated.PublicationCount == "1 个账号 · 1 次" &&
                model.CanEditWork && !model.HasRelatedPlans,
            "The timer must make an accepted work editable and update its publication count without navigation.");
        Require(model.CurrentCatalogRow?.Id == first.Id && model.Search == prefix &&
                model.WorksFolderTree.Selected?.Name == visibleFolder && model.WorkSelection.Contains("1 条不在当前结果"),
            "Passive refresh must keep the visible highlight, search, folder and cross-folder check.");

        await OpenAsync("receipts");
        model.Search = prefix;
        var records = window.GetVisualDescendants().OfType<ListBox>().Single(list =>
            list.IsEffectivelyVisible && list.Classes.Contains("records"));
        records.SelectedItem = model.Rows.Single(row => row.Id == receipt.Id);
        await model.RefreshProgressAsync(CancellationToken.None);
        var subsequentPlan = await PlanAsync(second);
        var subsequent = await ReceiveAsync(subsequentPlan.Id!);
        await model.RefreshProgressAsync(CancellationToken.None);
        Dispatcher.UIThread.RunJobs();
        Require(model.Rows.Any(row => row.Id == subsequent.Id) && model.CurrentCatalogRow?.Id == receipt.Id && model.Search == prefix,
            "A new accepted receipt must appear while Records stays open without replacing the selected record or filter.");
        Console.WriteLine("Visible catalogs refresh on background acceptance without replacing filters, hidden picks, or highlighted rows.");

        Task<LibraryFolderChangeResult> CreateWorkAsync(string suffix, string folder) => client.WriteAsync<LibraryFolderChangeResult>(
            HttpMethod.Post, "/api/v2/works", new { Body = prefix + suffix, Kind = "image", AssetIds = new[] { asset },
                CategoryPath = new[] { folder }, IdempotencyKey = Key() });
        Task<LibraryFolderChangeResult> PlanAsync(LibraryFolderChangeResult work) => client.WriteAsync<LibraryFolderChangeResult>(
            HttpMethod.Post, "/api/v2/publication-plans", new { WorkId = work.Id, AccountId = account.Id,
                ExpectedRevision = work.Revision, IdempotencyKey = Key() });
        Task<LibraryFolderChangeResult> ReceiveAsync(string plan) => client.WriteAsync<LibraryFolderChangeResult>(
            HttpMethod.Post, "/api/v2/receipts", new { TaskId = plan, SubmittedAt = "2024-01-15T12:00:00+08:00", IdempotencyKey = Key() });
        async Task OpenAsync(string page)
        {
            model.SelectedPage = model.Navigation.Single(item => item.Id == page);
            await model.NavigationLoad;
            Dispatcher.UIThread.RunJobs();
        }
    }

    private static string Key() => Guid.NewGuid().ToString("N");

    private static void Require(bool condition, string message)
    {
        if (!condition)
            throw new InvalidOperationException(message);
    }
}
