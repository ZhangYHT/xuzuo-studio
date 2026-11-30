using System.Net;
using System.Text;
using System.Text.Json;

namespace Xuzuo.Desktop;

internal sealed record ReceiptExportIssue(string ReceiptId, string? Title, string Reason, string? File);
internal sealed record ReceiptExportDetails(string[] ReceiptIds, ReceiptExportIssue[] Missing, ReceiptExportIssue[] Pending,
    int Count, int ReadyCount);
internal sealed record ReceiptExportProgress(long BytesReceived, long TotalBytes);

internal sealed class ReceiptExportPreview(ReceiptExportDetails details)
{
    internal IReadOnlyList<string> ReceiptIds { get; } = Array.AsReadOnly((string[])details.ReceiptIds.Clone());
    public int Count => details.Count;
    public int ReadyCount => details.ReadyCount;
    public int MissingCount => details.Missing.Length;
    public int PendingCount => details.Pending.Length;
    public bool NeedsConfirmation => MissingCount > 0 || PendingCount > 0;
    public string ConfirmationText
    {
        get
        {
            string detailsText = string.Join("\n", details.Missing.Concat(details.Pending).Take(4).Select(issue =>
                $"{(string.IsNullOrWhiteSpace(issue.Title) ? "未填写标题" : issue.Title)} · {issue.Reason}"));
            return $"所选 {Count} 条记录中，{Count - ReadyCount} 条有缺项。共缺少 {MissingCount} 项文件，{PendingCount} 项信息待补。\n\n" +
                $"{detailsText}\n\n导出时会把现有内容和缺项清单一起打包。";
        }
    }
}

internal sealed class ReceiptExports(WorkspaceClient client)
{
    public async Task<ReceiptExportPreview> PreviewAsync(IEnumerable<string> receiptIds, CancellationToken cancellation = default)
    {
        var selected = receiptIds.Distinct(StringComparer.Ordinal).ToArray();
        if (selected.Length == 0 || selected.Any(string.IsNullOrWhiteSpace))
            throw new InvalidOperationException("请选择要导出的发布记录。");
        var details = await client.WriteAsync<ReceiptExportDetails>(HttpMethod.Post, "/api/v2/exports/preview",
            new { ReceiptIds = selected }, cancellation);
        if (details.Count != selected.Length || details.ReceiptIds.Length != selected.Length
            || !selected.ToHashSet(StringComparer.Ordinal).SetEquals(details.ReceiptIds))
            throw new InvalidOperationException("导出预览所含记录已变化，请重新选择。");
        return new ReceiptExportPreview(details);
    }

    public async Task<long> SaveAsync(ReceiptExportPreview preview, string localDestination,
        bool allowMissing = false, bool overwrite = false, IProgress<ReceiptExportProgress>? progress = null,
        CancellationToken cancellation = default)
    {
        if (preview.NeedsConfirmation && !allowMissing)
            throw new InvalidOperationException("请先确认将缺项清单一起打包。");

        string target = Path.GetFullPath(localDestination);
        string? directory = Path.GetDirectoryName(target);
        if (directory is null || !Path.GetExtension(target).Equals(".zip", StringComparison.OrdinalIgnoreCase))
            throw new InvalidOperationException("请选择要保存的 ZIP 文件路径。");
        if (!overwrite && File.Exists(target))
            throw new InvalidOperationException("同名 ZIP 已存在，请更换文件名或选择覆盖。");

        string partial = Path.Combine(directory, $".xuzuo-export-{Guid.NewGuid():N}.tmp");
        bool ownsPartial = false;
        try
        {
            cancellation.ThrowIfCancellationRequested();
            long bytes;
            await using (var stream = new FileStream(partial, FileMode.CreateNew, FileAccess.Write, FileShare.None,
                                                       128 * 1024, FileOptions.Asynchronous | FileOptions.SequentialScan))
            {
                ownsPartial = true;
                bytes = await client.StreamReceiptZipAsync(preview.ReceiptIds, preview.NeedsConfirmation && allowMissing,
                    stream, progress, cancellation);
                await stream.FlushAsync(cancellation);
            }
            cancellation.ThrowIfCancellationRequested();
            File.Move(partial, target, overwrite);
            ownsPartial = false;
            return bytes;
        }
        catch (IOException error) when (!overwrite && File.Exists(target))
        {
            throw new InvalidOperationException("同名 ZIP 已出现，请重新选择保存位置。", error);
        }
        catch (Exception error) when (error is IOException or UnauthorizedAccessException)
        {
            throw new InvalidOperationException("ZIP 文件未保存。请检查目标文件夹权限、磁盘空间或其他程序占用。", error);
        }
        finally
        {
            if (ownsPartial)
            {
                try { File.Delete(partial); }
                catch (Exception error) when (error is IOException or UnauthorizedAccessException) { }
            }
        }
    }
}

internal sealed partial class WorkspaceClient
{
    internal async Task<long> StreamReceiptZipAsync(IReadOnlyList<string> receiptIds, bool allowMissing, Stream destination,
        IProgress<ReceiptExportProgress>? progress, CancellationToken cancellation)
    {
        string token = await GetWorkspaceTokenAsync(cancellation);
        using var request = new HttpRequestMessage(HttpMethod.Post, "/api/v2/exports")
        {
            Content = new StringContent(JsonSerializer.Serialize(new { ReceiptIds = receiptIds, AllowMissing = allowMissing }, Json),
                Encoding.UTF8, "application/json")
        };
        request.Headers.Add("X-Workspace-Token", token);
        using var download = CreateClient(http.BaseAddress!, Timeout.InfiniteTimeSpan);
        using var limit = CancellationTokenSource.CreateLinkedTokenSource(cancellation);
        limit.CancelAfter(TimeSpan.FromMinutes(5));
        try
        {
            using var response = await download.SendAsync(request, HttpCompletionOption.ResponseHeadersRead, limit.Token);
            if (response.StatusCode == HttpStatusCode.Forbidden)
                workspaceToken = null;
            if (!response.IsSuccessStatusCode)
                throw await ReadFailureAsync(response, limit.Token);
            if (response.Content.Headers.ContentType?.MediaType != "application/zip"
                || response.Content.Headers.ContentLength is not long length || length <= 0)
                throw new InvalidOperationException("本机服务返回的 ZIP 文件格式不完整。");

            await using var source = await response.Content.ReadAsStreamAsync(limit.Token);
            return await CopyArchiveAsync(source, destination, length, progress, limit.Token);
        }
        catch (OperationCanceledException error) when (!cancellation.IsCancellationRequested)
        {
            throw new InvalidOperationException("生成或保存 ZIP 超时，可减少选中的记录后重试。", error);
        }
    }

    private static async Task<long> CopyArchiveAsync(Stream source, Stream destination, long length,
        IProgress<ReceiptExportProgress>? progress, CancellationToken cancellation)
    {
        byte[] buffer = new byte[128 * 1024];
        long received = 0, reported = 0;
        progress?.Report(new ReceiptExportProgress(0, length));
        while (received < length)
        {
            int count;
            try
            {
                count = await source.ReadAsync(buffer.AsMemory(0, (int)Math.Min(buffer.Length, length - received)), cancellation);
            }
            catch (IOException error)
            {
                throw new InvalidOperationException("ZIP 下载中断，文件未保存。", error);
            }
            if (count == 0)
                throw new InvalidOperationException("ZIP 下载不完整，文件未保存。");
            await destination.WriteAsync(buffer.AsMemory(0, count), cancellation);
            received += count;
            if (received - reported >= 1024 * 1024 || received == length)
            {
                progress?.Report(new ReceiptExportProgress(received, length));
                reported = received;
            }
        }
        return received;
    }
}
