using System.Text.Json;
using Avalonia;
using Avalonia.Controls;
using Avalonia.Headless;
using Avalonia.Media.Imaging;
using Avalonia.Styling;
using Avalonia.Threading;
using Xuzuo.Desktop;

/// <summary>Captures every task dialog in both themes for the design review artefacts.</summary>
internal static class DialogPreview
{
    private static readonly JsonSerializerOptions Json = new() { PropertyNamingPolicy = JsonNamingPolicy.SnakeCaseLower };
    private static readonly DateTimeOffset Now = DateTimeOffset.Parse("2031-02-04T23:11:00+08:00");
    private static readonly PublicationScheduleWindow Schedule = new("Asia/Shanghai", Now, Now.AddHours(2),
        Now.AddDays(14), "2031-02-05", "2031-02-18");

    internal static async Task CaptureAsync(Window owner, Uri endpoint, string output)
    {
        Directory.CreateDirectory(output);
        foreach (bool dark in new[] { false, true })
        {
            if (Application.Current is { } app)
                app.RequestedThemeVariant = dark ? ThemeVariant.Dark : ThemeVariant.Light;
            await CaptureAllAsync(owner, endpoint, output, dark ? "dark" : "light");
        }
        if (Application.Current is { } restore)
            restore.RequestedThemeVariant = ThemeVariant.Light;
    }

    private static async Task CaptureAllAsync(Window owner, Uri endpoint, string output, string theme)
    {
        using var client = new WorkspaceClient(endpoint);
        var source = JsonSerializer.Deserialize<WorkItem>("""
            {"id":"first","title":"合成图文甲","kind":"image","revision":1,"tags":["峡谷","示例"],
             "publication":{"mode":"platform_scheduled","date":"2031-02-05"},
             "assets":[{"id":"asset1","name":"第一张图.png"},{"id":"asset2","name":"第二张图.png"}]}
            """, Json)! with { Body = string.Join("\n", Enumerable.Repeat("合成测试正文，用来核对富文本区内部的有限高度。", 12)) };

        var batch = new BatchEditViewModel(client, Enumerable.Range(0, 20)
            .Select(index => new BatchEditWork($"work-{index}", $"原稿 {index + 1}", 1, "", [])));
        await batch.LoadPublicationWindowAsync();
        batch.BodyMode = 1;
        batch.Body = source.Body;
        batch.TagsMode = 3;
        batch.Tags = "#峡谷";
        batch.MusicMode = 1;
        batch.MusicCategory = "卡点";
        batch.DateMode = 2;
        batch.TitleMode = 0;
        batch.Message = "保存前请复核正文、话题与公开日期。";
        await CaptureAsync("batch-edit", new BatchEditWindow(batch), owner, output, theme);

        using var editor = new WorkEditorViewModel(source, "隔离任务。确认作品文案与账号后继续。",
            _ => Task.CompletedTask, Schedule, client);
        editor.Assets!.Preview = Preview();
        editor.Error = "测试提示：请先核对正文和已选的发布时间。";
        await CaptureAsync("work-editor", new WorkEditorWindow(editor), owner, output, theme);

        var merge = new MergeWorksViewModel([source, source with { Id = "second", Title = "图文乙",
            Assets = [new("asset3", "第三张图.png", null, null)] }], Schedule,
            _ => Task.FromResult(new WorkMergeResult("merged", 1)));
        merge.CopySource = merge.CopySources[0];
        merge.ScheduleMode = 1;
        await CaptureAsync("merge-works", new MergeWorksWindow(merge), owner, output, theme);

        var publish = new PublicationArrangementViewModel(Enumerable.Range(0, 8)
            .Select(index => new PublicationWorkOption($"draft-{index}", $"合成稿件 {index + 1}", 1)).ToArray(),
            Enumerable.Range(0, 4).Select(index => new PublicationAccountOption($"account-{index}", $"合成账号 {index + 1}")).ToArray());
        await CaptureAsync("publish", new PublishWindow(publish), owner, output, theme);

        var files = Enumerable.Range(1, 12).Select(index => new ImportFile($"file-{index}", 0, $"分类/{index:00}.png", null)).ToArray();
        var imported = files.Select(file => new ImportGroup(file.Id, file.Id, [], "image", [file.Id],
            ["分类"], "卡点", file.SourcePath)).ToArray();
        var import = new ImportReviewViewModel(new ImportPreview("preview", imported, ["导入警告一"], [], files), client);
        import.GroupImages = true;
        import.SelectedRow = import.Rows[0];
        await CaptureAsync("import-review", new ImportReviewWindow(import), owner, output, theme);

        var receipt = JsonSerializer.Deserialize<ReceiptItem>("""
            {"id":"receipt","account_name":"隔离账号","platform_name":"抖音","submitted_at":"2031-02-04T23:58:00+08:00",
             "platform_publish_at":"2031-02-05T12:00:00+08:00","accepted":true,"source":"platform",
             "status":"rejected",
             "collection":{"state":"synced","state_label":"已匹配并同步","message":"目标作品已同步"},
             "category_path":["公开"],"screenshots":[{"id":"shot","name":"页面截图.png"}],
             "snapshot":{"title":"合成发布记录","kind":"image","tags":["截图","定时"],"library_origin":{"category_path":["原档案","旧分类"]},
             "description_body":"合成原始文案","assets":[{"id":"original","name":"原素材.png"}]}}
            """, Json)!;
        using var details = new ReceiptDetailsViewModel(receipt, client);
        details.Screenshots.Preview = Preview();
        await CaptureAsync("receipt-details", new ReceiptDetailsWindow(details), owner, output, theme);

        var report = new BatchActionReport("批量入队结果", "共 3 条：成功 2 条，跳过 1 条。",
        [
            new BatchActionReportRow("合成稿件一", "合成账号 1", "已入队", "按立即发布排队"),
            new BatchActionReportRow("合成稿件二", "合成账号 2", "已入队", "按定时发布排队"),
            new BatchActionReportRow("合成稿件三", "合成账号 3", "已跳过", "账号正在执行其他投稿"),
        ]);
        await CaptureAsync("batch-report", new BatchActionReportWindow(report), owner, output, theme);
    }

    private static async Task CaptureAsync(string name, Window dialog, Window owner, string output, string theme)
    {
        dialog.Show(owner);
        try
        {
            for (int i = 0; i < 4; i++)
            {
                await Task.Delay(50);
                Dispatcher.UIThread.RunJobs();
            }
            using var frame = dialog.CaptureRenderedFrame();
            string path = Path.Combine(output, $"{theme}-dialog-{name}.png");
            frame?.Save(path, PngBitmapEncoderOptions.Default);
            Console.WriteLine($"{theme}-dialog-{name}.png {frame?.PixelSize}");
        }
        finally
        {
            dialog.Close();
            Dispatcher.UIThread.RunJobs();
        }
    }

    private static Bitmap Preview()
    {
        using var stream = new MemoryStream(Convert.FromBase64String(
            "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="));
        return new Bitmap(stream);
    }
}
