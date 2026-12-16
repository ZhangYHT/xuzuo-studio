using System.Text.Json;
using Avalonia;
using Avalonia.Automation;
using Avalonia.Controls;
using Avalonia.Headless;
using Avalonia.Media.Imaging;
using Avalonia.Threading;
using Avalonia.VisualTree;
using Xuzuo.Desktop;

internal static class TaskDialogLayoutChecks
{
    private static readonly PixelRect Area = new(-1366, 48, 1366, 720);
    private static readonly Size Chrome = new(16, 40);
    private static readonly JsonSerializerOptions Json = new() { PropertyNamingPolicy = JsonNamingPolicy.SnakeCaseLower };
    private static readonly DateTimeOffset Now = DateTimeOffset.Parse("2031-02-04T23:11:00+08:00");
    private static readonly PublicationScheduleWindow Schedule = new("Asia/Shanghai", Now, Now.AddHours(2),
        Now.AddDays(14), "2031-02-05", "2031-02-18");

    internal static async Task VerifyAsync(Window owner, Uri endpoint)
    {
        using var client = new WorkspaceClient(endpoint);
        var source = JsonSerializer.Deserialize<WorkItem>("""
            {"id":"first","title":"合成图文甲","kind":"image","revision":1,"tags":["峡谷","示例"],
             "publication":{"mode":"platform_scheduled","date":"2031-02-05"},
             "assets":[{"id":"asset1","name":"第一张图.png"},{"id":"asset2","name":"第二张图.png"}]}
            """, Json)! with { Body = string.Join("\n", Enumerable.Repeat("合成测试正文，用来核对富文本区内部的有限高度。", 30)) };

        var batch = new BatchEditViewModel(client, Enumerable.Range(0, 20)
            .Select(index => new BatchEditWork($"work-{index}", $"原稿 {index + 1}", 1, "", [])));
        await batch.LoadPublicationWindowAsync();
        batch.BodyMode = 1;
        batch.Body = source.Body!;
        batch.TagsMode = 3;
        batch.Tags = "#峡谷";
        batch.MusicMode = 1;
        batch.MusicCategory = "卡点";
        batch.DateMode = 2;
        batch.TitleMode = 0;
        batch.Message = string.Join(" ", Enumerable.Repeat("合成验证提示，说明保存前需要复核的项目。", 8));
        await CheckAsync(owner, new BatchEditWindow(batch), dialog =>
        {
            Buttons(dialog, "关闭", "预览改动");
            foreach (string name in new[] { "正文操作", "正文", "话题操作", "话题", "音乐分类操作", "音乐分类", "公开日期操作", "抖音公开日期" })
                AboveFooter(dialog, Find<Control>(dialog, control => AutomationProperties.GetName(control) == name), name);
            List(dialog, "批量标题列表");
            batch.TitleMode = 2;
            batch.GenerationMode = 1;
            Dispatcher.UIThread.RunJobs();
            Inside(dialog, Find<TextBox>(dialog, control => AutomationProperties.GetName(control) == "候选标题"), "候选标题");
            batch.Stage = 1;
            Dispatcher.UIThread.RunJobs();
            Buttons(dialog, "返回编辑", "关闭", "应用预览");
            List(dialog, "逐条预览列表");
        });

        using var editor = new WorkEditorViewModel(source, "隔离任务。确认作品文案与账号后继续。",
            _ => Task.CompletedTask, Schedule, client);
        editor.Assets!.Preview = Preview();
        editor.Error = string.Join(" ", Enumerable.Repeat("测试提示：请先核对正文和已选的发布时间。", 8));
        await CheckAsync(owner, new WorkEditorWindow(editor), dialog =>
        {
            Buttons(dialog, "关闭", "保存", "上移", "下移");
            Inside(dialog, Find<TextBox>(dialog, control => AutomationProperties.GetName(control) == "作品描述"), "作品描述", 65);
            Inside(dialog, Find<CalendarDatePicker>(dialog), "定时公开日期");
            Inside(dialog, Find<Image>(dialog), "图片预览", 80);
            List(dialog, "素材顺序列表");
        });

        var merge = new MergeWorksViewModel([source, source with { Id = "second", Title = "图文乙",
            Assets = [new("asset3", "第三张图.png", null, null)] }], Schedule,
            _ => Task.FromResult(new WorkMergeResult("merged", 1)));
        merge.CopySource = merge.CopySources[0];
        merge.ScheduleMode = 1;
        await CheckAsync(owner, new MergeWorksWindow(merge), dialog =>
        {
            Buttons(dialog, "关闭", merge.ConfirmLabel, "上移", "下移");
            Inside(dialog, Find<CalendarDatePicker>(dialog), "合并稿公开日期");
            Inside(dialog, Find<TextBox>(dialog, text => text.IsReadOnly), "合并稿文案预览", 45);
            List(dialog, "合并图片列表");
        });

        var publish = new PublicationArrangementViewModel(Enumerable.Range(0, 25)
            .Select(index => new PublicationWorkOption($"draft-{index}", $"合成稿件 {index + 1}", 1, tags:
                index == 0 ? ["甲", "乙", "丙", "丁", "戊", "己"] : ["示例"])).ToArray(),
            Enumerable.Range(0, 5).Select(index => new PublicationAccountOption($"account-{index}", $"合成账号 {index + 1}")).ToArray());
        await CheckAsync(owner, new PublishWindow(publish), dialog =>
        {
            Buttons(dialog, "取消", publish.ConfirmLabel, "上一组账号", "下一组账号");
            Inside(dialog, Find<TextBlock>(dialog, item => item.Text == "标签"), "标签列头");
            Inside(dialog, Find<TextBlock>(dialog, item => item.Text == publish.ManyTagsWarning), "标签数量提示");
            List(dialog, "发布账号和作品矩阵");
        });

        var files = Enumerable.Range(1, 15).Select(index => new ImportFile($"file-{index}", 0, $"分类/{index:00}.png", null)).ToArray();
        var imported = files.Select(file => new ImportGroup(file.Id, file.Id, [], "image", [file.Id],
            ["分类"], "卡点", file.SourcePath)).ToArray();
        var import = new ImportReviewViewModel(new ImportPreview("preview", imported, ["导入警告一", "导入警告二"], [], files), client);
        import.GroupImages = true;
        import.SelectedRow = import.Rows[0];
        await CheckAsync(owner, new ImportReviewWindow(import), dialog =>
        {
            Buttons(dialog, "全选／取消全选当前目录", "移动到…", "上移图片", "下移图片", "关闭", "确认导入");
            Inside(dialog, Find<ComboBox>(dialog, combo => Equals(combo.PlaceholderText, "选择合并稿的文案来源")), "导入合并文案来源");
            List(dialog, "导入文件列表");
            Inside(dialog, Find<TreeView>(dialog), "导入分类树", 50);
            import.Replacements = [new("file-1", new ImportConflict("existing", 1, "分类/01.png", null))];
            Dispatcher.UIThread.RunJobs();
            Buttons(dialog, "关闭", "确认导入");
            List(dialog, "冲突处理列表");
        });

        var receipt = JsonSerializer.Deserialize<ReceiptItem>("""
            {"id":"receipt","account_name":"隔离账号","platform_name":"抖音","submitted_at":"2031-02-04T23:58:00+08:00",
             "platform_publish_at":"2031-02-05T12:00:00+08:00","accepted":true,"source":"platform",
             "status":"rejected",
             "collection":{"state":"synced","state_label":"已匹配并同步","message":"目标作品已同步"},
             "category_path":["公开"],"screenshots":[{"id":"shot","name":"页面截图.png"}],
             "snapshot":{"title":"合成发布记录","kind":"image","tags":["截图","定时"],"library_origin":{"category_path":["原档案","旧分类"]},
             "description_body":"合成原始文案","assets":[{"id":"original","name":"原素材.png"}]}}
            """, Json)!;
        foreach (var (status, label) in new (string? Status, string Label)[]
                 { ("reviewing", "审核中"), ("rejected", "审核未通过"), ("public", "公开"), ("unavailable", "不可见"),
                   ("submitted", ""), ("unknown", ""), (null, "") })
        {
            using var historical = new ReceiptDetailsViewModel(receipt with { Status = status }, client);
            Require(historical.HistoricalStatus == label && historical.HasHistoricalStatus == (label.Length > 0) &&
                    historical.SubmissionStatus == "平台已接收" && historical.CollectionStatus == "已匹配并同步",
                "Only explicit historical values must be displayed, independent of platform reception and collection.");
        }
        receipt = receipt with { AllowedActions = ["supply-link"] };
        foreach (var ineligible in new[] { receipt with { Accepted = false }, receipt with { PlanCancelled = true },
                                         receipt with { TrashedAt = "2031-02-05" }, receipt with { AllowedActions = [] } })
        {
            using var ineligibleDetails = new ReceiptDetailsViewModel(ineligible, client);
            Require(!ineligibleDetails.CanSupplyLink, "Ineligible receipts must never expose first-time link completion.");
        }
        using var details = new ReceiptDetailsViewModel(receipt, client);
        details.Screenshots.Preview = Preview();
        details.Originals.Preview = Preview();
        await CheckAsync(owner, new ReceiptDetailsWindow(details), dialog =>
        {
            CheckEvidence("截图");
            Find<TabControl>(dialog).SelectedIndex = 1;
            Dispatcher.UIThread.RunJobs();
            CheckEvidence("原素材");
            Buttons(dialog, "补充作品链接");
            details.EditLinkCommand.Execute(null);
            Dispatcher.UIThread.RunJobs();
            Buttons(dialog, "取消补录", "保存链接", "关闭");
            Inside(dialog, Find<TextBox>(dialog, input => input.Name == "WorkLinkInput"), "作品链接输入", 28);
            CheckEvidence("补录时原素材");

            void CheckEvidence(string evidence)
            {
                Buttons(dialog, "关闭");
                Inside(dialog, Find<TextBlock>(dialog, item => item.Text == "投稿时目录"), "投稿时目录");
                Inside(dialog, Find<TextBlock>(dialog, item => item.Text == "采集联动"), "采集联动");
                Inside(dialog, Find<TextBlock>(dialog, item => item.Text == "已匹配并同步"), "已匹配并同步");
                Inside(dialog, Find<TextBlock>(dialog, item => item.Text == "平台已接收"), "平台已接收");
                Inside(dialog, Find<TextBlock>(dialog, item => item.Text == "历史登记状态"), "历史登记状态");
                Inside(dialog, Find<TextBlock>(dialog, item => item.Text == "审核未通过" &&
                    AutomationProperties.GetName(item) == "历史登记状态，审核未通过"), "审核未通过的历史登记");
                AboveFooter(dialog, Find<TextBox>(dialog, item => item.Text == "合成原始文案"), "作品描述", 48);
                Inside(dialog, Find<Image>(dialog), evidence + "预览", details.EditingLink ? 110 : 150);
                List(dialog, evidence + "列表");
            }
        });
        Console.WriteLine("Six resizable task dialogs fit their control and footer geometry at 125% / 1076×536 client limit.");
    }

    private static Bitmap Preview()
    {
        using var stream = new MemoryStream(Convert.FromBase64String(
            "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="));
        return new Bitmap(stream);
    }

    private static async Task CheckAsync(Window owner, Window dialog, Action<Window> inspect)
    {
        var closed = dialog.ShowDialog(owner);
        try
        {
            Require(ReferenceEquals(dialog.Owner, owner) && !dialog.ShowInTaskbar && !dialog.CanMinimize &&
                !dialog.CanMaximize && dialog.Classes.Contains("dialog"),
                $"{dialog.Title} must behave as one owned dialog: no separate taskbar entry or window buttons.");
            const double scale = 1.25;
            dialog.SetRenderScaling(scale);
            dialog.Position = new PixelPoint(Area.Right + 37, Area.Y - 29);
            WindowPlacement.Fit(dialog, Area, scale, Chrome);
            Dispatcher.UIThread.RunJobs();
            Size limit = WindowPlacement.ClientLimit(Area.Size, scale, Chrome);
            Require(dialog.MinWidth <= limit.Width && dialog.MinHeight <= limit.Height
                && dialog.ClientSize.Width <= limit.Width + 1 && dialog.ClientSize.Height <= limit.Height + 1
                && dialog.Classes.Contains("short-client"), $"{dialog.Title} must fit the simulated logical work area.");
            Require(dialog.Position.X >= Area.X && dialog.Position.Y >= Area.Y &&
                dialog.Position.X + Math.Ceiling((dialog.Width + Chrome.Width) * scale) <= Area.Right &&
                dialog.Position.Y + Math.Ceiling((dialog.Height + Chrome.Height) * scale) <= Area.Bottom,
                $"{dialog.Title} must keep its entire frame inside the available pixels.");
            inspect(dialog);
        }
        finally
        {
            dialog.Close();
            await closed;
        }
    }

    private static T Find<T>(Window dialog, Func<T, bool>? match = null) where T : Control =>
        dialog.GetVisualDescendants().OfType<T>().Single(control => control.IsEffectivelyVisible && (match?.Invoke(control) ?? true));

    private static void Buttons(Window dialog, params string[] captions)
    {
        foreach (var caption in captions)
            Inside(dialog, Find<Button>(dialog, button => Equals(button.Content, caption)), caption);
    }

    private static void List(Window dialog, string name) =>
        AboveFooter(dialog, Find<ListBox>(dialog, list => list.Classes.Contains("records")), name, 45);

    private static void AboveFooter(Window dialog, Control control, string label, double minHeight = 1)
    {
        Inside(dialog, control, label, minHeight);
        var footer = Find<Button>(dialog, button => button.Content is "关闭" or "取消");
        var bottom = control.TranslatePoint(new Point(0, control.Bounds.Height), dialog);
        var top = footer.TranslatePoint(default, dialog);
        Require(bottom is { } end && top is { } start && end.Y <= start.Y + 1,
            $"{dialog.Title} {label} must remain above the action row (bottom {bottom}, footer {top}).");
    }

    private static void Inside(Window dialog, Control control, string label, double minHeight = 1)
    {
        var start = control.TranslatePoint(default, dialog);
        var end = control.TranslatePoint(new Point(control.Bounds.Width, control.Bounds.Height), dialog);
        Require(control.Bounds.Width > 0 && control.Bounds.Height >= minHeight &&
            start is { X: >= 0, Y: >= 0 } && end is { } bottom &&
            bottom.X <= dialog.ClientSize.Width + 1 && bottom.Y <= dialog.ClientSize.Height + 1,
            $"{dialog.Title} {label} must fit its {dialog.ClientSize} client (bounds {start} to {end}).");
    }

    private static void Require(bool condition, string message)
    {
        if (!condition)
            throw new InvalidOperationException(message);
    }
}
