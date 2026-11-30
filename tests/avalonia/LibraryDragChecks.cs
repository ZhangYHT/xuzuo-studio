using Avalonia;
using Avalonia.Automation;
using Avalonia.Controls;
using Avalonia.Input;
using Avalonia.Interactivity;
using Avalonia.Threading;
using Avalonia.VisualTree;
using Xuzuo.Desktop;

internal static class LibraryDragChecks
{
    private sealed record NewWork(string Id);

    internal static async Task VerifyAsync(MainWindow window, ShellViewModel model, Uri endpoint)
    {
        using var http = new WorkspaceClient(endpoint);
        var sourceId = await CreateFolderAsync("拖放验收来源");
        var childId = await CreateFolderAsync("拖放验收子目录", sourceId);
        var targetId = await CreateFolderAsync("拖放验收目标");
        var first = await CreateWorkAsync("拖放验收一", sourceId);
        var second = await CreateWorkAsync("拖放验收二", sourceId);
        var single = await CreateWorkAsync("拖放验收单行", sourceId);
        var hidden = await CreateWorkAsync("拖放验收隐藏项", childId);

        window.Width = 1140;
        window.Height = 860;
        if (model.IsWorks)
            await model.LoadAsync();
        else
        {
            model.NavigateCommand.Execute("works");
            await model.NavigationLoad;
        }
        model.WorksFolderTree.ShowFolders = true;
        model.WorksFolderTree.Selected = model.WorksFolderTree.Roots.Single();
        model.Rows.Single(row => row.Id == hidden).IsChecked = true;
        var source = FindFolder(sourceId);
        model.WorksFolderTree.Selected = source;
        model.WorksFolderTree.IncludeDescendants = false;
        source.IsExpanded = true;
        model.Rows.Single(row => row.Id == first).IsChecked = true;
        model.Rows.Single(row => row.Id == second).IsChecked = true;
        Dispatcher.UIThread.RunJobs();

        var list = window.FindControl<ListBox>("WorksCatalogList")!;
        var rowControl = list.GetVisualDescendants().OfType<ListBoxItem>()
            .Single(item => item.DataContext is CatalogRow row && row.Id == first);
        var row = (CatalogRow)rowControl.DataContext!;
        var selected = model.BeginLibraryDrag(row)!;
        Require(selected.Works.Select(work => work.Id).ToHashSet().SetEquals([first, second]),
            "A checked visible row drags only visible checks. Hidden checked work must stay put.");
        var one = model.BeginLibraryDrag(model.Rows.Single(item => item.Id == single))!;
        Require(one.Works.Single().Id == single, "Dragging an unchecked row must not move the checked rows.");

        var targetRow = window.FindControl<LibraryFoldersView>("CatalogFolders")!.GetVisualDescendants().OfType<TreeViewItem>()
            .Single(item => item.DataContext is LibraryFolderNode folder && folder.FolderId == targetId);
        var target = (LibraryFolderNode)targetRow.DataContext!;
        Require(DragDrop.GetAllowDrop(targetRow), "The real folder row must be enabled for native drop hit testing.");
        var stray = new DataTransfer();
        stray.Add(DataTransferItem.Create(DataFormat.CreateStringApplicationFormat("xuzuo.work-library.drag"), "unmatched"));
        var externalDrop = new DragEventArgs(DragDrop.DropEvent, stray, targetRow, new Point(), KeyModifiers.None);
        targetRow.RaiseEvent(externalDrop);
        Require(externalDrop.DragEffects == DragDropEffects.None && (await FoldersAsync()).Revision == selected.Revision,
            "A drop without an active matching gesture must be ignored.");
        Require(!model.CanDropLibraryItems(selected, source), "Dropping into the existing folder must not change work order.");
        var handle = rowControl.GetVisualDescendants().OfType<Control>()
            .Single(item => AutomationProperties.GetName(item) == "拖动作品到文件夹");
        targetRow.BringIntoView();
        rowControl.BringIntoView();
        Dispatcher.UIThread.RunJobs();
        var dragTrace = new List<string>();
        EventHandler<PointerPressedEventArgs> recordPress = (_, args) => dragTrace.Add($"press:{args.Source}");
        EventHandler<PointerEventArgs> recordMove = (_, args) => dragTrace.Add($"move:{args.Source}");
        EventHandler<DragEventArgs> recordEnter = (_, args) => dragTrace.Add($"enter:{args.Source}");
        window.AddHandler(InputElement.PointerPressedEvent, recordPress, RoutingStrategies.Tunnel, true);
        window.AddHandler(InputElement.PointerMovedEvent, recordMove, RoutingStrategies.Tunnel, true);
        window.AddHandler(DragDrop.DragEnterEvent, recordEnter, RoutingStrategies.Bubble, true);
        HeadlessMouseDrag.Run(window, handle, FolderLabel(targetRow), whileOverTarget: () =>
            Require(targetRow.Classes.Contains("library-drop-target"), $"The held pointer must highlight the target directory. {string.Join(", ", dragTrace)}"));
        window.RemoveHandler(InputElement.PointerPressedEvent, recordPress);
        window.RemoveHandler(InputElement.PointerMovedEvent, recordMove);
        window.RemoveHandler(DragDrop.DragEnterEvent, recordEnter);
        await WaitForPublishedFolderRevisionAsync(selected.Revision);
        var locations = (await http.GetAsync<ItemsResponse<WorkItem>>("/api/v2/works")).Items.ToDictionary(work => work.Id, work => work.FolderId);
        Require(locations[first] == targetId && locations[second] == targetId && locations[single] == sourceId && locations[hidden] == childId,
            "The persistent move must use the exact bound identities without touching hidden or unchecked works.");

        var movedBranch = model.BeginLibraryDrag(FindFolder(sourceId))!;
        var nowTarget = FindFolder(targetId);
        Require(!model.CanDropLibraryItems(selected, nowTarget), "A drag captured before a successful move must be stale.");
        Require(!model.CanDropLibraryItems(movedBranch, FindFolder(sourceId)) &&
            !model.CanDropLibraryItems(movedBranch, FindFolder(childId)), "A folder cannot be dropped on itself or its descendants.");
        await model.DropLibraryItemsAsync(movedBranch, FindFolder(childId));
        Require((await FoldersAsync()).Revision == movedBranch.Revision, "An invalid folder drop must not mutate the library.");
        var sourceRow = FolderRow(sourceId);
        var destinationRow = FolderRow(targetId);
        destinationRow.BringIntoView();
        Dispatcher.UIThread.RunJobs();
        HeadlessMouseDrag.Run(window, FolderLabel(sourceRow), FolderLabel(destinationRow), whileOverTarget: () =>
            Require(destinationRow.Classes.Contains("library-drop-target"), "The directory drag must reach the real target row."));
        await WaitForPublishedFolderRevisionAsync(movedBranch.Revision);
        var persisted = await FoldersAsync();
        Require(persisted.Items.Single(folder => folder.Id == sourceId).ParentId == targetId &&
            persisted.Items.Single(folder => folder.Id == childId).ParentId == sourceId,
            "A persistent folder move must keep the entire subtree intact.");

        LibraryFolderNode FindFolder(string id) => Tree(model.WorksFolderTree.Roots.Single()).Single(node => node.FolderId == id);
        TreeViewItem FolderRow(string id) => window.FindControl<LibraryFoldersView>("CatalogFolders")!
            .GetVisualDescendants().OfType<TreeViewItem>()
            .Single(item => item.DataContext is LibraryFolderNode folder && folder.FolderId == id);
        static TextBlock FolderLabel(TreeViewItem row) => row.GetVisualDescendants().OfType<TextBlock>()
            .Single(label => ReferenceEquals(row.DataContext, label.DataContext) && row.DataContext is LibraryFolderNode folder &&
                label.Text == folder.Name);
        Task<LibraryFolderSnapshot> FoldersAsync() => http.GetAsync<LibraryFolderSnapshot>("/api/v2/library-folders");

        async Task WaitForPublishedFolderRevisionAsync(int before)
        {
            using var wait = new CancellationTokenSource(TimeSpan.FromSeconds(4));
            while (model.Changing || model.WorksFolderTree.Revision == before)
                await Task.Delay(20, wait.Token);
            Dispatcher.UIThread.RunJobs();
        }

        async Task<string> CreateFolderAsync(string name, string? parentId = null)
        {
            var result = await http.WriteAsync<LibraryFolderChangeResult>(HttpMethod.Post, "/api/v2/library/organize", new
            {
                Operation = "create_folder", ParentId = parentId, Name = name, ExpectedRevision = (await FoldersAsync()).Revision,
                IdempotencyKey = Guid.NewGuid().ToString("N")
            });
            return result.Id!;
        }

        async Task<string> CreateWorkAsync(string body, string folderId)
        {
            return (await http.WriteAsync<NewWork>(HttpMethod.Post, "/api/v2/works", new
            {
                Body = body, Kind = "image", FolderId = folderId, IdempotencyKey = Guid.NewGuid().ToString("N")
            })).Id;
        }
    }

    private static IEnumerable<LibraryFolderNode> Tree(LibraryFolderNode node)
    {
        yield return node;
        foreach (var child in node.Children.SelectMany(Tree))
            yield return child;
    }

    private static void Require(bool accepted, string message)
    {
        if (!accepted)
            throw new InvalidOperationException(message);
    }
}