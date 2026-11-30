using Xuzuo.Desktop;

internal static class CatalogSearchChecks
{
    internal static async Task VerifyAsync(ShellViewModel model, WorkspaceClient http)
    {
        foreach (var page in new[] { "works", "receipts" })
        {
            model.NavigateCommand.Execute(page);
            await model.NavigationLoad;
            model.ActiveFolderTree.Selected = model.ActiveFolderTree.Roots.Single();
            foreach (var term in new[] { "可搜索的第二行", "＃可搜索话题", "原始封面.png", @"旧目录\旧名.png", "隔离测试账号" })
            {
                model.Search = term;
                if (!model.Rows.Any(row => row.Name == "隔离测试：投稿已接收"))
                    throw new InvalidOperationException($"Catalog search missed {term} in {page}.");
            }
            model.Search = "测试：不存在的组合同名词";
            if (model.Rows.Length != 0)
                throw new InvalidOperationException($"Catalog search did not filter {page}.");
            model.Search = "";
        }

        var history = new CatalogSearchFields([], [], [], [], ["早先账号", "最近账号"]);
        if (!history.Matches("早先账号", "早先账号", "早先账号"))
            throw new InvalidOperationException("Work search must consider prior accepted account names.");

        string[] ordered = ["Berlin", "长沙", "重庆", "上海", "厦门", "张三"];
        const string sortFixture = "首字母排序测试";
        foreach (var title in ordered.Reverse())
        {
            await http.WriteAsync<ActionResult>(HttpMethod.Post, "/api/v2/works", new
            {
                body = title + "\n" + sortFixture,
                kind = "image",
                idempotency_key = Guid.NewGuid().ToString("N"),
            });
        }
        model.NavigateCommand.Execute("works");
        await model.NavigationLoad;
        model.ActiveFolderTree.Selected = model.ActiveFolderTree.Roots.Single();
        model.Search = sortFixture;
        model.SortIndex = 2;
        var names = model.Rows.Select(row => row.Name).ToArray();
        if (!names.SequenceEqual(ordered))
            throw new InvalidOperationException($"Catalog must sort multi-character names by their pinyin: {string.Join(", ", names)}");
    }
}
