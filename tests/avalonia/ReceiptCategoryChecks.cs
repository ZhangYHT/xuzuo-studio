using System.Text.Json;
using Avalonia.Controls;
using Avalonia.Threading;
using Avalonia.VisualTree;
using Xuzuo.Desktop;

internal static class ReceiptCategoryChecks
{
    internal static async Task VerifyAsync(MainWindow window, ShellViewModel model, WorkspaceClient client)
    {
        const string title = "隔离测试：投稿已接收";
        string[] original = ["投稿时目录", "首批"];
        const string destinationName = "迁移后的目录";
        model.NavigateCommand.Execute("receipts");
        await model.NavigationLoad;
        model.Search = "";
        model.ReceiptFolderTree.Selected = model.ReceiptFolderTree.Roots.Single();
        string receiptId = model.Rows.Single(row => row.Name == title).Id!;
        var work = (await client.GetAsync<ItemsResponse<WorkItem>>("/api/v2/works")).Items.Single(item => item.Title == title);
        string receiptEndpoint = $"/api/v2/receipts/{receiptId}";
        string originalSnapshot = await ReadSnapshotAsync();
        Require(work.CategoryPath?.SequenceEqual(original) == true &&
            model.Rows.Single().CategoryPath?.SequenceEqual(original) == true,
            "The original work and the receipt must start in the same nested folder.");

        var folder = await client.WriteAsync<LibraryFolderChangeResult>(HttpMethod.Post, "/api/v2/library/organize", new
        {
            Operation = "create_folder", Name = destinationName, ExpectedRevision = await RevisionAsync(),
            IdempotencyKey = Guid.NewGuid().ToString("N")
        });
        await MoveWorkAsync(folder.Id!);
        model.ReceiptFolderTree.Selected = ReceiptFolder(destinationName);
        model.Search = @"投稿时目录\首批";
        Require(model.Rows.Single().Id == receiptId && model.Rows[0].Category == destinationName,
            "The receipt must follow the moved work in the directory tree and remain searchable by its archived source path.");
        Require(await ReadSnapshotAsync() == originalSnapshot, "Changing a folder must preserve the entire saved receipt snapshot.");
        await VerifyDetailsAsync(destinationName);

        await MoveWorkAsync(null);
        model.ReceiptFolderTree.Selected = ReceiptFolder("未分类");
        Require(model.Rows.Single().Id == receiptId && model.Rows[0].CategoryPath is [],
            "An empty current path must classify the receipt as Uncategorized, even when its historical folder is known.");
        Require(await ReadSnapshotAsync() == originalSnapshot, "Uncategorized placement must keep the historical source snapshot.");
        await VerifyDetailsAsync("未分类");
        model.Search = "";

        LibraryFolderNode ReceiptFolder(string name) => model.ReceiptFolderTree.Roots.Single().Children.Single(node => node.Name == name);

        async Task<string> ReadSnapshotAsync() => (await client.GetAsync<JsonElement>(receiptEndpoint)).GetProperty("snapshot").GetRawText();

        async Task<int> RevisionAsync() => (await client.GetAsync<LibraryFolderSnapshot>("/api/v2/library-folders")).Revision;

        async Task MoveWorkAsync(string? destination)
        {
            await client.WriteAsync<LibraryFolderChangeResult>(HttpMethod.Post, "/api/v2/library/organize", new
            {
                Operation = "move_works", Ids = new[] { work.Id }, ParentId = destination,
                ExpectedRevision = await RevisionAsync(), IdempotencyKey = Guid.NewGuid().ToString("N")
            });
            await model.ReloadCommand.ExecuteAsync(null);
        }

        async Task VerifyDetailsAsync(string category)
        {
            var receipt = await client.GetAsync<ReceiptItem>(receiptEndpoint);
            Require(receipt.OriginalCategoryPath?.SequenceEqual(original) == true,
                "Receipt detail API must retain the original path after the work moves.");
            using var details = new ReceiptDetailsViewModel(receipt, client);
            var dialog = new ReceiptDetailsWindow(details);
            var closed = dialog.ShowDialog(window);
            try
            {
                Dispatcher.UIThread.RunJobs();
                var labels = dialog.GetVisualDescendants().OfType<TextBlock>()
                    .Where(block => block.IsEffectivelyVisible).Select(block => block.Text).ToArray();
                Require(labels.Contains("分类目录") && labels.Contains(category) && labels.Contains("投稿时目录") &&
                    labels.Contains("投稿时目录 / 首批"), "The native receipt dialog must distinguish its current and original directories.");
            }
            finally
            {
                dialog.Close();
                await closed;
            }
        }
    }

    private static void Require(bool condition, string message)
    {
        if (!condition)
            throw new InvalidOperationException(message);
    }
}
