using System.IO.Compression;
using Xuzuo.Desktop;

internal static class ReceiptSelectionChecks
{
    internal static async Task VerifyAsync(ShellViewModel model, WorkspaceClient client)
    {
        const string work = "隔离测试：投稿已接收";
        await OpenAsync("receipts");
        model.ReceiptFolderTree.Selected = model.ReceiptFolderTree.Roots.Single();
        model.Search = work;
        var selected = model.Rows.Single();
        string id = selected.Id!;
        int revision = selected.Revision;
        model.CheckReceiptResultsCommand.Execute(null);
        Require(selected.IsChecked && model.ExportSelectionCaption == "导出所选 1 条" && model.CanRecycleReceipts,
            "Select-all must affect the visible receipt results.");

        model.Search = "找不到的发布记录";
        Require(model.Rows.Length == 0 && model.CanExportReceiptSelection &&
                model.ReceiptSelectionNote.Contains("1 条不在当前结果"),
            "The checked receipt must stay explicitly counted when it moves outside the result.");

        var previousConfirm = model.ConfirmAction;
        var previousPicker = model.PickReceiptArchive;
        var previousDetails = model.ShowReceiptDetails;
        var directory = Directory.CreateTempSubdirectory("xuzuo-receipt-selection-");
        string zipPath = Path.Combine(directory.FullName, "所选记录.zip");
        try
        {
            model.PickReceiptArchive = () => Task.FromResult<string?>(zipPath);
            model.ConfirmAction = (_, _, _) => Task.FromResult(true);
            await model.ExportReceiptsCommand.ExecuteAsync("selection");
            Require(File.Exists(zipPath), model.ActionMessage);
            using (var zip = ZipFile.OpenRead(zipPath))
            using (var reader = new StreamReader(zip.GetEntry("发布清单.csv")!.Open()))
                Require((await reader.ReadToEndAsync()).Contains(work), "The ZIP must contain the checked receipt.");

            bool showedHiddenScope = false;
            model.ConfirmAction = (title, description, _) =>
            {
                showedHiddenScope = title == "回收发布记录" && description.Contains("1 条不在当前筛选结果");
                return Task.FromResult(true);
            };
            await model.RecycleReceiptsCommand.ExecuteAsync(null);
            Require(showedHiddenScope && model.ActionMessage == "已回收 1 条发布记录。" && !model.HasCheckedReceipts,
                "Recycling must disclose hidden checked rows and remove only the confirmed successful checks.");
            Require(!(await client.GetAsync<ItemsResponse<ReceiptItem>>("/api/v2/receipts")).Items.Any(item => item.Id == id),
                "The recycled receipt should leave the active list.");

            await OpenAsync("trash");
            var recycled = model.TrashRows.Single(row => row.Item.Id == id && row.Item.Resource == "receipts");
            model.CurrentTrashRow = recycled;
            bool viewed = false;
            model.ShowReceiptDetails = details =>
            {
                viewed = details.WindowTitle == "回收站 · 发布记录" && details.Title == work &&
                         details.Originals.Items.Single().Name == "测试图.png";
                return Task.CompletedTask;
            };
            await model.ViewTrashRecordCommand.ExecuteAsync(null);
            Require(viewed && model.TrashRows.Contains(recycled), "Viewing the receipt must preserve its original media and trash state.");
            recycled.IsChecked = true;
            await model.RestoreTrashCommand.ExecuteAsync(null);
            var restored = (await client.GetAsync<ItemsResponse<ReceiptItem>>("/api/v2/receipts")).Items.Single(item => item.Id == id);
            Require(restored.Revision == revision + 2 && restored.Snapshot?.Label == work && restored.Accepted,
                "Restore must reopen the same accepted receipt with its original metadata.");
        }
        finally
        {
            model.ConfirmAction = previousConfirm;
            model.PickReceiptArchive = previousPicker;
            model.ShowReceiptDetails = previousDetails;
            File.Delete(zipPath);
            directory.Delete();
        }

        async Task OpenAsync(string page)
        {
            model.NavigateCommand.Execute(page);
            await model.NavigationLoad;
        }
    }

    private static void Require(bool condition, string message)
    {
        if (!condition)
            throw new InvalidOperationException(message);
    }
}
