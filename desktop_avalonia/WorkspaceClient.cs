using System.Net;
using System.Net.Http.Json;
using System.Text;
using System.Text.Json;

namespace Xuzuo.Desktop;

internal sealed partial class WorkspaceClient(Uri endpoint) : IDisposable
{
    // Local reads/writes that are not otherwise classified should not fail while
    // the catalog is large or the disk is briefly busy. Long operations still
    // receive their own explicit deadlines below; import preview is unbounded
    // because it streams local files into staging with visible application state.
    private static readonly TimeSpan RequestTimeout = TimeSpan.FromSeconds(60);
    private static readonly JsonSerializerOptions Json = new()
    {
        PropertyNamingPolicy = JsonNamingPolicy.SnakeCaseLower
    };

    internal static readonly string? ExpectedInstance = Environment.GetEnvironmentVariable("XUZUO_INSTANCE_ID");
    private readonly HttpClient http = CreateClient(endpoint, Timeout.InfiniteTimeSpan);
    private string? workspaceToken;

    private static HttpClient CreateClient(Uri address, TimeSpan timeout)
    {
        var client = new HttpClient(new HttpClientHandler { AllowAutoRedirect = false, UseProxy = false })
        {
            BaseAddress = address, Timeout = timeout
        };
        if (!string.IsNullOrEmpty(ExpectedInstance))
            client.DefaultRequestHeaders.Add("X-Workspace-Instance", ExpectedInstance);
        return client;
    }

    public static Uri? ParseEndpoint(IReadOnlyList<string> args)
    {
        if (args.Count != 2 || args[0] != "--connect")
            return null;
        return Uri.TryCreate(args[1], UriKind.Absolute, out var address)
            && address is { Scheme: "http", Host: "127.0.0.1", AbsolutePath: "/" }
            && address.Port > 0 && address.UserInfo.Length == 0 && address.Query.Length == 0 && address.Fragment.Length == 0
            ? address : null;
    }

    public async Task<T> GetAsync<T>(string path, CancellationToken cancellation = default, bool workspaceAuth = true)
    {
        using var request = new HttpRequestMessage(HttpMethod.Get, path);
        if (workspaceAuth)
            await AddAuthenticationAsync(request, path, cancellation);
        using var deadline = RequestDeadline(cancellation);
        using var response = await http.SendAsync(request, deadline.Token);
        if (workspaceAuth && response.StatusCode == HttpStatusCode.Forbidden)
            workspaceToken = null;
        return await ReadAsync<T>(response, deadline.Token);
    }

    public async Task<byte[]> GetBytesAsync(string path, int maxBytes, CancellationToken cancellation = default, bool workspaceAuth = true)
    {
        if (!path.StartsWith("/api/", StringComparison.Ordinal) || path.Contains('\\') || maxBytes <= 0)
            throw new ArgumentException("Workspace downloads require a local API path and a positive size limit.", nameof(path));
        using var read = RequestDeadline(cancellation);
        using var request = new HttpRequestMessage(HttpMethod.Get, path);
        if (workspaceAuth)
            await AddAuthenticationAsync(request, path, read.Token);
        using var response = await http.SendAsync(request, HttpCompletionOption.ResponseHeadersRead, read.Token);
        if (workspaceAuth && response.StatusCode == HttpStatusCode.Forbidden)
            workspaceToken = null;
        if (!response.IsSuccessStatusCode)
            throw await ReadFailureAsync(response, read.Token);
        if (response.Content.Headers.ContentLength > maxBytes)
            throw new InvalidOperationException("文件超过本机读取限制");
        await using var stream = await response.Content.ReadAsStreamAsync(read.Token);
        using var output = new MemoryStream();
        byte[] buffer = new byte[8192];
        int size;
        while ((size = await stream.ReadAsync(buffer, read.Token)) != 0)
        {
            if (output.Length + size > maxBytes)
                throw new InvalidOperationException("文件超过本机读取限制");
            output.Write(buffer, 0, size);
        }
        return output.ToArray();
    }

    private async Task AddAuthenticationAsync(HttpRequestMessage request, string path, CancellationToken cancellation)
    {
        if (!path.StartsWith("/api/", StringComparison.Ordinal) || path.Contains('\\'))
            throw new ArgumentException("Workspace authentication requires a local API path.", nameof(path));
        request.Headers.Add("X-Workspace-Token", await GetWorkspaceTokenAsync(cancellation));
    }

    public async Task<T> WriteAsync<T>(HttpMethod method, string path, object data, CancellationToken cancellation = default,
                                       TimeSpan? timeout = null)
    {
        if (!path.StartsWith("/api/", StringComparison.Ordinal))
            throw new ArgumentException("Workspace writes require a local API path.", nameof(path));
        string token = await GetWorkspaceTokenAsync(cancellation);
        using var request = new HttpRequestMessage(method, path)
        {
            Content = new StringContent(JsonSerializer.Serialize(data, Json), Encoding.UTF8, "application/json")
        };
        request.Headers.Add("X-Workspace-Token", token);
        using var deadline = RequestDeadline(cancellation, timeout ?? WriteTimeout(path));
        using var response = await http.SendAsync(request, deadline.Token);
        if (response.StatusCode == HttpStatusCode.Forbidden)
            workspaceToken = null;
        return await ReadAsync<T>(response, deadline.Token);
    }

    internal static TimeSpan WriteTimeout(string path) => path switch
    {
        "/api/v2/works/batch-preview" or "/api/v2/works/batch-apply" or "/api/v2/works/merge" or
        "/api/v3/publication-batches" or "/api/v4/native-arrangements" or "/api/v2/publication-plans/batch/start" or
        "/api/v4/publication-queue/cancel" or "/api/v4/publication-queue/remove" or
        "/api/v3/works/trash" or "/api/v3/receipts/trash" or "/api/v2/trash/restore" or
        "/api/v2/trash/purge-preview" or "/api/v2/trash/purge" => TimeSpan.FromMinutes(3),
        _ when path.StartsWith("/api/v2/imports/", StringComparison.Ordinal) &&
               path.EndsWith("/commit", StringComparison.Ordinal) => Timeout.InfiniteTimeSpan,
        _ => RequestTimeout
    };

    private static CancellationTokenSource RequestDeadline(CancellationToken cancellation, TimeSpan? timeout = null)
    {
        var deadline = CancellationTokenSource.CreateLinkedTokenSource(cancellation);
        deadline.CancelAfter(timeout ?? RequestTimeout);
        return deadline;
    }

    private Task<string> GetWorkspaceTokenAsync(CancellationToken cancellation = default)
    {
        if (workspaceToken is { } cached)
            return Task.FromResult(cached);
        // The launcher passes the per-process loopback credential through the
        // environment. It is never fetched over unauthenticated HTTP.
        string? token = Environment.GetEnvironmentVariable("XUZUO_WORKSPACE_TOKEN");
        if (string.IsNullOrEmpty(token))
            throw new InvalidOperationException("无法验证本机工作区");
        return Task.FromResult(workspaceToken = token);
    }

    private static async Task<T> ReadAsync<T>(HttpResponseMessage response, CancellationToken cancellation)
    {
        if (!response.IsSuccessStatusCode)
            throw await ReadFailureAsync(response, cancellation);

        return await response.Content.ReadFromJsonAsync<T>(Json, cancellation)
            ?? throw new InvalidOperationException("本机服务返回了空结果");
    }

    private static async Task<ServiceException> ReadFailureAsync(HttpResponseMessage response, CancellationToken cancellation)
    {
        ServiceError? failure = null;
        try
        {
            failure = await response.Content.ReadFromJsonAsync<ServiceError>(Json, cancellation);
        }
        catch (Exception error) when (error is JsonException or NotSupportedException) { }
        return new ServiceException(failure?.Error ?? "本机服务暂时无法完成操作", failure?.Code,
                                    response.StatusCode, failure?.Details ?? default);
    }

    public void Dispose() => http.Dispose();
}

internal sealed record ServiceError(string Error, string? Code, JsonElement Details);
internal sealed class ServiceException(string message, string? code, HttpStatusCode statusCode, JsonElement details)
    : InvalidOperationException(message)
{
    public string? Code { get; } = code;
    public HttpStatusCode StatusCode { get; } = statusCode;
    public JsonElement Details { get; } = details;
}
internal sealed record ServiceHealth(string Service, string Version, string? InstanceId = null);
internal sealed class WorkspaceSession
{
    public string? InstanceId { get; init; }
    public string? Service { get; init; }
    public string? WorkspaceToken { get; init; }
}
internal sealed record Overview(int Works, int Accounts, int ReceivedToday, string Cursor);
internal sealed record WorkspaceChanges(string Cursor, string DispatchMode);
internal sealed record ItemsResponse<T>(T[] Items);
internal sealed record QueueCounts(int Processing, int Completed);
internal sealed record QueueFilterOption(string? Id, string Label);
internal sealed record QueuePage(string Section, QueueCounts Counts, int Offset, int Limit, QueueItem[] Items, string Cursor,
    QueueFilterOption[]? AccountOptions = null, bool ClaimingEnabled = true, string[][]? FolderPaths = null,
    QueueBatchGroup[]? Groups = null, int? GroupTotal = null, string? ExpandedGroup = null, int MemberOffset = 0, int MemberLimit = 0,
    DateTimeOffset? NextClaimAt = null, bool WaitingForEditorCleanup = false);
internal sealed record QueueBatchGroup(string Id, string? CreatedAt, int Total);

internal sealed record QueueItem(
    string Id, string WorkId, string WorkLabel, string AccountId, string AccountName, string PlatformId, string State,
    string? Error, string? Phase, string? CreatedAt, string? CompletedAt,
    int? ControlRevision, string[]? AllowedActions, string? AcceptedAt, string? EstimatedPublicAt,
    string? ModerationStatus, bool ModerationDetailsAvailable, PublicationIntent? Publication, string? LocalDueAt,
    string? AcceptanceSource, string? Kind = null, string? BatchId = null, string? ErrorCode = null);

internal sealed record WorkItem(
    string Id, string? Title, string? Body, string Kind, string[]? CategoryPath, string? UpdatedAt,
    int Revision, string[]? Tags, string? MusicCategory, string? LatestAcceptedAt,
    int AcceptedAccountCount, int AcceptedSubmissionCount, PublicationIntent? Publication, bool Locked, WorkAsset[]? Assets,
    string? FolderId, FolderOrigin? LibraryOrigin, string? LatestAcceptedAccountName, bool HasRelatedQueueEntries = false,
    string[]? AcceptedAccountNames = null);
internal sealed record PublicationIntent(string Mode, string? Date, string? Time = null)
{
    internal string ScheduledLabel => Time is { Length: > 0 } ? (Date ?? "") + " " + Time : Date ?? "";
}
internal sealed record FolderOrigin(string[]? CategoryPath);

internal sealed record QueueEdit(string Id, int ControlRevision, string WorkId, int WorkRevision, WorkItem Work);
internal sealed record SelectedQueueEntry(string Id, int? ExpectedRevision);
internal sealed record QueueActionResult(string Id, bool Ok, string? Error, bool Skipped, string? Message, string? Status = null);
internal sealed record QueueBulkResult(int Succeeded, int Failed, QueueActionResult[] Items);
internal sealed record QueueCancelResult(int Succeeded, int Skipped, int Failed, QueueActionResult[] Items);
internal sealed record ActionResult(bool Ok, string? Message);
internal sealed record ArrangementResult(int Succeeded, int Failed);
internal sealed record PendingArrangement(PublicationArrangement? Arrangement);

internal sealed record ReceiptItem(
    string Id, string? AccountName, string? SubmittedAt, string? CreatedAt, string[]? CategoryPath, ReceiptSnapshot? Snapshot,
    string? SubmittedAtSource, string? PlatformName, string? PlatformPublishAt, string? RequestedPublishDate,
    string? ExecutionMethod, string? LocalDueAt, string? Status, bool PlanCancelled, WorkAsset[]? Screenshots,
    ReceiptCapture? Capture, ReceiptSubmissionEvidence? SubmissionEvidence, string? Source, bool Accepted, string? AcceptedAt,
    int Revision, string[]? AllowedActions, string? TrashBlockReason, string? TrashedAt, ReceiptCollection? Collection = null,
    string? RecordedPublicationUrl = null)
{
    internal string[]? OriginalCategoryPath => Snapshot?.LibraryOrigin?.CategoryPath;
    internal string[]? CatalogCategoryPath => CategoryPath ?? OriginalCategoryPath;
}

internal sealed record ReceiptCollection(string? State, string? StateLabel, string? Message);

internal sealed record ReceiptSnapshot(
    string? Title, string? Body, string? DescriptionBody, string? PlatformTitle, string? Kind, string[]? Tags,
    WorkAsset[]? Assets, FolderOrigin? LibraryOrigin)
{
    public string Label => !string.IsNullOrWhiteSpace(Title) ? Title
        : (DescriptionBody ?? Body)?.Split('\n', StringSplitOptions.RemoveEmptyEntries | StringSplitOptions.TrimEntries)
            .FirstOrDefault() ?? "历史作品";
}

internal sealed record ReceiptSubmissionEvidence(string? Kind);

internal sealed record ReceiptCapture(string? State, string? Error)
{
    public string Label => State switch
    {
        "done" => "已保存截图", "queued" => "已安排补截图", "running" => "正在截图",
        "retry" => "等待重试截图", "waiting_link" => Error ?? "等待作品链接或投稿 ID",
        "needs_attention" => Error ?? "截图需要处理", _ => "截图状态待核实"
    };
}

internal sealed record AccountItem(
    string Id, string Name, string Status, string? CreatedAt, string? UpdatedAt, string? LoginStatus,
    string? LoginVerifiedAt, string? LastVerifiedLoginStatus, AccountIdentity? Identity);

internal sealed record AccountIdentity(string? Handle);
