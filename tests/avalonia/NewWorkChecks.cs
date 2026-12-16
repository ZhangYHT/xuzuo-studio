using Avalonia.Automation;
using Avalonia.Controls;
using Avalonia.Threading;
using Avalonia.VisualTree;
using CommunityToolkit.Mvvm.Input;
using Xuzuo.Desktop;

internal static class NewWorkChecks
{
    public static async Task VerifyAsync(MainWindow owner, ShellViewModel model, Uri endpoint, string fixtureImage)
    {
        using var client = new WorkspaceClient(endpoint);
        var initial = await CreateFolderAsync("新建验收默认目录");
        var alternate = await CreateFolderAsync("新建验收改选目录");
        model.NavigateCommand.Execute("works");
        await model.NavigationLoad;
        model.WorksFolderTree.Selected = model.WorksFolderTree.Roots.Single().Children.Single(folder => folder.FolderId == initial);
        Dispatcher.UIThread.RunJobs();

        var button = owner.GetVisualDescendants().OfType<Button>().Single(control => control.IsEffectivelyVisible && Equals(control.Content, "新建作品"));
        Require(button.IsEffectivelyVisible && button.IsEnabled, "The work library must expose the New Work action directly.");
        var create = (IAsyncRelayCommand)button.Command!;
        var picker = model.PickImportFiles;
        var showReview = model.ShowImportReview;
        try
        {
            var first = CopyInput(fixtureImage, "新建来源甲", "第一页.data");
            var second = CopyInput(fixtureImage, "新建来源乙", "第二张.png");
            UseSelection([first, second]);
            model.ShowImportReview = review => VerifyDialogAsync(review, async (dialog, closed) =>
            {
                var selection = FolderSelector(dialog);
                Require(selection.SelectedItem is FolderDestination selected && selected.Id == initial &&
                    review.Summary.Contains("生成 1 条作品"), "New Work must use the current folder and group retained images into one work.");
                Require(!dialog.GetVisualDescendants().OfType<CheckBox>().Single(box => Equals(box.Content, "按目录合为图文")).IsEffectivelyVisible,
                    "Batch-only grouping controls must stay out of New Work.");

                selection.SelectedItem = review.WorkFolders.Single(folder => folder.Id == alternate);
                Dispatcher.UIThread.RunJobs();
                Require(review.SelectedWorkFolder?.Id == alternate, "Choosing a different folder must update the save destination.");
                var firstRow = review.Rows.Single(row => row.Name == "第一页.data");
                var secondRow = review.Rows.Single(row => row.Name == "第二张.png");
                review.MoveImage(secondRow, firstRow, after: false);
                review.SelectedCopy = review.CopyOptions.Single(option => option.Source == firstRow);
                await review.ConfirmCommand.ExecuteAsync(null);
                Require(closed.IsCompleted, review.Message);
            });
            await create.ExecuteAsync(null);

            var images = (await WorksAsync()).Single(work => work.FolderId == alternate);
            Require(model.WorksFolderTree.Selected?.FolderId == alternate && model.ActionMessage.Contains("新增 1 条") &&
                images.Assets is { Length: 2 } && images.Assets.Select(asset => asset.OriginalName).SequenceEqual(["第二张.png", "第一页.data"]) &&
                images.Assets.All(asset => asset.Mime == "image/png" && !string.IsNullOrWhiteSpace(asset.SourceReference)),
                "Saving must reveal the selected destination and persist one ordered image work using detected media and original provenance.");

            var video = CopyInput(Path.GetFullPath("tests/fixtures/native-preview.mp4"), "新建视频来源", "视频.mp4");
            UseSelection([first, video]);
            model.ShowImportReview = review => VerifyDialogAsync(review, async (dialog, closed) =>
            {
                Require(FolderSelector(dialog).SelectedItem is FolderDestination selected && selected.Id == alternate,
                    "The next New Work must use the currently selected destination.");
                await review.ConfirmCommand.ExecuteAsync(null);
                Require(!closed.IsCompleted && review.Message.Contains("只用一个视频"),
                    "A mixed selection must stay open with a direct explanation.");
                review.Rows.Single(row => row.Name == "第一页.data").IsIncluded = false;
                await review.ConfirmCommand.ExecuteAsync(null);
                Require(closed.IsCompleted, review.Message);
            });
            await create.ExecuteAsync(null);
            var videoWork = (await WorksAsync()).Single(work => work.FolderId == alternate && work.Kind == "video");
            Require(videoWork.Assets is [{ OriginalName: "视频.mp4", Mime: "video/mp4" }],
                "One video must save in the active folder without creating a work from the excluded image.");
        }
        finally
        {
            model.PickImportFiles = picker;
            model.ShowImportReview = showReview;
        }

        async Task<string> CreateFolderAsync(string name)
        {
            var folders = await client.GetAsync<LibraryFolderSnapshot>("/api/v2/library-folders");
            var result = await client.WriteAsync<LibraryFolderChangeResult>(HttpMethod.Post, "/api/v2/library/organize", new
            {
                Operation = "create_folder", Name = name, ExpectedRevision = folders.Revision,
                IdempotencyKey = Guid.NewGuid().ToString("N")
            });
            return result.Id!;
        }

        UploadFile CopyInput(string original, string directory, string name)
        {
            string source = Path.Combine(Path.GetDirectoryName(fixtureImage)!, directory);
            Directory.CreateDirectory(source);
            string path = Path.Combine(source, name);
            File.Copy(original, path);
            return new UploadFile(path, name);
        }

        void UseSelection(UploadFile[] files) => model.PickImportFiles = source =>
        {
            Require(source == "new-work", "New Work must enter its single-work flow from the media picker.");
            return Task.FromResult(files);
        };

        async Task<WorkItem[]> WorksAsync() => (await client.GetAsync<ItemsResponse<WorkItem>>("/api/v2/works")).Items;

        async Task<ImportResult?> VerifyDialogAsync(ImportReviewViewModel review, Func<ImportReviewWindow, Task<ImportResult?>, Task> verify)
        {
            var dialog = new ImportReviewWindow(review);
            var closed = dialog.ShowDialog<ImportResult?>(owner);
            try
            {
                Dispatcher.UIThread.RunJobs();
                await verify(dialog, closed);
                return await closed;
            }
            finally
            {
                if (!closed.IsCompleted)
                    review.CancelCommand.Execute(null);
            }
        }
    }

    private static ComboBox FolderSelector(Window dialog) => dialog.GetVisualDescendants().OfType<ComboBox>()
        .Single(box => AutomationProperties.GetName(box) == "保存目录");

    private static void Require(bool condition, string message)
    {
        if (!condition)
            throw new InvalidOperationException(message);
    }
}
