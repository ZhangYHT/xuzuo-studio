using System.Text.Json;
using CommunityToolkit.Mvvm.ComponentModel;
using CommunityToolkit.Mvvm.Input;

namespace Xuzuo.Desktop;

internal sealed record AccountLoginSession(string Id, string Status, string? Message, string? AccountId,
    string? Code, bool CleanupPending, bool CanRetry, bool CanCancel, ManagedAccountIdentity? Identity,
    JsonElement Details);
internal sealed record AccountLoginList(AccountLoginSession[] Items, bool? ChromeInstalled);

internal sealed partial class AccountLoginViewModel(WorkspaceClient client, AccountLoginSession? previous)
    : ObservableObject, IDisposable
{
    internal const string MissingChromeHint = "未找到 Google Chrome。安装或恢复 Chrome 后点击「刷新」，再登录抖音账号。";
    private readonly CancellationTokenSource lifetime = new();
    private readonly string createKey = Guid.NewGuid().ToString("N");
    private bool polling;
    private int generation;
    private bool disposed;

    [ObservableProperty] private AccountLoginSession? session = previous;
    [ObservableProperty] private bool busy;
    [ObservableProperty] private string error = "";

    public string Instructions => Session?.Message ?? "正在打开抖音登录窗口。";
    public string Nickname => Session?.Identity?.Nickname ?? "等待识别";
    public string Handle => Session?.Identity?.Handle ?? "等待识别";
    public bool CanRetry => !Busy && (Session?.CanRetry ?? true);
    public bool CanCancel => !Busy && Session?.CanCancel == true;
    public bool CanClose => !Busy;
    public bool Waiting => Session?.Status is "opening" or "waiting_login" or "verifying";
    public string RetryCaption => Session?.Status switch
    {
        "duplicate" => "换个账号扫码",
        "waiting_login" or "verifying" => "显示登录窗口",
        _ => "重新打开登录窗口"
    };
    public string CancelCaption => Session?.CleanupPending == true ? "重试关闭并清理" : "取消添加";
    public string? ExistingAccount => Session?.Status == "duplicate" ? ReadAccountId(Session.Details, "existing_account_id") : null;
    public bool CanShowExisting => !Busy && ExistingAccount is not null && !ExistingAccountRecycled;
    public bool ExistingAccountRecycled => Session?.Status == "duplicate" && Session.Details.ValueKind == JsonValueKind.Object
        && Session.Details.TryGetProperty("existing_account_trashed", out var recycled) && recycled.ValueKind == JsonValueKind.True;
    public event Action<string?>? CloseRequested;

    partial void OnSessionChanged(AccountLoginSession? value) => RefreshBindings();
    partial void OnBusyChanged(bool value) => RefreshBindings();

    private void RefreshBindings()
    {
        OnPropertyChanged(nameof(Instructions));
        OnPropertyChanged(nameof(Nickname));
        OnPropertyChanged(nameof(Handle));
        OnPropertyChanged(nameof(CanRetry));
        OnPropertyChanged(nameof(CanCancel));
        OnPropertyChanged(nameof(CanClose));
        OnPropertyChanged(nameof(Waiting));
        OnPropertyChanged(nameof(RetryCaption));
        OnPropertyChanged(nameof(CancelCaption));
        OnPropertyChanged(nameof(CanShowExisting));
        OnPropertyChanged(nameof(ExistingAccountRecycled));
    }

    public Task OpenAsync() => Session switch
    {
        null => BeginOrRetryAsync(),
        { Status: "duplicate" or "cancelled" } => PollAsync(),
        { CanRetry: true } => BeginOrRetryAsync(),
        _ => PollAsync()
    };

    [RelayCommand]
    private Task BeginOrRetryAsync() => Session is { } current && AccountTransport.IsId(current.Id)
        ? ChangeAsync($"/api/v2/account-logins/{current.Id}/retry", new { })
        : ChangeAsync("/api/v2/account-logins", new { platform_id = "douyin", idempotency_key = createKey });

    [RelayCommand]
    private Task CancelAsync() => CanCancel && AccountTransport.IsId(Session?.Id)
        ? ChangeAsync($"/api/v2/account-logins/{Session!.Id}/cancel", new { }, cancel: true)
        : Task.CompletedTask;

    [RelayCommand]
    private void Defer() => CloseRequested?.Invoke(null);

    [RelayCommand]
    private Task ShowExistingAsync() => CanShowExisting
        ? ChangeAsync($"/api/v2/account-logins/{Session!.Id}/cancel", new { }, cancel: true, select: ExistingAccount)
        : Task.CompletedTask;

    public async Task PollAsync()
    {
        if (disposed || Busy || polling || Session is not { } current || !AccountTransport.IsId(current.Id))
            return;
        polling = true;
        int attempted = generation;
        try
        {
            var refreshed = await client.GetAsync<AccountLoginSession>($"/api/v2/account-logins/{current.Id}", lifetime.Token);
            if (!disposed && attempted == generation)
                Apply(refreshed);
        }
        catch (OperationCanceledException) when (disposed) { }
        catch (Exception failure) when (AccountTransport.IsExpected(failure))
        {
            if (!disposed && attempted == generation)
                Error = AccountTransport.Explain(failure, "暂时无法读取登录结果，稍后会再次核对。");
        }
        finally
        {
            polling = false;
        }
    }

    private async Task ChangeAsync(string path, object payload, bool cancel = false, string? select = null)
    {
        if (disposed || Busy)
            return;
        generation++;
        Busy = true;
        Error = "";
        try
        {
            var result = await client.WriteAsync<AccountLoginSession>(HttpMethod.Post, path, payload, lifetime.Token);
            if (disposed)
                return;
            Apply(result);
            if (cancel && result.Status == "cancelled" && !result.CleanupPending)
                CloseRequested?.Invoke(select);
        }
        catch (OperationCanceledException) when (disposed) { }
        catch (ServiceException failure) when (failure.Code == "account_login_closed" && ReadAccountId(failure.Details, "account_id") is { } id)
        {
            CloseRequested?.Invoke(id);
        }
        catch (Exception failure) when (AccountTransport.IsExpected(failure))
        {
            Error = AccountTransport.Explain(failure, "暂未收到登录窗口的处理结果，可重试核对。");
        }
        finally
        {
            Busy = false;
        }
    }

    private void Apply(AccountLoginSession result)
    {
        Error = "";
        Session = result;
        if (result.Status == "saved" && AccountTransport.IsId(result.AccountId))
            CloseRequested?.Invoke(result.AccountId);
    }

    private static string? ReadAccountId(JsonElement element, string property)
    {
        if (element.ValueKind == JsonValueKind.Object && element.TryGetProperty(property, out var field) &&
            field.ValueKind == JsonValueKind.String && AccountTransport.IsId(field.GetString()))
            return field.GetString();
        return null;
    }

    public void Dispose()
    {
        if (disposed)
            return;
        disposed = true;
        lifetime.Cancel();
        lifetime.Dispose();
    }
}
