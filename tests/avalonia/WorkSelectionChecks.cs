using Avalonia.Controls;
using Avalonia.Threading;
using Avalonia.VisualTree;
using CommunityToolkit.Mvvm.Input;
using Xuzuo.Desktop;

internal static class WorkSelectionChecks
{
    internal static async Task VerifyAsync(Window window, ShellViewModel model, WorkspaceClient client)
    {
        const string hiddenName = "已勾选的目录甲稿件", hiddenFolder = "回收验收目录甲";
        const string visibleName = "当前点亮的目录乙稿件", visibleFolder = "回收验收目录乙";
        var works = await client.GetAsync<ItemsResponse<WorkItem>>("/api/v2/works");
        string asset = works.Items.Where(work => work.Kind == "image").SelectMany(work => work.Assets ?? [])
            .First(item => item.Mime?.StartsWith("image/", StringComparison.Ordinal) == true).Id;
        var hidden = await CreateAsync(hiddenName, hiddenFolder);
        var visible = await CreateAsync(visibleName, visibleFolder);
        model.NavigateCommand.Execute("works");
        await model.NavigationLoad;
        var root = model.WorksFolderTree.Roots.Single();
        model.WorksFolderTree.Selected = root;
        model.ClearWorkSelectionCommand.Execute(null);
        model.Rows.Single(row => row.Id == hidden.Id).IsChecked = true;
        model.Search = visibleName;
        CheckHiddenScope();
        model.Search = "";
        model.WorksFolderTree.Selected = root.Children.Single(folder => folder.Name == visibleFolder);
        model.CurrentCatalogRow = model.Rows.Single(row => row.Id == visible.Id);
        CheckHiddenScope();

        var previousConfirm = model.ConfirmAction;
        try
        {
            model.ConfirmAction = (title, body, _) =>
            {
                Require(title == "回收所选作品" && body.Contains(hiddenName) && body.Contains(hiddenFolder) &&
                        body.Contains("1 条不在当前筛选结果") && !body.Contains(visibleName),
                    "The confirmation must identify the hidden checked work and its directory, not the visible highlight.");
                return Task.FromResult(true);
            };
            await ClickRecycleAsync("回收所选 1 条");
            var library = await client.GetAsync<ItemsResponse<WorkItem>>("/api/v2/works");
            Require(library.Items.All(work => work.Id != hidden.Id) && library.Items.Any(work => work.Id == visible.Id),
                "Only the hidden work should have left the catalog.");
            var trash = await client.GetAsync<ItemsResponse<TrashItem>>("/api/v4/trash");
            Require(trash.Items.Any(item => item.Id == hidden.Id && item.Resource == "works") &&
                    trash.Items.All(item => item.Id != visible.Id), "The recycle bin must contain exactly the affected work from this selection.");
            Require(model.ActionMessage == "已回收 1 条作品。" && model.CurrentCatalogRow?.Id == visible.Id,
                $"The visible highlight must survive recycling the hidden check (message: {model.ActionMessage}, current: {model.CurrentCatalogRow?.Name ?? "<none>"}).");

            model.CurrentCatalogRow = model.Rows.Single(row => row.Id == visible.Id);
            model.ConfirmAction = (title, body, _) =>
            {
                Require(title == "回收本条作品" && body.Contains(visibleName) && body.Contains(visibleFolder) &&
                        !body.Contains("不在当前筛选结果"), "The un-checked single row must name its own work and directory.");
                return Task.FromResult(false);
            };
            await ClickRecycleAsync("回收本条");
            Require(model.Rows.Any(row => row.Id == visible.Id), "Cancel must leave the highlighted work untouched.");
        }
        finally { model.ConfirmAction = previousConfirm; }

        Task<LibraryFolderChangeResult> CreateAsync(string name, string folder) => client.WriteAsync<LibraryFolderChangeResult>(
            HttpMethod.Post, "/api/v2/works", new
            {
                Body = name, Kind = "image", AssetIds = new[] { asset }, CategoryPath = new[] { folder },
                IdempotencyKey = Guid.NewGuid().ToString("N")
            });

        void CheckHiddenScope()
        {
            Dispatcher.UIThread.RunJobs();
            var selection = window.GetVisualDescendants().OfType<TextBlock>().SingleOrDefault(item => item.IsEffectivelyVisible &&
                item.Text == "已勾选 1 条（1 条不在当前结果）");
            Require(selection is not null && model.Rows.Single().Id == visible.Id,
                "Both search and directory changes must count the hidden check in the actual footer.");
        }

        Task ClickRecycleAsync(string caption)
        {
            Dispatcher.UIThread.RunJobs();
            var button = window.GetVisualDescendants().OfType<Button>().Single(item => item.IsEffectivelyVisible &&
                Equals(item.Content, caption) && ReferenceEquals(item.Command, model.RecycleWorksCommand));
            return ((IAsyncRelayCommand)button.Command!).ExecuteAsync(null);
        }
    }

    private static void Require(bool condition, string message)
    {
        if (!condition)
            throw new InvalidOperationException(message);
    }
}
