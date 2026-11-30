using System.Diagnostics;
using System.Globalization;
using System.Text.Json;
using Avalonia.Media.Imaging;
using CommunityToolkit.Mvvm.ComponentModel;
using CommunityToolkit.Mvvm.Input;

namespace Xuzuo.Desktop;

internal sealed record ManagedAccount(string Id, string Name, string Status, int Revision, string? PlatformName,
    string? Note, string? AvatarUrl, string? LoginStatus, string? LoginVerifiedAt, string? LastVerifiedLoginStatus,
    string? UpdatedAt, string? CreatedAt, bool BrowserOpen, string? TrashBlockReason,
    string[]? AllowedActions, ManagedAccountIdentity? Identity, string? CollectionBinding, ManagedAccountCapabilities? Capabilities,
    string? BrowserStatusError);

internal sealed record ManagedAccountIdentity(string? Handle, string? Nickname);
internal sealed record ManagedAccountCapabilities(bool Collection, bool BrowserLogin);

internal sealed partial class ManagedAccountRow(ManagedAccount item) : ObservableObject
{
    public ManagedAccount Item { get; } = item;
    public string Name => Item.Name;
    public string Handle => Item.Identity?.Handle is { Length: > 0 } handle ? handle : "—";
    public string Initial => string.IsNullOrEmpty(Name) ? "·" : StringInfo.GetNextTextElement(Name);
    public string Platform => Item.PlatformName ?? "抖音";
    public string Status => Item.Status == "active" ? "启用" : "停用";
    public string Login => LoginLabel(Item.LoginStatus);
    public string BrowserState => Item.LoginStatus == "not_applicable" ? "" : Item.BrowserStatusError is not null
        ? "窗口状态未核实" : Item.BrowserOpen ? "窗口已打开" : "窗口未打开";
    public string VerifiedAt => DateLabel(Item.LoginVerifiedAt, Item.LoginStatus == "not_applicable" ? "不适用" : "未核验");
    public string LastVerification => string.IsNullOrEmpty(Item.LoginVerifiedAt) ? "" : LoginLabel(Item.LastVerifiedLoginStatus);
    public string UpdatedAt => DateLabel(Item.UpdatedAt ?? Item.CreatedAt, "—");
    public string CollectionBinding => Item.CollectionBinding ?? "—";
    public string RecycleReason => Item.BrowserOpen ? "请先保存并关闭该账号的 Chrome 窗口，再回收账号。"
        : Item.TrashBlockReason ?? "";
    public bool Allows(string action) => Item.AllowedActions?.Contains(action, StringComparer.Ordinal) == true;

    public bool HasAvatar => Avatar is not null;
    [ObservableProperty]
    [NotifyPropertyChangedFor(nameof(HasAvatar))]
    private Bitmap? avatar;

    private static string LoginLabel(string? value) => value switch
    {
        "signed_in" => "已登录",
        "signed_out" => "未登录",
        "identity_mismatch" => "账号不匹配",
        "not_applicable" => "不适用",
        _ => "登录状态未核实"
    };

    private static string DateLabel(string? value, string fallback) => DateTimeOffset.TryParse(value, out var time)
        ? time.ToLocalTime().ToString("yyyy-MM-dd HH:mm", CultureInfo.InvariantCulture) : fallback;
}

internal sealed partial class AccountManagementViewModel(WorkspaceClient client) : ObservableObject, IDisposable
{
    private static readonly TimeSpan ActivityRefreshInterval = TimeSpan.FromSeconds(12);
    private static readonly string[] ResumableStates = ["opening", "waiting_login", "verifying", "interrupted", "browser_closed", "error", "duplicate"];
    private readonly CancellationTokenSource lifetime = new();
    private readonly SemaphoreSlim loadGate = new(1);
    private readonly SemaphoreSlim avatarSlots = new(3);
    private readonly Dictionary<(string Id, string Url), Bitmap> avatars = new();
    private readonly HashSet<(string Id, string Url)> avatarRequests = new();
    private readonly Dictionary<(string Id, string Action, int Revision), string> operationKeys = new();
    private ManagedAccountRow[] source = [];
    private long? lastAccountRead;
    private bool disposed;

    [ObservableProperty] private ManagedAccountRow[] rows = [];
    [ObservableProperty] private ManagedAccountRow? selected;
    [ObservableProperty] private string search = "";
    [ObservableProperty] private string statusFilter = "全部状态";
    [ObservableProperty] private string message = "";
    [ObservableProperty] private string loadError = "";
    [ObservableProperty] private bool loading;
    [ObservableProperty] private bool changing;
    [ObservableProperty] private AccountLoginSession? pendingLogin;
    [ObservableProperty] private bool? chromeInstalled;

    public string[] StatusFilters { get; } = ["全部状态", "启用", "停用"];
    public bool CanOpen => !Changing && Selected?.Allows("open") == true;
    public bool CanToggle => !Changing && Selected is { } row && row.Allows(row.Item.Status == "active" ? "disable" : "enable");
    public bool CanRecycle => !Changing && Selected is { Item.BrowserOpen: false } row && row.Allows("trash");
    public bool CanConfigureCollection => !Changing &&
        Selected is { Item: { Status: "active", Capabilities: { Collection: true, BrowserLogin: true } } } row &&
        AccountTransport.IsId(row.Item.Id);
    public string ToggleCaption => Selected?.Item.Status == "disabled" ? "启用账号" : "停用账号";
    public string AddCaption => PendingLogin is null ? "添加账号" : "继续添加账号";
    public bool CanAdd => !Loading && !Changing && LoadError.Length == 0 && (ChromeInstalled != false || PendingLogin is not null);
    public bool NeedsChrome => ChromeInstalled == false;
    public string ChromeRequirement => AccountLoginViewModel.MissingChromeHint;
    public string RecycleReason => Selected?.RecycleReason ?? "";
    public string CountLabel => $"{Rows.Length} 个账号";
    public bool ShowEmpty => Rows.Length == 0 && !Loading && LoadError.Length == 0;
    public string EmptyLabel => string.IsNullOrWhiteSpace(Search) && StatusFilter == "全部状态" ? "还没有账号" : "没有符合条件的账号";

    partial void OnSearchChanged(string value) => Filter();
    partial void OnStatusFilterChanged(string value) => Filter();
    partial void OnSelectedChanged(ManagedAccountRow? value) => UpdateActions();
    partial void OnChangingChanged(bool value)
    {
        UpdateActions();
        OnPropertyChanged(nameof(CanAdd));
    }
    partial void OnLoadingChanged(bool value) => UpdateLoading();
    partial void OnLoadErrorChanged(string value) => UpdateLoading();
    partial void OnPendingLoginChanged(AccountLoginSession? value)
    {
        OnPropertyChanged(nameof(AddCaption));
        OnPropertyChanged(nameof(CanAdd));
    }

    partial void OnChromeInstalledChanged(bool? value)
    {
        OnPropertyChanged(nameof(NeedsChrome));
        OnPropertyChanged(nameof(CanAdd));
    }

    private void UpdateActions()
    {
        OnPropertyChanged(nameof(CanOpen));
        OnPropertyChanged(nameof(CanToggle));
        OnPropertyChanged(nameof(CanRecycle));
        OnPropertyChanged(nameof(CanConfigureCollection));
        OnPropertyChanged(nameof(ToggleCaption));
        OnPropertyChanged(nameof(RecycleReason));
    }

    private void UpdateLoading()
    {
        OnPropertyChanged(nameof(CanAdd));
        OnPropertyChanged(nameof(ShowEmpty));
    }

    private void Filter(string? selectedId = null)
    {
        selectedId ??= Selected?.Item.Id;
        var query = (Search ?? "").Trim();
        var visible = source.Where(row => (StatusFilter is null or "全部状态" || row.Status == StatusFilter) &&
            (query.Length == 0 || new[] { row.Name, row.Handle, row.Platform, row.Item.Note }
                .Any(value => value?.Contains(query, StringComparison.OrdinalIgnoreCase) == true))).ToArray();
        if (!Rows.SequenceEqual(visible))
            Rows = visible;
        Selected = Rows.FirstOrDefault(row => row.Item.Id == selectedId);
        OnPropertyChanged(nameof(CountLabel));
        OnPropertyChanged(nameof(ShowEmpty));
        OnPropertyChanged(nameof(EmptyLabel));
    }

    public async Task LoadAsync(CancellationToken cancellation = default)
    {
        if (disposed)
            return;
        using var request = CancellationTokenSource.CreateLinkedTokenSource(cancellation, lifetime.Token);
        bool acquired = false;
        try
        {
            await loadGate.WaitAsync(request.Token);
            acquired = true;
            Loading = true;
            lastAccountRead = Stopwatch.GetTimestamp();
            var accounts = client.GetAsync<ItemsResponse<ManagedAccount>>("/api/v2/accounts", request.Token);
            var sessions = client.GetAsync<AccountLoginList>("/api/v2/account-logins", request.Token);
            await Task.WhenAll(accounts, sessions);
            request.Token.ThrowIfCancellationRequested();
            var loginState = await sessions;
            ChromeInstalled = loginState.ChromeInstalled;
            PendingLogin = loginState.Items.FirstOrDefault(session =>
                session.CleanupPending || ResumableStates.Contains(session.Status, StringComparer.Ordinal));
            ApplyAccounts((await accounts).Items, retryAvatars: true);
            LoadError = "";
        }
        catch (OperationCanceledException) when (request.IsCancellationRequested) { }
        catch (Exception error) when (AccountTransport.IsExpected(error))
        {
            LoadError = AccountTransport.Explain(error, "暂时无法读取账号，请刷新重试。");
        }
        finally
        {
            if (acquired)
            {
                Loading = false;
                loadGate.Release();
            }
        }
    }

    internal async Task RefreshActivityAsync(CancellationToken cancellation)
    {
        if (disposed || Loading || Changing ||
            lastAccountRead is { } last && Stopwatch.GetElapsedTime(last) < ActivityRefreshInterval)
            return;
        if (LoadError.Length > 0)
        {
            await LoadAsync(cancellation);
            return;
        }

        lastAccountRead = Stopwatch.GetTimestamp();
        var before = source;
        try
        {
            var accounts = await client.GetAsync<ItemsResponse<ManagedAccount>>("/api/v2/accounts", cancellation);
            if (!cancellation.IsCancellationRequested && !disposed && !Loading && !Changing && ReferenceEquals(before, source))
                ApplyAccounts(accounts.Items, retryAvatars: false);
        }
        catch (Exception error) when (AccountTransport.IsExpected(error))
        {
            // Leave the current list and manual operation feedback intact during a passive read failure.
        }
    }

    private void ApplyAccounts(ManagedAccount[] items, bool retryAvatars)
    {
        var previous = source.ToDictionary(row => row.Item.Id);
        var updated = items.Select(item =>
        {
            if (previous.TryGetValue(item.Id, out var current) &&
                current.Item with { AllowedActions = null } == item with { AllowedActions = null } &&
                (current.Item.AllowedActions ?? []).SequenceEqual(item.AllowedActions ?? []))
                return current;
            return new ManagedAccountRow(item) { Avatar = avatars.GetValueOrDefault((item.Id, item.AvatarUrl ?? "")) };
        }).ToArray();
        bool changed = !source.SequenceEqual(updated);
        source = updated;
        if (changed)
            Filter();
        foreach (var row in updated.Where(row => row.Avatar is null && !string.IsNullOrWhiteSpace(row.Item.AvatarUrl)))
            if (retryAvatars || previous.GetValueOrDefault(row.Item.Id)?.Item.AvatarUrl != row.Item.AvatarUrl)
                _ = LoadAvatarAsync(row);
    }

    private async Task LoadAvatarAsync(ManagedAccountRow row)
    {
        var key = (Id: row.Item.Id, Url: row.Item.AvatarUrl!);
        if (!AccountTransport.IsId(key.Id) || !avatarRequests.Add(key))
            return;
        bool acquired = false;
        try
        {
            await avatarSlots.WaitAsync(lifetime.Token);
            acquired = true;
            var bytes = await client.GetBytesAsync($"/api/v2/accounts/{key.Id}/avatar", 512 * 1024, lifetime.Token);
            if (disposed)
                return;
            using var stream = new MemoryStream(bytes, writable: false);
            var bitmap = Bitmap.DecodeToWidth(stream, 56);
            avatars[key] = bitmap;
            foreach (var current in source.Where(item => item.Item.Id == key.Id && item.Item.AvatarUrl == key.Url))
                current.Avatar = bitmap;
        }
        catch (Exception error) when (AccountTransport.IsExpected(error) || error is ArgumentException or NotSupportedException)
        {
            // Leave the nickname initial in place if the saved avatar is unavailable.
        }
        finally
        {
            if (acquired)
                avatarSlots.Release();
            avatarRequests.Remove(key);
        }
    }

    public AccountLoginViewModel LoginDialog() => new(client, PendingLogin);

    public AccountCollectionBindingViewModel? CollectionDialog() => CanConfigureCollection && Selected is { } account
        ? new AccountCollectionBindingViewModel(client, account.Item.Id, account.Name, lifetime.Token) : null;

    public async Task CollectionDialogClosedAsync(bool saved)
    {
        await LoadAsync();
        if (saved)
            Message = "采集绑定已保存。";
    }

    public async Task AccountDialogClosedAsync(string? accountId)
    {
        await LoadAsync();
        if (accountId is null)
            return;
        if (source.Any(row => row.Item.Id == accountId))
        {
            Search = "";
            StatusFilter = "全部状态";
            Filter(accountId);
        }
    }

    [RelayCommand]
    private async Task OpenAsync(string destination)
    {
        if (!CanOpen || Selected is not { } row || !AccountTransport.IsId(row.Item.Id) ||
            destination is not ("open" or "open-homepage" or "open-creator"))
            return;
        await MutateAsync(HttpMethod.Post, $"/api/v2/accounts/{row.Item.Id}/{destination}", new { },
            "已向该账号的专用浏览器发送打开请求。");
    }

    [RelayCommand]
    private Task ToggleAsync()
    {
        if (!CanToggle || Selected is not { } row)
            return Task.CompletedTask;
        return ChangeStatusAsync(row, row.Item.Status == "active" ? "disable" : "enable");
    }

    public Task RecycleAsync(ManagedAccountRow row) => ChangeStatusAsync(row, "trash");

    private Task ChangeStatusAsync(ManagedAccountRow row, string action)
    {
        if (Changing || !AccountTransport.IsId(row.Item.Id) || !row.Allows(action) ||
            action == "trash" && row.Item.BrowserOpen)
            return Task.CompletedTask;
        var key = (row.Item.Id, action, row.Item.Revision);
        if (!operationKeys.TryGetValue(key, out var operation))
            operationKeys[key] = operation = Guid.NewGuid().ToString("N");
        var path = $"/api/v2/accounts/{row.Item.Id}";
        var update = new { expected_revision = row.Item.Revision, idempotency_key = operation,
            status = action == "disable" ? "disabled" : "active" };
        return action == "trash"
            ? MutateAsync(HttpMethod.Post, path + "/trash", new { update.expected_revision, update.idempotency_key },
                "账号已移入回收站。", key)
            : MutateAsync(HttpMethod.Patch, path, update, action == "disable" ? "已停用账号。" : "已启用账号。", key);
    }

    private async Task MutateAsync(HttpMethod method, string path, object change, string success,
                                   (string Id, string Action, int Revision)? operation = null)
    {
        Changing = true;
        Message = "";
        try
        {
            var result = await client.WriteAsync<ActionResult>(method, path, change, lifetime.Token);
            if (!result.Ok)
                throw new InvalidOperationException("本机服务尚未确认这次账号操作");
            Message = string.IsNullOrWhiteSpace(result.Message) ? success : result.Message;
            if (operation is { } applied)
                operationKeys.Remove(applied);
        }
        catch (OperationCanceledException) when (disposed) { }
        catch (Exception error) when (AccountTransport.IsExpected(error))
        {
            Message = AccountTransport.Explain(error, "暂未收到结果，已重新核对账号列表。");
            if (error is ServiceException typed && (int)typed.StatusCode < 500 && operation is { } rejected)
                operationKeys.Remove(rejected);
        }
        finally
        {
            await LoadAsync();
            Changing = false;
        }
    }

    public void Dispose()
    {
        if (disposed)
            return;
        disposed = true;
        lifetime.Cancel();
        lifetime.Dispose();
        foreach (var bitmap in avatars.Values)
            bitmap.Dispose();
    }
}

internal static class AccountTransport
{
    public static bool IsId(string? value) => value?.Length == 32 &&
        value.All(character => character is >= '0' and <= '9' or >= 'a' and <= 'f');

    public static bool IsExpected(Exception error) => error is InvalidOperationException or HttpRequestException
        or OperationCanceledException or JsonException or IOException;

    public static string Explain(Exception error, string fallback) =>
        error is InvalidOperationException ? error.Message : fallback;
}
