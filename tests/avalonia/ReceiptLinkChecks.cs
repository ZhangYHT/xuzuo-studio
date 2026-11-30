using Avalonia;
using Avalonia.Controls;
using Avalonia.Headless;
using Avalonia.Threading;
using Avalonia.VisualTree;
using Xuzuo.Desktop;

internal static class ReceiptLinkChecks
{
    internal static async Task VerifyAsync(Window owner, ReceiptDetailsViewModel details, Uri endpoint, string receiptId)
    {
        const string url = "https://www.douyin.com/note/1234567890123456789";
        var dialog = new ReceiptDetailsWindow(details);
        var closed = dialog.ShowDialog(owner);
        try
        {
            dialog.SetRenderScaling(1.25);
            WindowPlacement.Fit(dialog, new PixelRect(0, 0, 1366, 720), 1.25, new Size(16, 40));
            Dispatcher.UIThread.RunJobs();
            var recorded = dialog.FindControl<TextBox>("RecordedWorkLink")!;
            Require(!recorded.IsEffectivelyVisible, "No public target may be shown before a link has been recorded.");
            var supplement = dialog.GetVisualDescendants().OfType<Button>().Single(button =>
                button.IsEffectivelyVisible && Equals(button.Content, "补充作品链接"));
            supplement.Command!.Execute(null);
            Dispatcher.UIThread.RunJobs();
            var linkInput = dialog.FindControl<TextBox>("WorkLinkInput")!;
            Require(linkInput.IsEffectivelyVisible && !details.SaveLinkCommand.CanExecute(null),
                "An eligible receipt opens a visible one-time editor with save disabled for empty links.");
            linkInput.Text = "https://www.douyin.com/video/1234567890123456789";
            Dispatcher.UIThread.RunJobs();
            await details.SaveLinkCommand.ExecuteAsync(null);
            Require(details.EditingLink && linkInput.Text.Contains("/video/") && details.LinkMessage.Contains("作品类型"),
                "A video URL must be rejected for an image receipt, keeping its entered link available for correction.");
            Require(!recorded.IsEffectivelyVisible, "A rejected input must never appear as the recorded link.");
            linkInput.Text = url;
            Dispatcher.UIThread.RunJobs();
            await details.SaveLinkCommand.ExecuteAsync(null);
            Dispatcher.UIThread.RunJobs();
            Require(!details.CanSupplyLink && !linkInput.IsEffectivelyVisible && details.LinkMessage == "已保存作品链接。" &&
                details.CaptureStatus == "已安排补截图" && details.SubmissionStatus == "平台已接收",
                "Saving an eligible link must close the editor, wake the pending screenshot, and preserve platform reception.");
            Require(recorded.IsEffectivelyVisible && recorded.IsReadOnly && recorded.Text == url,
                "After refreshing the saved receipt, its exact canonical URL must be visible and read-only.");
            recorded.SelectionStart = 0;
            recorded.SelectionEnd = url.Length;
            Require(recorded.CanCopy && recorded.SelectedText == url, "The displayed canonical link must remain selectable and copyable.");
            for (int retry = 0; retry < 40 && !details.Originals.HasImage; retry++)
                await Task.Delay(20);
            Dispatcher.UIThread.RunJobs();
            var originalList = dialog.GetVisualDescendants().OfType<ListBox>().Single(list =>
                list.IsEffectivelyVisible && list.Classes.Contains("records"));
            Point? linkEnd = recorded.TranslatePoint(new Point(recorded.Bounds.Width, recorded.Bounds.Height), dialog);
            Require(dialog.ClientSize.Height <= 537 && linkEnd is { } end && end.X <= dialog.ClientSize.Width + 1 &&
                    end.Y <= dialog.ClientSize.Height + 1 && details.Originals.HasImage && originalList.Bounds.Height >= 45,
                "The recorded link, preview and original list must fit the short 125% receipt dialog.");
            using var receiptReader = new WorkspaceClient(endpoint);
            var stored = await receiptReader.GetAsync<ReceiptItem>($"/api/v2/receipts/{receiptId}");
            Require(stored.AllowedActions?.Contains("supply-link") != true && stored.Capture?.State == "queued" &&
                    stored.Collection?.StateLabel == details.CollectionStatus && stored.RecordedPublicationUrl == url,
                "The one-time action stays unavailable after a fresh read and both follow-up statuses reflect the persisted receipt.");
            Console.WriteLine("Receipt shows and supports copying the exact recorded link at 125%, independently of capture and platform acceptance.");
        }
        finally
        {
            dialog.Close();
            await closed;
        }
    }

    private static void Require(bool condition, string message)
    {
        if (!condition)
            throw new InvalidOperationException(message);
    }
}
