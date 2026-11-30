using System.Net;
using System.Net.Http.Headers;

namespace Xuzuo.Desktop;

internal sealed record UploadFile(string Path, string Name);

internal sealed partial class WorkspaceClient
{
    public async Task<ImportPreview> PreviewImportAsync(IReadOnlyList<UploadFile> files, string key)
    {
        string token = await GetWorkspaceTokenAsync();
        using var request = new HttpRequestMessage(HttpMethod.Post, new Uri(http.BaseAddress!, "/api/v2/imports"));
        using var multipart = new MultipartFormDataContent();
        request.Content = multipart;
        request.Headers.Add("X-Workspace-Token", token);
        request.Headers.Add("X-Import-Key", key);
        foreach (var file in files)
        {
            var part = new StreamContent(File.OpenRead(file.Path));
            multipart.Add(part);
            part.Headers.ContentDisposition = new ContentDispositionHeaderValue("form-data") { Name = "files", FileNameStar = file.Name };
            part.Headers.ContentType = new MediaTypeHeaderValue("application/octet-stream");
            part.Headers.Add("X-Source-Path", Uri.EscapeDataString(file.Path.Replace('\\', '/')));
        }

        using var uploadHttp = CreateClient(http.BaseAddress!, TimeSpan.FromMinutes(3));
        using var response = await uploadHttp.SendAsync(request);
        if (response.StatusCode == HttpStatusCode.Forbidden)
            workspaceToken = null;
        return await ReadAsync<ImportPreview>(response, CancellationToken.None);
    }
}
