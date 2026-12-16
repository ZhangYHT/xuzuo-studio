using Avalonia;
using Avalonia.Automation;
using Avalonia.Controls;
using Avalonia.Headless;
using Avalonia.Input;
using Avalonia.Threading;
using Avalonia.VisualTree;
using Xuzuo.Desktop;

internal static class ImportGroupingChecks
{
    public static async Task VerifyAsync(MainWindow owner, Uri endpoint, string fixtureImage)
    {
        using var client = new WorkspaceClient(endpoint);
        string fixture = Path.GetDirectoryName(fixtureImage)!;
        var preview = await client.PreviewImportAsync([
            Upload(fixture, fixtureImage, "同目录", "01图文.png"),
            Upload(fixture, fixtureImage, "同目录", "02图文.png"),
            Upload(fixture, fixtureImage, "同目录", "03不导入.png"),
            Upload(fixture, fixtureImage, "另一个目录", "01图文.png")
        ], Guid.NewGuid().ToString("N"));

        Require(preview.Groups.Length == 4 && preview.Groups.All(group => group.FileIds.Length == 1),
            "Import must continue to default to one file per work.");
        var review = new ImportReviewViewModel(preview, client);
        var dialog = new ImportReviewWindow(review);
        var closed = dialog.ShowDialog<ImportResult?>(owner);
        try
        {
            Dispatcher.UIThread.RunJobs();
            var first = Row(review, "同目录", "01图文.png");
            var second = Row(review, "同目录", "02图文.png");
            var removed = Row(review, "同目录", "03不导入.png");
            var outside = Row(review, "另一个目录", "01图文.png");
            VerifyRename(dialog, review, first);
            removed.IsIncluded = false;
            var mode = dialog.GetVisualDescendants().OfType<CheckBox>()
                .Single(control => Equals(control.Content, "按目录合为图文"));
            Require(mode.IsVisible && mode.IsChecked == false, "The explicit directory mode must be visible and unchecked initially.");
            mode.IsChecked = true;
            Dispatcher.UIThread.RunJobs();
            Require(review.GroupImages && !removed.IsIncluded && review.Summary.Contains("生成 2 条作品"),
                "Directory grouping must retain the removal, while preserving separate files in other directories.");

            var undo = dialog.GetVisualDescendants().OfType<Button>().Single(button => Equals(button.Content, "撤销移除"));
            Require(undo.IsEnabled, "A removal must expose a direct undo action.");
            undo.Command!.Execute(null);
            Require(removed.IsIncluded && review.GroupImages, "Undo must restore the removed file without resetting grouping.");
            removed.IsIncluded = false;
            review.SelectedRow = first;
            Require(review.CanDropImage(first, second) && !review.CanDropImage(first, removed) && !review.CanDropImage(first, outside),
                "An image-order drop must stay within its kept physical group.");

            var down = dialog.GetVisualDescendants().OfType<Button>().Single(button => Equals(button.Content, "下移图片"));
            Dispatcher.UIThread.RunJobs();
            Require(down.IsEnabled, "A selected image in a group needs a keyboard-accessible order control.");
            down.Command!.Execute(null);
            Require(review.Rows.ToList().IndexOf(second) < review.Rows.ToList().IndexOf(first), "The order control must update the visible order.");
            review.MoveImage(first, second, after: false);
            review.MoveImage(second, first, after: false);

            await review.ConfirmCommand.ExecuteAsync(null);
            Require(!closed.IsCompleted && review.Message.Contains("选择保留的文案"),
                "Differing filenames must ask which caption the merged item keeps before saving.");
            review.SelectedCopy = review.CopyOptions.Single(option => option.Source == first);
            await review.ConfirmCommand.ExecuteAsync(null);
            Require(closed.IsCompleted && (await closed) is { Created: 2, Replaced: 0 }, review.Message);

            var works = await client.GetAsync<ImportedWorks>("/api/v2/works");
            var merged = works.Items.Single(work => work.CategoryPath?.SequenceEqual(first.Group.CategoryPath) == true);
            Require(merged.Body == first.Copy && merged.Title == first.Group.Title && merged.Assets is { Length: 2 } &&
                merged.Assets.Select(asset => asset.Name).SequenceEqual(new[] { second.Name, first.Name }),
                "The stored multi-image work must preserve exactly the two retained files, their arranged order, and the explicitly chosen copy.");
            Require(works.Items.Any(work => work.CategoryPath?.SequenceEqual(outside.Group.CategoryPath) == true && work.Assets?.Length == 1),
                "A same-named image in another directory must remain an independent work.");
        }
        finally
        {
            if (!closed.IsCompleted)
                review.CancelCommand.Execute(null);
        }
        await VerifyFolderMovesAsync(owner, client, fixture, fixtureImage);
    }

    private static async Task VerifyFolderMovesAsync(MainWindow owner, WorkspaceClient client, string fixture, string example)
    {
        const string rootName = "预览移动";
        const string targetName = "目标目录";
        var preview = await client.PreviewImportAsync([
            Upload(fixture, example, "来源目录", "01原稿.png", rootName),
            Upload(fixture, example, "来源目录", "02原稿.png", rootName),
            Upload(fixture, example, "来源目录", "03移除.png", rootName),
            Upload(fixture, example, targetName, "00目的地来源.png", rootName),
            Upload(fixture, example, "独立目录", "另一个作品.png", rootName)
        ], Guid.NewGuid().ToString("N"));
        var review = new ImportReviewViewModel(preview, client);
        var dialog = new ImportReviewWindow(review);
        var closed = dialog.ShowDialog<ImportResult?>(owner);
        try
        {
            var first = Row(review, "来源目录", "01原稿.png");
            var second = Row(review, "来源目录", "02原稿.png");
            var removed = Row(review, "来源目录", "03移除.png");
            var omittedTarget = Row(review, targetName, "00目的地来源.png");
            var solo = Row(review, "独立目录", "另一个作品.png");
            removed.IsIncluded = omittedTarget.IsIncluded = false;
            var root = review.FolderTree.Roots.Single();
            var category = root.Children.Single(node => node.Name == rootName);
            category.IsExpanded = true;
            var target = category.Children.Single(node => node.Name == targetName);
            review.SelectedRow = solo;
            Dispatcher.UIThread.RunJobs();
            var move = dialog.GetVisualDescendants().OfType<Button>().Single(button => Equals(button.Content, "移动到…"));
            var tree = dialog.FindControl<LibraryFoldersView>("PreviewFolders")!;
            var targetRow = tree.GetVisualDescendants().OfType<TreeViewItem>().Single(row => ReferenceEquals(row.DataContext, target));
            Require(move.IsEffectivelyVisible && move.IsEnabled && DragDrop.GetAllowDrop(targetRow),
                "The installed preview window needs both the Move button and the actual folder drop target.");
            Require(review.CanMoveDraft(solo, target) && !review.CanMoveDraft(removed, target) && !review.CanMoveDraft(solo, root),
                "Only retained drafts may move into a real category or Uncategorized.");
            HeadlessMouseDrag.Run(dialog, DragHandle(PreviewRow(solo)), DirectoryLabel(targetRow), whileOverTarget: () =>
                Require(targetRow.Classes.Contains("library-drop-target"), "The drag must reach the rendered preview folder."));
            Require(solo.Group.CategoryPath.SequenceEqual(target.Path) && review.FolderTree.Selected == target,
                "The single work must move to and reveal the selected destination.");

            review.FolderTree.Selected = root;
            review.GroupImages = true;
            Dispatcher.UIThread.RunJobs();
            HeadlessMouseDrag.Run(dialog, DragHandle(PreviewRow(second)), PreviewRow(first), targetHeight: 0.25);
            review.SelectedRow = first;
            review.SelectedCopy = review.CopyOptions.Single(option => option.Source == first);
            HeadlessMouseDrag.Run(dialog, DragHandle(PreviewRow(first)), DirectoryLabel(targetRow), whileOverTarget: () =>
                Require(targetRow.Classes.Contains("library-drop-target"), "The grouped draft must drag as one item."));
            Require(first.Group.CategoryPath.SequenceEqual(target.Path) && second.Group.CategoryPath.SequenceEqual(target.Path) &&
                removed.Group.CategoryPath.Last() == "来源目录" && !removed.IsIncluded && !omittedTarget.IsIncluded,
                "A multi-image move changes its retained draft only. Excluded sources keep their original state and location.");
            Require(review.SelectedCopy?.Source == first && review.Summary.Contains("生成 2 条作品"),
                "Moving a draft preserves its chosen copy and keeps different physical sources as separate works.");
            await review.ConfirmCommand.ExecuteAsync(null);
            Require(closed.IsCompleted && (await closed) is { Created: 2, Replaced: 0 }, review.Message);

            var works = await client.GetAsync<ImportedWorks>("/api/v2/works");
            var assigned = works.Items.Where(work => work.CategoryPath?.SequenceEqual(target.Path) == true).ToArray();
            var grouped = assigned.Single(work => work.Assets?.Length == 2);
            var single = assigned.Single(work => work.Assets?.Length == 1);
            Require(grouped.Body == first.Copy && grouped.Assets!.Select(asset => asset.Name).SequenceEqual([second.Name, first.Name]) &&
                grouped.Assets!.All(asset => asset.SourcePath?.Contains("来源目录", StringComparison.Ordinal) == true) &&
                single.Assets!.Single().SourcePath?.Contains("独立目录", StringComparison.Ordinal) == true,
                "Commit must persist the new category and ordered original source paths through the real service.");
            var followup = await client.PreviewImportAsync([
                Upload(fixture, example, targetName, "下一份新图.png", rootName)
            ], Guid.NewGuid().ToString("N"));
            Require(followup.Groups.Single().CategoryPath.SequenceEqual(target.Path),
                "Later files from the target source must use the same destination even when its initial file was excluded.");
            await client.WriteAsync<ActionResult>(HttpMethod.Post, $"/api/v2/imports/{followup.Id}/discard", new { });

            ListBoxItem PreviewRow(ImportReviewRow row) => dialog.GetVisualDescendants().OfType<ListBoxItem>()
                .Single(control => control.IsEffectivelyVisible && ReferenceEquals(control.Content, row));
            static Border DragHandle(ListBoxItem row) => row.GetVisualDescendants().OfType<Border>()
                .Single(control => row.Content is ImportReviewRow draft && AutomationProperties.GetName(control) == draft.DragHint);
            static TextBlock DirectoryLabel(TreeViewItem row) => row.GetVisualDescendants().OfType<TextBlock>()
                .Single(label => ReferenceEquals(row.DataContext, label.DataContext) &&
                    row.DataContext is LibraryFolderNode folder && label.Text == folder.Name);
        }
        finally
        {
            if (!closed.IsCompleted)
                review.CancelCommand.Execute(null);
        }
    }

    private static ImportReviewRow Row(ImportReviewViewModel review, string folder, string name) => review.Rows.Single(row =>
        row.Group.CategoryPath.LastOrDefault() == folder && row.Name == name);

    private static UploadFile Upload(string fixture, string example, string folder, string name, string root = "导入编排")
    {
        string directory = Path.Combine(fixture, root, folder);
        Directory.CreateDirectory(directory);
        string path = Path.Combine(directory, name);
        File.Copy(example, path);
        return new UploadFile(path, $"{root}/{folder}/{name}");
    }

    private static void Require(bool condition, string message)
    {
        if (!condition)
            throw new InvalidOperationException(message);
    }

    internal static int RunReviewChecks()
    {
        AppBuilder.Configure<App>()
            .UseSkia()
            .UseHeadless(new AvaloniaHeadlessPlatformOptions { UseHeadlessDrawing = false })
            .SetupWithoutStarting();
        using var deadline = new CancellationTokenSource(TimeSpan.FromSeconds(60));
        int exitCode = 1;
        Dispatcher.UIThread.Post(async () =>
        {
            Window? owner = null;
            ImportReviewWindow? dialog = null;
            try
            {
                string[] names = ["封面.png", "第二张.png", "长文件名示例-第三张.png", "第四张.png", "视频素材.mp4", "第六张.png"];
                var files = names.Select((name, index) => new ImportFile($"file-{index}", 0, $"素材/分类/{name}", null)).ToArray();
                var groups = files.Select((file, index) => new ImportGroup(
                    index == 0 ? "原标题" : $"原标题 {index + 1}",
                    index == 0 ? "第一段正文文案" : $"正文文案 {index + 1}",
                    index == 0 ? ["话题甲", "话题乙"] : [], index == 4 ? "video" : "image", [file.Id],
                    ["素材", "分类"], "卡点", file.SourcePath)).ToArray();
                using var client = new WorkspaceClient(new Uri("http://127.0.0.1:9"));
                var review = new ImportReviewViewModel(new ImportPreview("preview", groups, ["导入警告"], [], files), client);
                owner = new Window { Width = 1280, Height = 800 };
                dialog = new ImportReviewWindow(review);
                owner.Show();
                dialog.Show(owner);
                Dispatcher.UIThread.RunJobs();
                VerifyHeader(dialog);
                VerifyColumnLayout(dialog, 900);
                VerifyRename(dialog, review, review.Rows[0]);
                dialog.Width = 580;
                dialog.Height = 500;
                Dispatcher.UIThread.RunJobs();
                VerifyColumnLayout(dialog, 580);
                exitCode = 0;
                Console.WriteLine("import review header, proportioned columns and click-twice rename passed");
            }
            catch (Exception error)
            {
                Console.Error.WriteLine(error);
            }
            finally
            {
                dialog?.Close();
                owner?.Close();
                deadline.Cancel();
            }
        });
        Dispatcher.UIThread.MainLoop(deadline.Token);
        return exitCode;
    }

    private static void VerifyHeader(ImportReviewWindow dialog)
    {
        var labels = dialog.GetVisualDescendants().OfType<TextBlock>().Where(text => text.IsEffectivelyVisible)
            .Select(text => text.Text).ToHashSet();
        foreach (string label in new[] { "文件名", "标题", "文件夹", "话题", "文案", "类型" })
            Require(labels.Contains(label), $"The import list header must show the {label} column.");
    }

    private static void VerifyColumnLayout(ImportReviewWindow dialog, double width)
    {
        var list = dialog.FindControl<ListBox>("ImportRows") ?? throw new InvalidOperationException("The import list is missing.");
        Require(list.IsEffectivelyVisible && list.Bounds.Width > 200, $"The import list must keep a usable width at {width}.");
        foreach (var label in dialog.GetVisualDescendants().OfType<TextBlock>().Where(text => text.IsEffectivelyVisible &&
            text.Text is "文件名" or "标题" or "文件夹" or "话题" or "文案" or "类型"))
        {
            var start = label.TranslatePoint(default, dialog);
            var end = label.TranslatePoint(new Point(label.Bounds.Width, label.Bounds.Height), dialog);
            Require(start is { } left && end is { } right && left.X >= 0 && right.X <= dialog.Bounds.Width + 1 && label.Bounds.Width > 0,
                $"The {label.Text} column header must stay inside the {width}px preview window.");
        }
        var rows = list.GetVisualDescendants().OfType<ListBoxItem>()
            .Where(item => item.IsEffectivelyVisible && item.Content is ImportReviewRow).ToArray();
        Require(rows.Length > 0, "The import preview must render its rows.");
        foreach (var item in rows)
        {
            var row = (ImportReviewRow)item.Content!;
            var title = item.GetVisualDescendants().OfType<TextBlock>()
                .FirstOrDefault(text => text.IsEffectivelyVisible && text.Text == row.Title);
            var right = title?.TranslatePoint(new Point(title.Bounds.Width, 0), dialog);
            Require(title is not null && right is { } edge && edge.X <= dialog.Bounds.Width + 1,
                $"The import row must not overflow the {width}px preview window.");
        }
    }

    private static void VerifyRename(ImportReviewWindow dialog, ImportReviewViewModel review, ImportReviewRow row)
    {
        review.SelectedRow = null;
        Dispatcher.UIThread.RunJobs();
        var item = dialog.GetVisualDescendants().OfType<ListBoxItem>()
            .Single(control => control.IsEffectivelyVisible && ReferenceEquals(control.Content, row));
        Point RowPoint() => item.TranslatePoint(new Point(item.Bounds.Width * 0.3, item.Bounds.Height / 2), dialog)
            ?? throw new InvalidOperationException("The import row is not attached to the preview window.");

        Click(dialog, RowPoint());
        Dispatcher.UIThread.RunJobs();
        Require(ReferenceEquals(review.SelectedRow, row) && !row.IsEditing,
            "The first click must only select the import row.");

        Click(dialog, RowPoint());
        Dispatcher.UIThread.RunJobs();
        var editor = item.GetVisualDescendants().OfType<TextBox>().Single(control => control.Name == "TitleEditor");
        Require(row.IsEditing && editor.IsEffectivelyVisible && editor.IsFocused,
            "A second click on the selected row must open the inline title editor with focus.");

        editor.Text = "重命名后的标题";
        dialog.KeyPress(Key.Enter, RawInputModifiers.None, PhysicalKey.Enter, null);
        Dispatcher.UIThread.RunJobs();
        Require(!row.IsEditing && row.Title == "重命名后的标题" && row.Group.Title == "重命名后的标题",
            "Enter must commit the renamed title into the import group used by the commit request.");

        Click(dialog, RowPoint());
        Dispatcher.UIThread.RunJobs();
        Require(row.IsEditing, "The click-twice gesture must work again after a rename.");
        editor = item.GetVisualDescendants().OfType<TextBox>().Single(control => control.Name == "TitleEditor");
        editor.Text = "不应保存的标题";
        dialog.KeyPress(Key.Escape, RawInputModifiers.None, PhysicalKey.Escape, null);
        Dispatcher.UIThread.RunJobs();
        Require(!row.IsEditing && row.Title == "重命名后的标题" && row.Group.Title == "重命名后的标题",
            "Esc must cancel the inline rename and keep the committed title.");
    }

    private static void Click(Window window, Point point)
    {
        window.MouseDown(point, MouseButton.Left);
        window.MouseUp(point, MouseButton.Left);
    }

    private sealed record ImportedWorks(WorkItem[] Items);
}
