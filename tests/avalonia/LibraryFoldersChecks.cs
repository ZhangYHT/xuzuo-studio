using Avalonia;
using Avalonia.Controls;
using Avalonia.Threading;
using Avalonia.VisualTree;
using Xuzuo.Desktop;

internal static class LibraryFoldersChecks
{
    internal static void Verify()
    {
        LibraryFolderItem[] items =
        [
            new("folder-root", null, "来稿", 1),
            new("folder-nested", "folder-root", "已选", 1),
            new("folder-empty", null, "空文件夹", 2)
        ];
        using var client = new WorkspaceClient(new Uri("http://127.0.0.1:1"));
        var works = new LibraryFoldersViewModel(client: client);
        works.LoadWorks(items, 5);
        var root = works.Roots.Single();
        Require(root.Name == "全部作品" && root.IsExpanded, "Works begin with an expanded root.");
        Require(root.Children.Select(node => node.Name).SequenceEqual(["未分类", "来稿", "空文件夹"]),
            "Empty folders, Uncategorized and display order must remain available.");
        var counted = new LibraryFoldersViewModel();
        counted.LoadWorks(items, 5, new Dictionary<string, int>
        {
            ["all"] = 4, ["unfiled"] = 1, ["work:folder-root"] = 2,
            ["work:folder-nested"] = 1, ["work:folder-empty"] = 0
        });
        var countedRoot = counted.Roots.Single();
        Require(countedRoot.Count == 4 && countedRoot.Children.Single(node => node.Name == "来稿").Count == 3 &&
                countedRoot.Children.Single(node => node.Name == "空文件夹").Count == 0,
            "Directory counts must roll up descendants and keep empty branches explicit.");
        works.Filter = "空文件夹";
        Require(works.Roots.Single().Children.Single(node => node.Name == "空文件夹").IsVisible &&
                !works.Roots.Single().Children.Single(node => node.Name == "来稿").IsVisible,
            "Directory search must keep matching branches and hide unrelated ones.");
        works.Filter = "";
        Require(works.Roots.Single().Children.All(node => node.IsVisible),
            "Clearing directory search must restore all branches.");
        works.Selected = root;
        works.ClickNode(root.Children[1], toggle: true, range: false);
        Require(works.SelectedNodes.Length == 1 && works.SelectedNodes[0].Name == "来稿",
            "Checking a folder from the root must not count the virtual root as a selected folder.");
        works.Selected = root.Children[1];
        works.Selected.IsExpanded = true;
        Require(works.Includes("folder-nested", ["过时路径"]), "Descendants match by the stable folder ID.");
        works.IncludeDescendants = false;
        Require(!works.Includes("folder-nested", ["来稿", "已选"]) && works.Includes("folder-root", ["来稿"]),
            "Direct-only filtering must keep the branch's own rows.");
        works.LoadWorks([items[0] with { Name = "已改名" }, items[1], items[2]], 6);
        Require(works.Selected is { Name: "已改名", FolderId: "folder-root", IsExpanded: true } && works.Revision == 6,
            "Folder selection and expansion must survive a rename and catalog reload.");
        works.LoadWorks([items[2]], 7);
        Require(works.Selected?.Name == "全部作品", "Removing a selected root branch returns to All Works.");

        var records = new LibraryFoldersViewModel(historical: true);
        records.LoadReceipts([["旧目录", "一组"], ["旧目录", "另一组"], [], null]);
        var history = records.Roots.Single();
        records.Selected = history.Children.Single(node => node.Name == "旧目录");
        records.LoadReceipts([["旧目录", "另一组"], ["新增路径"], []]);
        Require(history.Name == "全部记录" && records.Selected?.Name == "旧目录" && !records.CanManage,
            "A historic path survives refresh and does not offer live folder actions.");
        Require(records.Includes(null, ["旧目录", "另一组"]) && !records.Includes(null, ["旧目录 1"]) &&
                !records.Includes(null, []), "Historic path filtering must match components, not raw prefixes.");
        records.Selected = records.Roots.Single().Children.Single(node => node.Name == "未分类");
        Require(records.Includes(null, null) && !records.Includes(null, ["旧目录"]), "Uncategorized shows only records without a path.");

        var view = new LibraryFoldersView { DataContext = works };
        var shell = new Window { Content = view, Width = 420, Height = 380 };
        shell.Show();
        try
        {
            Dispatcher.UIThread.RunJobs();
            var tree = view.GetVisualDescendants().OfType<TreeView>().Single();
            Require(tree.IsEffectivelyVisible && Equals(tree.SelectedItem, works.Selected),
                "The native tree must reflect its folder selection.");
            works.ToggleVisibilityCommand.Execute(null);
            Dispatcher.UIThread.RunJobs();
            Require(!tree.IsEffectivelyVisible, "The folder panel can be hidden without losing its selection.");
            VerifyNaturalOrder(view);
        }
        finally
        {
            shell.Close();
        }

        var many = new LibraryFoldersViewModel(client: client);
        var manyItems = Enumerable.Range(1, 40)
            .Select(index => new LibraryFolderItem($"folder-{index:00}", null, $"文件夹 {index:00}", index)).ToArray();
        many.LoadWorks(manyItems, 3);
        var firstFolder = many.Roots.Single().Children.Single(node => node.Name == "文件夹 01");
        var secondFolder = many.Roots.Single().Children.Single(node => node.Name == "文件夹 02");
        many.ClickNode(firstFolder, toggle: true, range: false);
        many.ClickNode(secondFolder, toggle: true, range: false);
        Require(many.SelectedNodes.Length == 2, "Checking two folders must select both.");
        many.LoadWorks(manyItems, 3);
        Require(many.SelectedNodes.Length == 2 &&
                many.SelectedNodes.Any(node => node.Name == "文件夹 01") &&
                many.SelectedNodes.Any(node => node.Name == "文件夹 02"),
            "A catalog refresh with the same folder snapshot must keep checked folders.");
        many.Selected = many.Roots.Single().Children.Single(node => node.Name == "文件夹 01");
        var scrollView = new LibraryFoldersView { DataContext = many };
        var scrollShell = new Window { Content = scrollView, Width = 360, Height = 420 };
        scrollShell.Show();
        try
        {
            Dispatcher.UIThread.RunJobs();
            var scrollTree = scrollView.GetVisualDescendants().OfType<TreeView>().Single();
            var scroller = scrollTree.GetVisualDescendants().OfType<ScrollViewer>().First();
            scroller.Offset = new Vector(0, 240);
            Dispatcher.UIThread.RunJobs();
            Require(Equals(scrollTree.SelectedItem, many.Selected),
                "Scrolling the folder tree must not clear the selected folder.");
        }
        finally
        {
            scrollShell.Close();
        }
    }

    private static void VerifyNaturalOrder(LibraryFoldersView view)
    {
        string[][] paths =
        [
            ["批次10"], ["批次2", "分组10"], ["批次02"], ["批次1"],
            ["批次2", "分组2"], ["批次2", "分组02"], ["批次2", "分组1"]
        ];
        string[] top = ["未分类", "批次1", "批次02", "批次2", "批次10"];
        string[] nested = ["分组1", "分组02", "分组2", "分组10"];
        using var shell = new ShellViewModel(null);
        foreach (var folders in new[] { shell.ReceiptFolderTree, shell.QueueFolderTree })
        {
            folders.ShowFolders = true;
            folders.LoadReceipts(paths);
            view.DataContext = folders;
            var branch = folders.Roots.Single().Children.Single(node => node.Name == "批次2");
            branch.IsExpanded = true;
            Dispatcher.UIThread.RunJobs();
            var tree = view.GetVisualDescendants().OfType<TreeView>().Single();
            CheckBoundOrder();
            var chosen = branch.Children.Single(node => node.Name == "分组02");
            tree.SelectedItem = chosen;
            Dispatcher.UIThread.RunJobs();
            Require(ReferenceEquals(folders.Selected, chosen), "The bound tree must select the exact leading-zero path.");
            string selectedKey = chosen.Key;

            folders.LoadReceipts(paths.Reverse());
            Dispatcher.UIThread.RunJobs();
            CheckBoundOrder();
            Require(tree.SelectedItem is LibraryFolderNode selected && selected.Key == selectedKey &&
                    selected.Path.SequenceEqual(["批次2", "分组02"]) && ReferenceEquals(selected, folders.Selected) &&
                    !ReferenceEquals(selected, chosen),
                "A reordered reload must preserve the exact selected path while replacing the node instances.");

            void CheckBoundOrder()
            {
                var currentRoot = tree.Items.Cast<LibraryFolderNode>().Single();
                var renderedRoot = tree.GetVisualDescendants().OfType<TreeViewItem>()
                    .Single(item => ReferenceEquals(item.DataContext, currentRoot));
                Require(renderedRoot.Items.Cast<LibraryFolderNode>().Select(node => node.Name).SequenceEqual(top),
                    "Receipt and queue directory roots must use numeric order with deterministic leading-zero ties.");
                var currentBranch = folders.Roots.Single().Children.Single(node => node.Name == "批次2");
                var renderedBranch = tree.GetVisualDescendants().OfType<TreeViewItem>()
                    .Single(item => ReferenceEquals(item.DataContext, currentBranch));
                Require(renderedBranch.Items.Cast<LibraryFolderNode>().Select(node => node.Name).SequenceEqual(nested),
                    "The real bound child tree must apply natural numeric order at every depth.");
                Require(folders.Roots.Single().Children.Single(node => node.Name == "批次02").Key != currentBranch.Key,
                    "Natural sort must not merge paths whose names compare as the same number.");
            }
        }

        LibraryFolderItem[] works =
        [
            new("manual-ten", null, "手工10", 0), new("manual-two", null, "手工2", 1),
            new("fallback-ten", null, "批次10", 5), new("fallback-two", null, "批次2", 5),
            new("fallback-zero-two", null, "批次02", 5), new("fallback-one", null, "批次1", 5)
        ];
        shell.WorksFolderTree.LoadWorks(works, 7);
        view.DataContext = shell.WorksFolderTree;
        Dispatcher.UIThread.RunJobs();
        var workTree = view.GetVisualDescendants().OfType<TreeView>().Single();
        Require(WorkNames().SequenceEqual(["未分类", "手工10", "手工2", "批次1", "批次02", "批次2", "批次10"]),
            "Explicit library positions must take precedence; equal positions must share the natural name comparer.");
        shell.WorksFolderTree.LoadWorks(works.Reverse().Select(folder => folder.Id == "manual-two" ? folder with { Position = -1 } : folder), 8);
        Dispatcher.UIThread.RunJobs();
        Require(WorkNames().SequenceEqual(["未分类", "手工2", "手工10", "批次1", "批次02", "批次2", "批次10"]),
            "A saved manual reorder must remain authoritative after a reversed-input catalog reload.");
        Console.WriteLine("Bound receipt and queue trees sort 1/2/10 naturally, retain leading-zero paths and selection, and preserve explicit library positions.");

        string[] WorkNames() => workTree.Items.Cast<LibraryFolderNode>().Single().Children.Select(node => node.Name).ToArray();
    }

    private static void Require(bool condition, string message)
    {
        if (!condition)
            throw new InvalidOperationException(message);
    }
}
