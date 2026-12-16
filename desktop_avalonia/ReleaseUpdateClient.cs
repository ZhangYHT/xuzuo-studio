using System.Net;
using System.Security.Cryptography;
using System.Text.Json;
using System.Text.RegularExpressions;

namespace Xuzuo.Desktop;

internal sealed record ReleaseUpdate(Version Version, string FileName, long Size, string Sha256, Uri Notes, Uri Download,
    string NotesText);

internal enum ReleaseUpdateStage
{
    Downloading,
    Verifying,
}

internal sealed record ReleaseUpdateProgress(ReleaseUpdateStage Stage, long Bytes, long Total);

internal sealed class ReleaseUpdateClient
{
    private const string Repository = "ZhangYHT/xuzuo-studio";
    private const string Releases = "https://github.com/" + Repository + "/releases";
    private static readonly Uri Latest = new("https://api.github.com/repos/" + Repository + "/releases/latest");
    private const int MaxMetadataSize = 1024 * 1024;
    private const int MaxNotesLength = 12_000;
    private const long MaxInstallerSize = 512 * 1024 * 1024;
    private const int CopyBufferSize = 81_920;
    private static readonly Regex StableVersion = new(@"\A(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\z");
    private static readonly Regex Digest = new(@"\Asha256:[a-fA-F0-9]{64}\z");

    private static readonly HttpClient PublicHttp = new(new SocketsHttpHandler
    {
        AllowAutoRedirect = false,
        UseCookies = false,
        ConnectTimeout = TimeSpan.FromSeconds(10)
    }) { Timeout = Timeout.InfiniteTimeSpan };

    internal static ReleaseUpdateClient Public { get; } = new(PublicHttp);

    private readonly HttpClient http;
    private readonly HttpClient? proxyFreeHttp;
    private HttpClient? lazyProxyFreeHttp;

    /// <summary>The optional second client is the proxy-free retry path; tests inject it to avoid a real browser/network.</summary>
    internal ReleaseUpdateClient(HttpClient http, HttpClient? proxyFreeHttp = null)
    {
        this.http = http;
        this.proxyFreeHttp = proxyFreeHttp;
    }

    /// <summary>A client that mirrors the public handler but never consults the system proxy.</summary>
    private HttpClient ProxyFreeHttp
    {
        get
        {
            if (proxyFreeHttp is not null)
                return proxyFreeHttp;
            return lazyProxyFreeHttp ??= new HttpClient(new SocketsHttpHandler
            {
                AllowAutoRedirect = false,
                UseCookies = false,
                UseProxy = false,
                ConnectTimeout = TimeSpan.FromSeconds(10)
            }) { Timeout = Timeout.InfiniteTimeSpan };
        }
    }

    /// <summary>Per-user cache that only receives installers matching a published release asset.</summary>
    internal static string UpdateCacheRoot => Path.Combine(
        Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData), "XuzuoStudio", "updates");

    internal static string DownloadFolder(Version version) => Path.Combine(UpdateCacheRoot, version.ToString());

    internal static Version? ParseVersion(string? value) =>
        value is not null && StableVersion.IsMatch(value) && Version.TryParse(value, out var version) ? version : null;

    // A null result means GitHub reported a stable release at or below the installed version.
    internal async Task<ReleaseUpdate?> CheckAsync(Version installed, CancellationToken cancellation)
    {
        using var deadline = CancellationTokenSource.CreateLinkedTokenSource(cancellation);
        deadline.CancelAfter(TimeSpan.FromSeconds(20));
        HttpRequestMessage RequestLatest()
        {
            var request = Request(Latest);
            request.Headers.Accept.ParseAdd("application/vnd.github+json");
            return request;
        }
        using var response = await SendWithFallbackAsync(RequestLatest, HttpCompletionOption.ResponseHeadersRead,
            deadline.Token);
        if (response.StatusCode == HttpStatusCode.NotFound)
            throw new InvalidOperationException("暂时没有可公开访问的正式发行。");
        if (response.StatusCode is HttpStatusCode.Forbidden or HttpStatusCode.TooManyRequests)
            throw new InvalidOperationException("GitHub 暂时限制访问，请稍后再试。");
        response.EnsureSuccessStatusCode();
        await response.Content.LoadIntoBufferAsync(MaxMetadataSize, deadline.Token);
        using var stream = await response.Content.ReadAsStreamAsync(deadline.Token);
        using var document = await JsonDocument.ParseAsync(stream, cancellationToken: deadline.Token);
        var release = document.RootElement;
        if (release.ValueKind != JsonValueKind.Object ||
            !release.TryGetProperty("draft", out var draft) || draft.ValueKind != JsonValueKind.False ||
            !release.TryGetProperty("prerelease", out var prerelease) || prerelease.ValueKind != JsonValueKind.False ||
            ReadString(release, "tag_name") is not { } tag || !tag.StartsWith('v') ||
            ParseVersion(tag[1..]) is not { } version)
            throw new InvalidDataException("GitHub 返回的正式发行信息无效。");
        if (version <= installed)
            return null;

        string fileName = $"XuzuoStudio-Setup-{version}-NativeRelease-x64.exe";
        var download = new Uri($"{Releases}/download/{tag}/{fileName}");
        if (release.TryGetProperty("assets", out var assets) && assets.ValueKind == JsonValueKind.Array)
        {
            var matching = assets.EnumerateArray().Where(item => ReadString(item, "name") == fileName).ToArray();
            if (matching is [var asset] && ReadString(asset, "state") == "uploaded" &&
                ReadString(asset, "browser_download_url") == download.AbsoluteUri &&
                ReadString(asset, "digest") is { } digest && Digest.IsMatch(digest) &&
                asset.TryGetProperty("size", out var size) && size.ValueKind == JsonValueKind.Number &&
                size.TryGetInt64(out long length) && length is > 0 and <= MaxInstallerSize)
                return new(version, fileName, length, digest[7..], new Uri($"{Releases}/tag/{tag}"), download,
                    FormatNotes(ReadString(release, "body")));
        }
        throw new InvalidDataException($"发现正式版 {version}，但安装包或校验信息不完整。");
    }

    // The verified file is reused when a retry follows an interrupted install or download.
    internal async Task<string> DownloadAsync(ReleaseUpdate release, string folder, Action<ReleaseUpdateProgress>? progress,
        CancellationToken cancellation)
    {
        Directory.CreateDirectory(folder);
        string finalPath = Path.Combine(folder, release.FileName);
        if (File.Exists(finalPath))
        {
            try
            {
                await VerifyFileAsync(finalPath, release, progress, cancellation);
                return finalPath;
            }
            catch (InvalidDataException)
            {
                // A stale or modified cache entry can never be executed.
                File.Delete(finalPath);
            }
        }
        using var deadline = CancellationTokenSource.CreateLinkedTokenSource(cancellation);
        deadline.CancelAfter(TimeSpan.FromMinutes(10));
        var token = deadline.Token;
        using var response = await OpenDownloadAsync(release.Download, token);
        response.EnsureSuccessStatusCode();
        if (response.Content.Headers.ContentLength is long length && length != release.Size)
            throw new InvalidDataException("安装包大小与发行记录不符。");

        string temporary = Path.Combine(folder, $".xuzuo-update-{Guid.NewGuid():N}.part");
        await using var source = await response.Content.ReadAsStreamAsync(token);
        var output = new FileStream(temporary, FileMode.CreateNew, FileAccess.Write, FileShare.None, CopyBufferSize, useAsync: true);
        try
        {
            await using (output)
            {
                long written = 0;
                byte[] buffer = new byte[CopyBufferSize];
                int read;
                while ((read = await source.ReadAsync(buffer, token)) != 0)
                {
                    written += read;
                    if (written > release.Size)
                        throw new InvalidDataException("安装包大小与发行记录不符。");
                    progress?.Invoke(new(ReleaseUpdateStage.Downloading, written, release.Size));
                    await output.WriteAsync(buffer.AsMemory(0, read), token);
                }
                if (written != release.Size)
                    throw new InvalidDataException("安装包大小与发行记录不符。");
            }
            await VerifyFileAsync(temporary, release, progress, token);
            // Retain Windows' normal internet-download treatment for this unsigned installer.
            if (OperatingSystem.IsWindows())
                await File.WriteAllTextAsync(temporary + ":Zone.Identifier", "[ZoneTransfer]\r\nZoneId=3\r\n", token);
            token.ThrowIfCancellationRequested();
            File.Move(temporary, finalPath);
            return finalPath;
        }
        finally
        {
            try { File.Delete(temporary); }
            catch (Exception error) when (error is IOException or UnauthorizedAccessException) { }
        }
    }

    /// <summary>Re-hash the installer from disk immediately before it is handed to the installer.</summary>
    internal async Task VerifyFileAsync(string path, ReleaseUpdate release, Action<ReleaseUpdateProgress>? progress,
        CancellationToken cancellation)
    {
        await using var stream = new FileStream(path, FileMode.Open, FileAccess.Read, FileShare.Read, CopyBufferSize, useAsync: true);
        using var hash = IncrementalHash.CreateHash(HashAlgorithmName.SHA256);
        long readTotal = 0;
        byte[] buffer = new byte[CopyBufferSize];
        int read;
        while ((read = await stream.ReadAsync(buffer, cancellation)) != 0)
        {
            readTotal += read;
            if (readTotal > release.Size)
                throw new InvalidDataException("安装包大小与发行记录不符。");
            hash.AppendData(buffer, 0, read);
            progress?.Invoke(new(ReleaseUpdateStage.Verifying, readTotal, release.Size));
        }
        if (readTotal != release.Size || !Convert.ToHexString(hash.GetHashAndReset())
                .Equals(release.Sha256, StringComparison.OrdinalIgnoreCase))
            throw new InvalidDataException("安装包未通过 SHA-256 校验。");
    }

    private async Task<HttpResponseMessage> OpenDownloadAsync(Uri uri, CancellationToken cancellation)
    {
        for (int redirects = 0; redirects <= 3; redirects++)
        {
            Uri current = uri;
            var response = await SendWithFallbackAsync(() => Request(current),
                HttpCompletionOption.ResponseHeadersRead, cancellation);
            if (response.StatusCode is not (HttpStatusCode.MovedPermanently or HttpStatusCode.Found or
                HttpStatusCode.SeeOther or HttpStatusCode.TemporaryRedirect or HttpStatusCode.PermanentRedirect))
                return response;
            var location = response.Headers.Location;
            response.Dispose();
            if (location is not { IsAbsoluteUri: true, Scheme: "https", IsDefaultPort: true, UserInfo: "" } ||
                location.Host is not ("release-assets.githubusercontent.com" or "objects.githubusercontent.com"))
                break;
            uri = location;
        }
        throw new InvalidDataException("安装包下载地址校验失败。");
    }

    /// <summary>
    /// Sends one request through the configured client. A transport-level failure (TLS/certificate/proxy)
    /// is retried exactly once with UseProxy=false so a local intercepting proxy cannot be
    /// the sole reason an update fails. On a normal response no second request is ever made. When both paths
    /// fail, the real reasons of both failures are preserved in the thrown exception.
    /// </summary>
    private async Task<HttpResponseMessage> SendWithFallbackAsync(Func<HttpRequestMessage> requestFactory,
        HttpCompletionOption completion, CancellationToken cancellation)
    {
        HttpResponseMessage response;
        try
        {
            using var request = requestFactory();
            response = await http.SendAsync(request, completion, cancellation);
        }
        catch (HttpRequestException primaryError)
        {
            // A request message cannot be sent twice, so build a fresh one for the retry.
            using var retry = requestFactory();
            try
            {
                response = await ProxyFreeHttp.SendAsync(retry, completion, cancellation);
            }
            catch (HttpRequestException fallbackError)
            {
                throw new HttpRequestException(
                    "连接 GitHub 失败：" + Describe(primaryError) +
                    "；已绕过系统代理重试但仍然失败：" + Describe(fallbackError),
                    new AggregateException(primaryError, fallbackError));
            }
        }
        return response;
    }

    /// <summary>Include TLS/certificate/network inner errors in the message, not only the outer wrapper text.</summary>
    private static string Describe(Exception error)
    {
        var parts = new List<string>();
        for (Exception? current = error; current is not null && parts.Count < 8; current = current.InnerException)
            if (!string.IsNullOrWhiteSpace(current.Message) && !parts.Contains(current.Message))
                parts.Add(current.Message);
        return string.Join("；", parts);
    }

    private static HttpRequestMessage Request(Uri uri)
    {
        var request = new HttpRequestMessage(HttpMethod.Get, uri);
        request.Headers.UserAgent.ParseAdd("XuzuoStudio-Update");
        return request;
    }

    private static string FormatNotes(string? body)
    {
        string notes = body?.Trim() ?? "";
        if (notes.Length > MaxNotesLength)
            notes = notes[..MaxNotesLength].TrimEnd() + "\n\n… 完整日志可在 GitHub 查看。";
        notes = Regex.Replace(notes, @"(?m)^ {0,3}#{1,6}[ \t]+", "");
        return Regex.Replace(notes, @"(?m)^([-*+])[ \t]+", "• ");
    }

    private static string? ReadString(JsonElement item, string name) =>
        item.ValueKind == JsonValueKind.Object && item.TryGetProperty(name, out var value) &&
        value.ValueKind == JsonValueKind.String ? value.GetString() : null;
}
