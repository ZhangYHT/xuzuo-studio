using System.IO.Compression;
using Xuzuo.Desktop;

internal static class ReceiptExportChecks
{
    internal static async Task VerifyAsync(Uri fixture)
    {
        using var client = new WorkspaceClient(fixture);
        var service = new ReceiptExports(client);
        var receipts = await client.GetAsync<ItemsResponse<ReceiptItem>>("/api/v2/receipts");
        var preview = await service.PreviewAsync([receipts.Items.Single().Id]);
        Require(preview.Count == 1 && preview.ReadyCount == (preview.NeedsConfirmation ? 0 : 1),
            "The selected receipt must expose evidence counts before exporting.");
        var incomplete = preview.NeedsConfirmation ? preview : new ReceiptExportPreview(new ReceiptExportDetails(
            preview.ReceiptIds.ToArray(), [], [new ReceiptExportIssue(receipts.Items.Single().Id, "隔离记录", "截图待补", null)], 1, 0));

        string root = Directory.CreateTempSubdirectory("xuzuo-receipt-export-").FullName;
        string destination = Path.Combine(root, "隔离发布记录.zip");
        try
        {
            await ExpectInvalidOperationAsync(() => service.SaveAsync(incomplete, destination));
            Require(!File.Exists(destination), "Evidence omissions need an explicit confirmation before file creation.");

            const string existing = "existing export";
            await File.WriteAllTextAsync(destination, existing);
            await ExpectInvalidOperationAsync(() => service.SaveAsync(preview, destination, allowMissing: preview.NeedsConfirmation));
            Require(await File.ReadAllTextAsync(destination) == existing, "Default export must preserve an existing file.");

            using var cancelled = new CancellationTokenSource();
            var cancelOnLastByte = new ExportProgress(value =>
            {
                if (value.BytesReceived == value.TotalBytes)
                    cancelled.Cancel();
            });
            try
            {
                await service.SaveAsync(preview, destination, allowMissing: preview.NeedsConfirmation, overwrite: true,
                    progress: cancelOnLastByte, cancellation: cancelled.Token);
                throw new InvalidOperationException("Cancellation should prevent the atomic rename.");
            }
            catch (OperationCanceledException) when (cancelled.IsCancellationRequested) { }
            Require(await File.ReadAllTextAsync(destination) == existing && Directory.GetFiles(root).Length == 1,
                "An interrupted export must preserve the old file and remove its partial download.");

            ReceiptExportProgress? last = null;
            long bytes = await service.SaveAsync(preview, destination, allowMissing: preview.NeedsConfirmation, overwrite: true,
                progress: new ExportProgress(value => last = value));
            Require(bytes == new FileInfo(destination).Length && last == new ReceiptExportProgress(bytes, bytes) &&
                Directory.GetFiles(root).Length == 1, "A completed archive must report all bytes and leave one ZIP.");
            using var zip = ZipFile.OpenRead(destination);
            Require(zip.GetEntry("发布清单.csv") is not null && zip.GetEntry("发布回执.html") is not null &&
                (zip.GetEntry("证据缺项.json") is not null) == (preview.MissingCount > 0) &&
                (zip.GetEntry("待完成事项.json") is not null) == (preview.PendingCount > 0),
                "The native ZIP must retain the server's receipt and any declared omissions.");
        }
        finally
        {
            Directory.Delete(root, recursive: true);
        }
    }

    private static async Task ExpectInvalidOperationAsync(Func<Task> action)
    {
        try { await action(); }
        catch (InvalidOperationException) { return; }
        throw new InvalidOperationException("An unconfirmed export should fail.");
    }

    private static void Require(bool condition, string message)
    {
        if (!condition)
            throw new InvalidOperationException(message);
    }

    private sealed class ExportProgress(Action<ReceiptExportProgress> report) : IProgress<ReceiptExportProgress>
    {
        public void Report(ReceiptExportProgress value) => report(value);
    }
}
