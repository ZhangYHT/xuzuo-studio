using System.Net;
using System.Security.Authentication;
using System.Security.Cryptography;
using System.Text;
using System.Text.Json;
using Xuzuo.Desktop;

internal static class ReleaseUpdateChecks
{
    private const string FileName = "XuzuoStudio-Setup-0.10.2-NativeRelease-x64.exe";
    private const string Download = "https://github.com/ZhangYHT/xuzuo-studio/releases/download/v0.10.2/" + FileName;
    private const string Cdn = "https://release-assets.githubusercontent.com/fixtures/installer";
    private static readonly byte[] Payload = Enumerable.Range(0, 300_000).Select(index => (byte)(index * 31 + 7)).ToArray();
    private static readonly string Sha256 = Convert.ToHexString(SHA256.HashData(Payload));

    internal static async Task VerifyAsync()
    {
        await VerifyClientAsync();
        await VerifyViewModelAsync();
        await VerifyProxyFallbackAsync();
        await VerifyManualDownloadAsync();
        await VerifyBackgroundChecksAsync();
        VerifySupervisedBridge();
        Console.WriteLine("release update checks passed");
    }

    private static async Task VerifyClientAsync()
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
        Require(requests == 0, "Constructing the updater must not contact the network.");
        var release = await client.CheckAsync(new Version(0, 9, 9), default) ??
            throw new InvalidOperationException("A stable newer release must be reported.");
        Require(release.Version == new Version(0, 10, 2) && release.Notes.AbsoluteUri.EndsWith("/releases/tag/v0.10.2") &&
            release.Size == Payload.Length && release.Sha256 == Sha256 &&
            release.Download.AbsoluteUri == Download, "Released asset metadata must be validated.");
        Require(await client.CheckAsync(release.Version, default) is null &&
            await client.CheckAsync(new Version(0, 11, 0), default) is null, "Same versions and downgrades are ignored.");
        Require(ReleaseUpdateClient.ParseVersion("0.06.21") is null &&
            ReleaseUpdateClient.ParseVersion("0.6.21.1") is null, "Only canonical three-part versions are supported.");

        respond = _ => Metadata(body: null);
        Require((await client.CheckAsync(new Version(0, 9, 9), default))!.NotesText.Length == 0,
            "Releases without notes must remain installable.");
        respond = _ => Metadata(body: new string('中', 13_000));
        Require((await client.CheckAsync(new Version(0, 9, 9), default))!.NotesText is { Length: < 13_000 } notes &&
            notes.EndsWith("完整日志可在 GitHub 查看。"), "Long notes must remain usable in the update panel.");
        respond = _ => Metadata(body: "## 这次更新\n\n- 安装包已生成。");
        Require((await client.CheckAsync(new Version(0, 9, 9), default))!.NotesText == "这次更新\n\n• 安装包已生成。",
            "Notes must be displayed directly as readable text.");

        foreach (var invalid in new Func<HttpResponseMessage>[]
        {
            () => Metadata(draft: true), () => Metadata(prerelease: true), () => Metadata(tag: "v0.10.2-rc.1"),
            () => Metadata(digest: "sha256:invalid"), () => Metadata(url: "https://invalid.example/installer.exe"),
            () => Metadata(name: FileName.Replace("NativeRelease", "NativeCandidate")), () => Metadata(size: 0),
            () => Metadata(size: 600L * 1024 * 1024)
        })
        {
            respond = _ => invalid();
            await ExpectInvalidAsync(() => client.CheckAsync(new Version(0, 9, 9), default),
                "Malformed, draft, prerelease and wrong-edition assets cannot be offered.");
        }
        respond = _ => new(HttpStatusCode.NotFound);
        await ExpectMessageAsync(() => client.CheckAsync(new Version(0, 9, 9), default), "没有可公开访问",
            "A private or unpublished feed must give a clear status.");
        respond = _ => new(HttpStatusCode.TooManyRequests);
        await ExpectMessageAsync(() => client.CheckAsync(new Version(0, 9, 9), default), "限制访问",
            "Rate limiting must remain distinguishable from no update.");

        string folder = Directory.CreateTempSubdirectory("xuzuo-update-").FullName;
        try
        {
            var progress = new List<ReleaseUpdateProgress>();
            respond = request => request.RequestUri!.AbsoluteUri == Download
                ? new(HttpStatusCode.Found) { Headers = { Location = new Uri(Cdn) } }
                : new(HttpStatusCode.OK) { Content = new ByteArrayContent(new byte[Payload.Length]) };
            await ExpectInvalidAsync(() => client.DownloadAsync(release, folder, progress.Add, default),
                "A hash mismatch must remove the partial file.");
            Require(!Directory.EnumerateFileSystemEntries(folder).Any(), "A hash mismatch must remove the partial file.");

            respond = _ => Redirect("https://invalid.example/installer.exe");
            await ExpectInvalidAsync(() => client.DownloadAsync(release, folder, null, default),
                "An untrusted redirect must never produce a file.");
            Require(!Directory.EnumerateFileSystemEntries(folder).Any(), "An untrusted redirect must never produce a file.");

            progress.Clear();
            respond = request => request.RequestUri!.AbsoluteUri == Download
                ? new(HttpStatusCode.Found) { Headers = { Location = new Uri(Cdn) } }
                : DownloadResponse();
            string path = await client.DownloadAsync(release, folder, progress.Add, default);
            Require(path == Path.Combine(folder, FileName) && File.ReadAllBytes(path).SequenceEqual(Payload),
                "Only the verified installer should be saved under its official name.");
            if (OperatingSystem.IsWindows())
                Require(File.ReadAllText(path + ":Zone.Identifier").Contains("ZoneId=3"),
                    "Windows should retain Mark of the Web for the downloaded installer.");
            var downloads = progress.Where(item => item.Stage == ReleaseUpdateStage.Downloading).ToArray();
            var verifying = progress.Where(item => item.Stage == ReleaseUpdateStage.Verifying).ToArray();
            Require(downloads.Length >= 2 && downloads[^1].Bytes == Payload.Length &&
                downloads.Zip(downloads.Skip(1)).All(pair => pair.Second.Bytes >= pair.First.Bytes) &&
                downloads.All(item => item.Total == Payload.Length),
                "Download progress must come from the real HTTP stream and grow with the received bytes.");
            Require(verifying.Length >= 2 && verifying[^1].Bytes == Payload.Length &&
                verifying.Zip(verifying.Skip(1)).All(pair => pair.Second.Bytes >= pair.First.Bytes),
                "SHA-256 verification must report the bytes actually hashed.");
            Require(progress[0].Stage == ReleaseUpdateStage.Downloading &&
                progress[^1].Stage == ReleaseUpdateStage.Verifying,
                "Download and verification must be distinct stages.");

            int before = requests;
            Require(await client.DownloadAsync(release, folder, null, default) == path && requests == before,
                "An already verified installer must be reused without downloading again.");

            await File.WriteAllBytesAsync(path, Payload[..^1]);
            await ExpectInvalidAsync(() => client.VerifyFileAsync(path, release, null, default),
                "A modified installer must never pass verification.");
            int mismatched = requests;
            Require(await client.DownloadAsync(release, folder, null, default) == path &&
                requests > mismatched && File.ReadAllBytes(path).SequenceEqual(Payload),
                "A modified cached installer must be replaced before it can be installed.");
        }
        finally { Directory.Delete(folder, recursive: true); }
    }

    private static async Task VerifyViewModelAsync()
    {
        using var http = new HttpClient(new Handler(_ => Metadata()));
        var client = new ReleaseUpdateClient(http);
        var model = new ReleaseUpdatesViewModel(client, new MemoryUpdatePreferences());
        Require(model.CheckCommand.CanExecute(null) == false, "The check waits for the installed version.");
        model.Installed = new Version(0, 9, 9);
        Require(model.CheckCommand.CanExecute(null) && !model.HasUpdate && !model.CanInstall,
            "A fresh settings page must not claim an update before it checks.");
        await model.CheckCommand.ExecuteAsync(null);
        Require(model.Phase == ReleaseUpdatePhase.Available && model.Update?.Version == new Version(0, 10, 2) &&
            model.HasUnseenUpdate && model.CanInstall && model.CanSkip, "A manual check must surface the update.");
        var release = model.Update!;
        model.Update = release with { NotesText = "" };
        Require(model.ReleaseNotes == "更新日志暂缺。", "The update page must fall back when notes are absent.");
        model.Update = release;

        var preferences = new MemoryUpdatePreferences();
        string folder = Directory.CreateTempSubdirectory("xuzuo-update-ui-").FullName;
        try
        {
            int downloadRequests = 0;
            var respond = (HttpRequestMessage request) =>
            {
                if (request.RequestUri!.AbsoluteUri == Download)
                {
                    downloadRequests++;
                    return new HttpResponseMessage(HttpStatusCode.Found) { Headers = { Location = new Uri(Cdn) } };
                }
                downloadRequests++;
                return DownloadResponse();
            };
            using var downloadHttp = new HttpClient(new Handler(respond));
            var downloadClient = new ReleaseUpdateClient(downloadHttp);
            string? launched = null;
            var progressEvents = new List<double>();
            var details = new List<string>();
            var ui = new ReleaseUpdatesViewModel(downloadClient, preferences, _ => folder)
            {
                Installed = new Version(0, 9, 9),
                Update = release,
                InstallRequest = (path, _) => { launched = path; return Task.FromResult(true); },
            };
            ui.PropertyChanged += (_, args) =>
            {
                if (args.PropertyName == nameof(ReleaseUpdatesViewModel.ProgressPercent))
                    progressEvents.Add(ui.ProgressPercent);
                if (args.PropertyName == nameof(ReleaseUpdatesViewModel.ProgressDetail) && ui.ProgressDetail.Length > 0)
                    details.Add(ui.ProgressDetail);
            };
            Require(ui.InstallCommand.CanExecute(null) && ui.PrimaryActionLabel == "下载并安装更新",
                "The one-click install action must be offered for the update.");
            await ui.InstallCommand.ExecuteAsync(null);
            Require(ui.Phase == ReleaseUpdatePhase.Installing && launched is not null &&
                Path.GetFileName(launched) == FileName && File.ReadAllBytes(launched).SequenceEqual(Payload),
                "The verified installer must be handed to the launcher after it was downloaded.");
            Require(progressEvents.Count >= 2 && progressEvents.Any(value => value > 0) &&
                progressEvents.All(value => value is >= 0 and <= 100) && progressEvents.Contains(100),
                "The update page must expose a real, bounded percentage while downloading.");
            Require(details.Any(text => text.Contains(" / ") && text.Contains('%') == false &&
                (text.Contains("MB") || text.Contains("KB") || text.Contains("B"))),
                "The update page must show downloaded and total size.");

            // A failed hand-off keeps the verified installer for a retry without downloading it again.
            int requestsBeforeRetry = downloadRequests;
            launched = null;
            var retry = new ReleaseUpdatesViewModel(downloadClient, preferences, _ => folder)
            {
                Installed = new Version(0, 9, 9),
                Update = release,
                InstallRequest = (_, _) => Task.FromResult(false),
            };
            await retry.InstallCommand.ExecuteAsync(null);
            Require(retry.Phase == ReleaseUpdatePhase.Failed && retry.Message.Length > 0 &&
                requestsBeforeRetry == downloadRequests, "A failed install must be retryable without downloading again.");
            retry.InstallRequest = (path, _) => { launched = path; return Task.FromResult(true); };
            await retry.InstallCommand.ExecuteAsync(null);
            Require(retry.Phase == ReleaseUpdatePhase.Installing && launched is not null, "Retrying must reuse the verified installer.");

            // A payload that does not match the published digest is never launched.
            using var badHttp = new HttpClient(new Handler(request => request.RequestUri!.AbsoluteUri == Download
                ? new HttpResponseMessage(HttpStatusCode.Found) { Headers = { Location = new Uri(Cdn) } }
                : new HttpResponseMessage(HttpStatusCode.OK) { Content = new ByteArrayContent(new byte[Payload.Length]) }));
            var badModel = new ReleaseUpdatesViewModel(new ReleaseUpdateClient(badHttp), preferences, _ => folder)
            {
                Installed = new Version(0, 9, 9),
                Update = release,
                InstallRequest = (_, _) => { throw new InvalidOperationException("An unverified installer was launched."); },
            };
            await badModel.InstallCommand.ExecuteAsync(null);
            Require(badModel.Phase == ReleaseUpdatePhase.Failed && badModel.Message.Length > 0,
                "A payload with the wrong SHA-256 must fail instead of being launched.");
        }
        finally { Directory.Delete(folder, recursive: true); }

        // Skip and remind-later are remembered per user and only suppress automatic notifications.
        var cancelled = new ReleaseUpdatesViewModel(client, preferences);
        cancelled.Installed = new Version(0, 9, 9);
        cancelled.Update = release;
        cancelled.SkipVersionCommand.Execute(null);
        Require(preferences.SkippedVersion == release.Version && cancelled.Phase == ReleaseUpdatePhase.Skipped &&
            cancelled.HasUpdate && cancelled.CanInstall, "Skipping a version must keep the manual install path.");
        await cancelled.CheckCommand.ExecuteAsync(null);
        Require(cancelled.Phase == ReleaseUpdatePhase.Available, "A manual check is an explicit request for the update.");
        cancelled.RemindLaterCommand.Execute(null);
        Require(preferences.Reminder is { Version: var reminded } && reminded == release.Version &&
            cancelled.Phase == ReleaseUpdatePhase.Postponed, "Remind-later must be persisted with a future time.");
        var toggled = new ReleaseUpdatesViewModel(client, preferences);
        Require(toggled.AutoCheckEnabled, "Automatic checks are enabled by default.");
        toggled.AutoCheckEnabled = false;
        Require(!preferences.AutoCheck && !new ReleaseUpdatesViewModel(client, preferences).AutoCheckEnabled,
            "The automatic check switch must be persisted for the next start.");
    }

    private static async Task VerifyProxyFallbackAsync()
    {
        // A healthy primary transport must never cause a second request.
        int healthy = 0;
        using var healthyHttp = new HttpClient(new Handler(_ => { healthy++; return Metadata(); }));
        var healthyClient = new ReleaseUpdateClient(healthyHttp);
        Require(await healthyClient.CheckAsync(new Version(0, 9, 9), default) is not null && healthy == 1,
            "A healthy transport must answer with a single request and no proxy-free retry.");

        // A TLS/proxy failure on the primary request falls back to exactly one proxy-free request.
        int primary = 0;
        int fallback = 0;
        const string api = "https://api.github.com/repos/ZhangYHT/xuzuo-studio/releases/latest";
        using var proxyHttp = new HttpClient(new Handler(_ =>
        {
            primary++;
            throw new HttpRequestException("系统代理的 TLS 中间人导致证书校验失败",
                new AuthenticationException("The remote certificate is invalid because of errors in the certificate chain."));
        }));
        using var directHttp = new HttpClient(new Handler(request =>
        {
            fallback++;
            Require(request.RequestUri!.AbsoluteUri == api, "The proxy-free retry must hit the same release API.");
            return Metadata();
        }));
        var client = new ReleaseUpdateClient(proxyHttp, directHttp);
        var release = await client.CheckAsync(new Version(0, 9, 9), default) ??
            throw new InvalidOperationException("The proxy-free retry must surface the published release.");
        Require(release.Version == new Version(0, 10, 2) && primary == 1 && fallback == 1,
            "A proxy/TLS failure must be retried once with proxy disabled.");

        // The download request uses the same fallback path.
        int downloadPrimary = 0;
        int downloadFallback = 0;
        using var downloadProxy = new HttpClient(new Handler(_ =>
        {
            downloadPrimary++;
            throw new HttpRequestException("系统代理无法下载安装包", new AuthenticationException("证书不受信任"));
        }));
        using var downloadDirect = new HttpClient(new Handler(_ =>
        {
            downloadFallback++;
            return DownloadResponse();
        }));
        string folder = Directory.CreateTempSubdirectory("xuzuo-fallback-").FullName;
        try
        {
            string path = await new ReleaseUpdateClient(downloadProxy, downloadDirect)
                .DownloadAsync(release, folder, null, default);
            Require(File.ReadAllBytes(path).SequenceEqual(Payload) && downloadPrimary == 1 && downloadFallback == 1,
                "A TLS failure while downloading must fall back to the proxy-free client once.");
        }
        finally { Directory.Delete(folder, recursive: true); }

        // When both paths fail, both low-level reasons must survive in the thrown exception.
        int bothPrimary = 0;
        int bothFallback = 0;
        using var bothProxy = new HttpClient(new Handler(_ =>
        {
            bothPrimary++;
            throw new HttpRequestException("系统代理无法建立 TLS 连接", new AuthenticationException("证书链不受信任"));
        }));
        using var bothDirect = new HttpClient(new Handler(_ =>
        {
            bothFallback++;
            throw new HttpRequestException("绕过代理后仍无法连接 api.github.com", new IOException("网络不可达"));
        }));
        var bothClient = new ReleaseUpdateClient(bothProxy, bothDirect);
        try
        {
            await bothClient.CheckAsync(new Version(0, 9, 9), default);
            throw new InvalidOperationException("Failing both transports must throw.");
        }
        catch (HttpRequestException error)
        {
            Require(error.Message.Contains("系统代理无法建立 TLS 连接") &&
                    error.Message.Contains("证书链不受信任") &&
                    error.Message.Contains("绕过代理后仍无法连接") &&
                    error.Message.Contains("网络不可达"),
                "A two-sided failure must keep both proxy/TLS and direct-network reasons.");
        }
        Require(bothPrimary == 1 && bothFallback == 1, "Each transport must be tried exactly once.");

        var failed = new ReleaseUpdatesViewModel(bothClient, new MemoryUpdatePreferences())
        {
            Installed = new Version(0, 9, 9),
        };
        await failed.CheckCommand.ExecuteAsync(null);
        Require(failed.Phase == ReleaseUpdatePhase.Failed &&
                failed.Message.Contains("证书链不受信任") &&
                failed.Message.Contains("网络不可达") &&
                failed.Message.Contains("关闭系统代理") &&
                failed.Message.Contains("手动下载"),
            "A failed manual check must show the real SSL/network reasons, the proxy hint and a manual-download option.");

        // The specific no-public-release and rate-limit messages stay distinguishable under the shared advice.
        using var notFoundHttp = new HttpClient(new Handler(_ => new HttpResponseMessage(HttpStatusCode.NotFound)));
        var notFound = new ReleaseUpdatesViewModel(new ReleaseUpdateClient(notFoundHttp), new MemoryUpdatePreferences())
        {
            Installed = new Version(0, 9, 9),
        };
        await notFound.CheckCommand.ExecuteAsync(null);
        Require(notFound.Phase == ReleaseUpdatePhase.Failed && notFound.Message.Contains("没有可公开访问") &&
                notFound.Message.Contains("手动下载"), "The no-public-release status must remain recognizable.");
        using var limitedHttp = new HttpClient(new Handler(_ => new HttpResponseMessage(HttpStatusCode.TooManyRequests)));
        var limited = new ReleaseUpdatesViewModel(new ReleaseUpdateClient(limitedHttp), new MemoryUpdatePreferences())
        {
            Installed = new Version(0, 9, 9),
        };
        await limited.CheckCommand.ExecuteAsync(null);
        Require(limited.Phase == ReleaseUpdatePhase.Failed && limited.Message.Contains("限制访问"),
            "The rate-limit status must remain recognizable.");
    }

    private static async Task VerifyManualDownloadAsync()
    {
        using var http = new HttpClient(new Handler(_ => Metadata()));
        Uri? opened = null;
        var model = new ReleaseUpdatesViewModel(new ReleaseUpdateClient(http), new MemoryUpdatePreferences(),
            downloadPageLauncher: uri => opened = uri);
        Require(!model.OpenDownloadPageCommand.CanExecute(null),
            "The manual download entry must stay hidden until an update is found.");
        model.Installed = new Version(0, 9, 9);
        await model.CheckCommand.ExecuteAsync(null);
        Require(model.HasUpdate && model.OpenDownloadPageCommand.CanExecute(null),
            "Finding an update must enable the manual download entry.");
        Uri expected = model.Update!.Notes;
        model.OpenDownloadPageCommand.Execute(null);
        Require(opened is not null && opened.AbsoluteUri == expected.AbsoluteUri &&
                opened.AbsoluteUri.Contains("/releases/tag/v0.10.2"),
            "The manual download button must open the public releases/tag page via the injected launcher.");
    }

    private static async Task VerifyBackgroundChecksAsync()
    {
        int requests = 0;
        Func<HttpRequestMessage, HttpResponseMessage> respond = _ => Metadata();
        using var http = new HttpClient(new Handler(_ => { requests++; return respond(_); }));
        var client = new ReleaseUpdateClient(http);
        var preferences = new MemoryUpdatePreferences();
        var model = new ReleaseUpdatesViewModel(client, preferences) { Installed = new Version(0, 9, 9) };
        await model.AutoCheckAsync();
        Require(model.Phase == ReleaseUpdatePhase.Available && model.HasUnseenUpdate && requests == 1 &&
            model.Message.Contains("0.10.2"), "The startup check must surface a stable release in the update page.");
        await model.AutoCheckAsync();
        Require(requests == 1, "The automatic check must run only once per session.");

        requests = 0;
        respond = _ => new HttpResponseMessage(HttpStatusCode.InternalServerError);
        var failed = new ReleaseUpdatesViewModel(client, preferences) { Installed = new Version(0, 9, 9) };
        await failed.AutoCheckAsync();
        Require(failed.Phase == ReleaseUpdatePhase.Idle && failed.Message.Length == 0 && requests == 1,
            "A failed automatic check must stay silent and never interrupt the user.");

        requests = 0;
        respond = _ => Metadata();
        var disabled = new ReleaseUpdatesViewModel(client, new MemoryUpdatePreferences(autoCheck: false))
        {
            Installed = new Version(0, 9, 9),
        };
        await disabled.AutoCheckAsync();
        Require(requests == 0 && disabled.Phase == ReleaseUpdatePhase.Idle, "The switch must disable automatic checks.");

        var skipped = new MemoryUpdatePreferences();
        skipped.SetSkippedVersion(new Version(0, 10, 2));
        var skippedModel = new ReleaseUpdatesViewModel(client, skipped) { Installed = new Version(0, 9, 9) };
        await skippedModel.AutoCheckAsync();
        Require(skippedModel.Phase == ReleaseUpdatePhase.Skipped && !skippedModel.HasUnseenUpdate &&
            skippedModel.CanInstall && skippedModel.Message.Contains("跳过"), "A skipped version must not be prompted again.");

        var reminded = new MemoryUpdatePreferences();
        reminded.SetReminder(new Version(0, 10, 2), DateTimeOffset.UtcNow.AddDays(3));
        var remindedModel = new ReleaseUpdatesViewModel(client, reminded) { Installed = new Version(0, 9, 9) };
        await remindedModel.AutoCheckAsync();
        Require(remindedModel.Phase == ReleaseUpdatePhase.Postponed && !remindedModel.HasUnseenUpdate,
            "Remind-later must suppress the automatic prompt until its time.");

        var expired = new MemoryUpdatePreferences();
        expired.SetReminder(new Version(0, 10, 2), DateTimeOffset.UtcNow.AddMinutes(-1));
        var expiredModel = new ReleaseUpdatesViewModel(client, expired) { Installed = new Version(0, 9, 9) };
        await expiredModel.AutoCheckAsync();
        Require(expiredModel.Phase == ReleaseUpdatePhase.Available, "An expired reminder must prompt again.");

        var newer = new MemoryUpdatePreferences();
        newer.SetSkippedVersion(new Version(0, 9, 5));
        var newerModel = new ReleaseUpdatesViewModel(client, newer) { Installed = new Version(0, 9, 9) };
        await newerModel.AutoCheckAsync();
        Require(newerModel.Phase == ReleaseUpdatePhase.Available, "Skipping an old version must not hide a newer one.");
    }

    private static void VerifySupervisedBridge()
    {
        string path = Path.Combine(ReleaseUpdateClient.DownloadFolder(new Version(0, 10, 2)), FileName);
        Require(NativeDesktopSession.UpdateInstallAccepted == "update-install-accepted" &&
            NativeDesktopSession.UpdateInstallRejected == "update-install-rejected" &&
            NativeDesktopSession.UpdateInstallCancel == "update-install-cancel",
            "The launcher control protocol must stay in sync.");
        string line = NativeDesktopSession.EncodeUpdateInstallRequest(path);
        Require(line.StartsWith("update-install ") && line.All(char.IsAscii),
            "The supervised installer request must survive redirected console encoding.");
        string decoded = Encoding.UTF8.GetString(Convert.FromBase64String(line["update-install ".Length..]));
        Require(decoded == path, "The launcher must be able to recover the exact installer path.");
        Require(!NativeDesktopSession.IsSupervised, "The smoke process is not a supervised desktop.");
        Require(!NativeDesktopSession.RequestUpdateInstallAsync(path, default).GetAwaiter().GetResult(),
            "An unsupervised window must never claim the installer was scheduled.");
    }

    private static HttpResponseMessage DownloadResponse() => new(HttpStatusCode.OK)
    {
        Content = new StreamContent(new ChunkedStream(Payload, 32_768)) { Headers = { ContentLength = Payload.Length } }
    };

    private static async Task ExpectMessageAsync(Func<Task> action, string expected, string message)
    {
        try { await action(); }
        catch (InvalidOperationException error) when (error.Message.Contains(expected)) { return; }
        throw new InvalidOperationException(message);
    }

    private static async Task ExpectInvalidAsync(Func<Task> action, string message)
    {
        try { await action(); }
        catch (InvalidDataException) { return; }
        throw new InvalidOperationException(message);
    }

    private static async Task ExpectInvalidAsync<T>(Func<Task<T>> action, string message)
    {
        try { await action(); }
        catch (InvalidDataException) { return; }
        throw new InvalidOperationException(message);
    }

    private static HttpResponseMessage Metadata(bool draft = false, bool prerelease = false, string tag = "v0.10.2",
        string? digest = null, string url = Download, string name = FileName, string? body = "## 这次更新\n\n- 安装包已生成。",
        long? size = null) => new(HttpStatusCode.OK)
    {
        Content = new StringContent(JsonSerializer.Serialize(new
        {
            draft, prerelease, tag_name = tag, body,
            assets = new[] { new { name, state = "uploaded", digest = digest ?? "sha256:" + Sha256,
                size = size ?? Payload.Length, browser_download_url = url } }
        }))
    };

    private static HttpResponseMessage Redirect(string url) => new(HttpStatusCode.Found)
    {
        Headers = { Location = new Uri(url) }
    };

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

    /// <summary>A real streaming body so progress reflects the bytes actually received.</summary>
    private sealed class ChunkedStream(byte[] payload, int chunkSize) : Stream
    {
        private int position;

        public override bool CanRead => true;
        public override bool CanSeek => false;
        public override bool CanWrite => false;
        public override long Length => payload.Length;
        public override long Position { get => position; set => throw new NotSupportedException(); }

        public override async ValueTask<int> ReadAsync(Memory<byte> buffer, CancellationToken cancellationToken = default)
        {
            if (position >= payload.Length)
                return 0;
            await Task.Delay(2, cancellationToken);
            int count = Math.Min(Math.Min(chunkSize, buffer.Length), payload.Length - position);
            payload.AsMemory(position, count).CopyTo(buffer);
            position += count;
            return count;
        }

        public override int Read(byte[] buffer, int offset, int count) =>
            ReadAsync(buffer.AsMemory(offset, count)).AsTask().GetAwaiter().GetResult();

        public override void Flush() { }
        public override long Seek(long offset, SeekOrigin origin) => throw new NotSupportedException();
        public override void SetLength(long value) => throw new NotSupportedException();
        public override void Write(byte[] buffer, int offset, int count) => throw new NotSupportedException();
    }
}
