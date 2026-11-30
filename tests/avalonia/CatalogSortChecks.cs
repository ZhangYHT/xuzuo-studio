using Avalonia.Controls;
using Avalonia.Threading;
using Avalonia.VisualTree;
using Xuzuo.Desktop;

internal static class CatalogSortChecks
{
    internal static async Task VerifyAsync(Window window, ShellViewModel model, WorkspaceClient client)
    {
        const string marker = "隔离目录排序维度对照";
        var catalog = await client.GetAsync<ItemsResponse<WorkItem>>("/api/v2/works");
        string assetId = catalog.Items.Where(work => work.Kind == "image").SelectMany(work => work.Assets ?? [])
            .First(asset => asset.Mime?.StartsWith("image/", StringComparison.Ordinal) == true).Id;

        var chongqing = await WorkAsync("重庆");
        var changsha = await WorkAsync("长沙");
        var xiamen = await WorkAsync("厦门");
        var shanghai = await WorkAsync("上海");
        await WorkAsync("北京");

        string earlier = await ReceiptAsync(chongqing, "B 排序验收账号", "2024-01-01T12:00:00+08:00");
        string latest = await ReceiptAsync(chongqing, "M 排序验收账号", "2024-01-04T01:00:00+00:00");
        string last = await ReceiptAsync(changsha, "Z 排序验收账号", "2024-01-02T12:00:00+08:00");
        string second = await ReceiptAsync(xiamen, "A 排序验收账号", "2024-01-04T08:30:00+08:00");
        string third = await ReceiptAsync(shanghai, "X 排序验收账号", "2024-01-03T12:00:00+08:00");

        await client.WriteAsync<ActionResult>(HttpMethod.Patch, $"/api/v2/works/{xiamen.Id}", new
        {
            Body = $"厦门\n{marker}\n最后一次修改", ExpectedRevision = xiamen.Revision, IdempotencyKey = RequestId()
        });

        var sort = await OpenAsync("receipts");
        CheckDefault(sort, "最近接收");
        Check(sort, "最近接收", [latest, second, third, last, earlier], row => row.Id!);
        Check(sort, "按账号", [second, earlier, latest, third, last], row => row.Id!);
        Check(sort, "按名称首字母", ["长沙", "重庆", "重庆", "上海", "厦门"], row => row.Name);

        sort = await OpenAsync("works");
        CheckDefault(sort, "最近修改");
        Check(sort, "最近修改", ["厦门", "北京", "上海", "长沙", "重庆"], row => row.Name);
        Check(sort, "最近发布时间", ["重庆", "厦门", "上海", "长沙", "北京"], row => row.Name);
        Check(sort, "按最近发布账号", ["厦门", "重庆", "上海", "长沙", "北京"], row => row.Name);
        var repeated = model.Rows.Single(row => row.Name == "重庆");
        Require(repeated.LatestAccount == "M 排序验收账号" && repeated.PublicationCount == "2 个账号 · 2 次",
            "The work account order must use the latest accepted account, including a second accepted posting.");
        CheckDefault(await OpenAsync("receipts"), "最近接收");

        Task<LibraryFolderChangeResult> WorkAsync(string name) => client.WriteAsync<LibraryFolderChangeResult>(HttpMethod.Post, "/api/v2/works", new
        {
            Body = name + "\n" + marker, Kind = "image", AssetIds = new[] { assetId }, IdempotencyKey = RequestId()
        });

        async Task<string> ReceiptAsync(LibraryFolderChangeResult work, string name, string acceptedAt)
        {
            var account = await client.WriteAsync<LibraryFolderChangeResult>(HttpMethod.Post, "/api/v2/accounts", new { Name = name });
            var plan = await client.WriteAsync<LibraryFolderChangeResult>(HttpMethod.Post, "/api/v2/publication-plans", new
            {
                WorkId = work.Id, AccountId = account.Id, ExpectedRevision = work.Revision, IdempotencyKey = RequestId()
            });
            var receipt = await client.WriteAsync<LibraryFolderChangeResult>(HttpMethod.Post, "/api/v2/receipts", new
            {
                TaskId = plan.Id, SubmittedAt = acceptedAt, IdempotencyKey = RequestId()
            });
            return receipt.Id!;
        }

        async Task<ComboBox> OpenAsync(string page)
        {
            model.NavigateCommand.Execute(page);
            await model.NavigationLoad;
            model.ActiveFolderTree.Selected = model.ActiveFolderTree.Roots.Single();
            model.Search = marker;
            Dispatcher.UIThread.RunJobs();
            return window.GetVisualDescendants().OfType<ComboBox>().Single(control => control.IsEffectivelyVisible &&
                control.Items.OfType<string>().SequenceEqual(model.SortOptions));
        }

        void Check(ComboBox sort, string option, string[] expected, Func<CatalogRow, string> key)
        {
            sort.SelectedItem = option;
            Dispatcher.UIThread.RunJobs();
            string[] observed = model.Rows.Select(key).ToArray();
            Require(observed.SequenceEqual(expected), $"{model.SelectedPage.Label} {option} order was {string.Join(", ", observed)}.");
        }

        void CheckDefault(ComboBox sort, string option) => Require(model.SortIndex == 0 && Equals(sort.SelectedItem, option),
            $"{model.SelectedPage.Label} must initially show {option} (model: {model.SortIndex}, control: {sort.SelectedIndex}, item: {sort.SelectedItem ?? "<none>"}).");
    }

    private static string RequestId() => Guid.NewGuid().ToString("N");

    private static void Require(bool condition, string message)
    {
        if (!condition)
            throw new InvalidOperationException(message);
    }
}
