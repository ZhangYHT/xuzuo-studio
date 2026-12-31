namespace Xuzuo.Desktop;

internal sealed record UploadFile(string Path, string Name);

internal sealed record ImportReadProgress(bool Active, int Files, int TotalFiles, long Bytes, long TotalBytes, bool Cancelled);

internal sealed partial class WorkspaceClient
{
    public async Task<ImportPreview> PreviewImportAsync(IReadOnlyList<UploadFile> files, string key,
        CancellationToken cancellation = default)
    {
        // The desktop and local service share this machine. Send source paths instead of
        // buffering the whole selection as a multipart upload, so large videos have no
        // fixed 250 MB transport cap or a fixed three-minute upload timeout.
        var payload = new { Files = files.Select(file => new { file.Path, file.Name }).ToArray() };
        return await WriteAsync<ImportPreview>(HttpMethod.Post, "/api/v2/imports/local", payload,
            cancellation, Timeout.InfiniteTimeSpan);
    }

    public async Task<ImportReadProgress> GetImportProgressAsync(string key, CancellationToken cancellation = default)
    {
        return await GetAsync<ImportReadProgress>("/api/v2/imports/local/progress?key=" + Uri.EscapeDataString(key),
            cancellation);
    }

    public async Task<ActionResult> CancelImportAsync(string key, CancellationToken cancellation = default)
    {
        return await WriteAsync<ActionResult>(HttpMethod.Post, "/api/v2/imports/local/cancel",
            new { Key = key }, cancellation);
    }
}
