using System.Net;
using System.Security.Cryptography;
using System.Text;
using System.Text.Json;
using Xuzuo.Desktop;

internal static class ReleaseUpdateChecks
{
    private const string FileName = "XuzuoStudio-Setup-0.10.2-NativeRelease-x64.exe";
    private const string Download = "https://github.com/ZhangYHT/xuzuo-studio/releases/download/v0.10.2/" + FileName;
    private const string Cdn = "https://release-assets.githubusercontent.com/fixtures/installer";
    private static readonly byte[] Payload = Encoding.UTF8.GetBytes("Generated installer fixture, not an executable.");
    private static readonly string Sha256 = Convert.ToHexString(SHA256.HashData(Payload));

    internal static async Task VerifyAsync()
    {
        int requests = 0;
        Func<HttpRequestMessage, HttpResponseMessage> respond = _ => Metadata();
        using var http = new HttpClient(new Handler(request =>
        {
            Require(request.Method == HttpMethod.Get && request.Headers.Authorization is null &&
                !request.Headers.Contains("Cookie"), "Update requests must be anonymous GETs.");
            requests++;
            return respond(request);
        }));
        var client = new ReleaseUpdateClient(http);
        var model = new ReleaseUpdatesViewModel(client) { Installed = new Version(0, 9, 9) };
        Require(requests == 0 && model.CheckCommand.CanExecute(null), "The update check must be opt-in.");
        await model.CheckCommand.ExecuteAsync(null);
        Require(model.Update is { } && model.Update.Version == new Version(0, 10, 2) &&
                model.Update.Notes.AbsoluteUri.EndsWith("/releases/tag/v0.10.2"), "Numeric ordering and release notes are required.");
        Require(model.ReleaseNotes == "这次更新\n\n• 安装包已生成。", "Notes must be displayed directly as readable text.");
        var release = model.Update!;
        Require(await client.CheckAsync(release.Version, default) is null &&
            await client.CheckAsync(new Version(0, 11, 0), default) is null, "Same versions and downgrades are ignored.");
        Require(ReleaseUpdateClient.ParseVersion("0.06.21") is null &&
            ReleaseUpdateClient.ParseVersion("0.6.21.1") is null, "Only canonical three-part versions are supported.");
        respond = _ => Metadata(body: null);
        await model.CheckCommand.ExecuteAsync(null);
        Require(model.CanDownload && model.ReleaseNotes == "更新日志暂缺。", "Older releases may have no notes.");
        respond = _ => Metadata(body: new string('中', 13_000));
        await model.CheckCommand.ExecuteAsync(null);
        Require(model.CanDownload && model.ReleaseNotes.Length < 13_000 &&
            model.ReleaseNotes.EndsWith("完整日志可在 GitHub 查看。"), "Long notes should remain usable in the update panel.");
        foreach (var invalid in new Func<HttpResponseMessage>[]
        {
            () => Metadata(draft: true), () => Metadata(prerelease: true), () => Metadata(tag: "v0.10.2-rc.1"),
            () => Metadata(digest: "sha256:invalid"), () => Metadata(url: "https://invalid.example/installer.exe"),
            () => Metadata(name: FileName.Replace("NativeRelease", "NativeCandidate"))
        })
        {
            respond = _ => invalid();
            await model.CheckCommand.ExecuteAsync(null);
            Require(!model.HasUpdate && !model.CanDownload && model.Message.Length > 0,
                "Malformed, draft, prerelease and wrong-edition assets cannot be downloaded.");
        }
        respond = _ => new(HttpStatusCode.NotFound);
        await model.CheckCommand.ExecuteAsync(null);
        Require(model.Message.Contains("没有可公开访问"), "A private or unpublished feed must give a clear status.");
        respond = _ => new(HttpStatusCode.TooManyRequests);
        await model.CheckCommand.ExecuteAsync(null);
        Require(model.Message.Contains("限制访问"), "Rate limiting must remain distinguishable from no update.");

        string folder = Directory.CreateTempSubdirectory("xuzuo-update-").FullName;
        try
        {
            respond = request => request.RequestUri!.AbsoluteUri == Download ? Redirect(Cdn)
                : new(HttpStatusCode.OK) { Content = new ByteArrayContent(new byte[Payload.Length]) };
            await ExpectInvalidAsync(() => client.DownloadAsync(release, folder, default));
            Require(!Directory.EnumerateFileSystemEntries(folder).Any(), "A hash mismatch must remove the partial file.");
            respond = _ => Redirect("https://invalid.example/installer.exe");
            await ExpectInvalidAsync(() => client.DownloadAsync(release, folder, default));
            Require(!Directory.EnumerateFileSystemEntries(folder).Any(), "An untrusted redirect must never produce a file.");
            respond = request => request.RequestUri!.AbsoluteUri == Download ? Redirect(Cdn)
                : new(HttpStatusCode.OK) { Content = new ByteArrayContent(Payload) };
            string path = await client.DownloadAsync(release, folder, default);
            Require(path == Path.Combine(folder, FileName) && File.ReadAllBytes(path).SequenceEqual(Payload),
                "Only the verified installer should be saved under its official name.");
            if (OperatingSystem.IsWindows())
                Require(File.ReadAllText(path + ":Zone.Identifier").Contains("ZoneId=3"),
                    "Windows should retain Mark of the Web for the downloaded installer.");
            int before = requests;
            try { await client.DownloadAsync(release, folder, default); }
            catch (InvalidOperationException) when (requests == before) { return; }
            throw new InvalidOperationException("An existing file must remain untouched.");
        }
        finally { Directory.Delete(folder, recursive: true); }
    }

    private static HttpResponseMessage Metadata(bool draft = false, bool prerelease = false, string tag = "v0.10.2",
        string? digest = null, string url = Download, string name = FileName,
        string? body = "## 这次更新\n\n- 安装包已生成。") => new(HttpStatusCode.OK)
    {
        Content = new StringContent(JsonSerializer.Serialize(new
        {
            draft, prerelease, tag_name = tag, body,
            assets = new[] { new { name, state = "uploaded", digest = digest ?? "sha256:" + Sha256,
                size = Payload.Length, browser_download_url = url } }
        }))
    };

    private static HttpResponseMessage Redirect(string url) => new(HttpStatusCode.Found)
    {
        Headers = { Location = new Uri(url) }
    };

    private static async Task ExpectInvalidAsync(Func<Task<string>> action)
    {
        try { await action(); }
        catch (InvalidDataException) { return; }
        throw new InvalidOperationException("An invalid download must be rejected.");
    }

    private static void Require(bool condition, string message)
    {
        if (!condition)
            throw new InvalidOperationException(message);
    }

    private sealed class Handler(Func<HttpRequestMessage, HttpResponseMessage> respond) : HttpMessageHandler
    {
        protected override Task<HttpResponseMessage> SendAsync(HttpRequestMessage request, CancellationToken cancellationToken) =>
            Task.FromResult(respond(request));
    }
}
