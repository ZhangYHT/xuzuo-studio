using Avalonia.Controls;
using Avalonia.Threading;
using Xuzuo.Desktop;

internal static class BatchEditChecks
{
    private sealed record Created(string Id);

    internal static async Task VerifyAsync(Window owner, WorkspaceClient client)
    {
        var catalog = await client.GetAsync<ItemsResponse<WorkItem>>("/api/v2/works");
        string assetId = catalog.Items.SelectMany(item => item.Assets ?? []).First().Id;
        var accounts = await client.GetAsync<ItemsResponse<AccountItem>>("/api/v2/accounts");
        string accountId = accounts.Items.First(account => account.Status == "active").Id;

        async Task<BatchEditWork> Create(string title)
        {
            var created = await client.WriteAsync<Created>(HttpMethod.Post, "/api/v2/works",
                new { title, kind = "image", asset_ids = new[] { assetId }, account_id = accountId });
            var work = await client.GetAsync<WorkItem>($"/api/v2/works/{created.Id}");
            return new(work.Id, title, work.Revision, work.Title, work.CategoryPath);
        }

        var clear = await Create("批量隔离甲");
        var locked = await Create("批量隔离乙");
        await client.WriteAsync<ActionResult>(HttpMethod.Post, "/api/v2/publication-plans", new
        {
            WorkId = locked.Id, AccountId = accountId, ExpectedRevision = locked.Revision,
            IdempotencyKey = Guid.NewGuid().ToString("N")
        });

        var model = new BatchEditViewModel(client, [clear, locked])
        {
            TitleMode = 2, Template = "{原标题}-{序号}-{文件夹}", BodyMode = 1, Body = "预览后的正文",
            TagsMode = 3, Tags = "#隔离话题", MusicMode = 1, MusicCategory = "推荐"
        };
        var dialog = new BatchEditWindow(model);
        var outcome = dialog.ShowDialog<bool>(owner);
        Dispatcher.UIThread.RunJobs();
        try
        {
            await model.PreviewCommand.ExecuteAsync(null);
            Require(model.Reviewing && model.CanApply && model.Displayed.Length == 2 &&
                    model.Displayed.Count(row => row.Summary == "未通过校验") == 1,
                "Batch preview must report locked work and preserve eligible work.");
            Require(model.Displayed.Any(row => row.Detail.Contains("批量隔离甲-1-未分类", StringComparison.Ordinal)),
                "Template preview must use the real work title, index and current folder.");
            var before = await client.GetAsync<WorkItem>($"/api/v2/works/{clear.Id}");
            Require(before.Title == "批量隔离甲", "Preview may not apply changes.");
            await model.ApplyCommand.ExecuteAsync(null);
            Require(model.Finished && model.Message.Contains("已保存 1 条，未保存 1 条"),
                "Batch apply must report one success and one failure.");
            var saved = await client.GetAsync<WorkItem>($"/api/v2/works/{clear.Id}");
            var unchanged = await client.GetAsync<WorkItem>($"/api/v2/works/{locked.Id}");
            Require(saved.Title == "批量隔离甲-1-未分类" && saved.Body == "预览后的正文" &&
                    saved.Tags?.Contains("隔离话题") == true && saved.MusicCategory == "推荐" && unchanged.Title == "批量隔离乙",
                "Confirmed changes must reach only eligible work.");
            model.DismissCommand.Execute(null);
            Require(await outcome, "Closing completed edits must signal catalog refresh.");
        }
        finally
        {
            if (!outcome.IsCompleted)
                dialog.Close();
        }
    }

    private static void Require(bool value, string message)
    {
        if (!value)
            throw new InvalidOperationException(message);
    }
}
