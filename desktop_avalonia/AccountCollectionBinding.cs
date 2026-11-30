using System.Globalization;
using CommunityToolkit.Mvvm.ComponentModel;
using CommunityToolkit.Mvvm.Input;

namespace Xuzuo.Desktop;

internal sealed record CachedCollectionBinding(string AccountId, int Revision, string BindingLabel, string? CurrentSecUid,
    string? AccountHandle, bool CanUnbind, string? UnbindBlockReason, string? CheckedAt, bool CredentialSaved, bool Enabled,
    CachedCollectionOption[]? Options, string? AccountStatus);
internal sealed record CachedCollectionOption(string SecUid, string Label, bool Selectable, string? BlockReason);
internal sealed record CollectionBindingChoice(string SecUid, string Label);
internal sealed record ChangeCollectionBinding(int ExpectedRevision, string CollectionSecUid, string IdempotencyKey);
internal sealed record SavedCollectionBinding(bool Ok, string Id, int Revision);

internal sealed partial class AccountCollectionBindingViewModel(
    WorkspaceClient client, string accountId, string accountName, CancellationToken lifetime) : ObservableObject
{
    private CachedCollectionBinding? loaded;
    private ChangeCollectionBinding? pending;

    [ObservableProperty] private CollectionBindingChoice[] choices = [];
    [ObservableProperty] private CollectionBindingChoice? selected;
    [ObservableProperty] private bool loading;
    [ObservableProperty] private bool saving;
    [ObservableProperty] private string error = "";

    public string AccountName { get; } = accountName;
    public string AccountHandle => loaded?.AccountHandle is { Length: > 0 } handle ? $"抖音号 {handle}" : "";
    public string CurrentBinding => loaded?.BindingLabel ?? (Loading ? "正在读取当前绑定" : "当前绑定未读取");
    public string CacheStatus => loaded is null ? "" : GetCacheStatus(loaded);
    public string ChoiceHint => loaded is null ? "" : DescribeChoices(loaded);
    public bool CanChoose => !Loading && !Saving && pending is null && Choices.Length != 0;
    public bool CanClose => !Saving;
    public bool ShowReload => loaded is null && !Loading && Error.Length > 0;
    public string SaveLabel => pending is null ? "保存绑定" : "核对并重试保存";
    public event Action<bool>? Close;

    private static string GetCacheStatus(CachedCollectionBinding item)
    {
        if (!item.CredentialSaved)
            return "本机待配置设备授权。";
        if (!DateTimeOffset.TryParse(item.CheckedAt, out var verified))
            return "本机尚未读取授权账号名单。";
        return $"授权名单更新于 {verified.ToLocalTime().ToString("yyyy-MM-dd HH:mm", CultureInfo.InvariantCulture)}";
    }

    private string DescribeChoices(CachedCollectionBinding item)
    {
        if (item.AccountStatus == "disabled")
            return "该账号已停用，启用后可修改采集绑定。";
        if (!string.IsNullOrEmpty(item.CurrentSecUid) && !item.CanUnbind && !string.IsNullOrWhiteSpace(item.UnbindBlockReason))
            return item.UnbindBlockReason;
        if (Choices.Length != 0)
            return item.Enabled ? "" : "联动通知已停用，绑定会保存在本机。";
        return item.Options?.FirstOrDefault(option => !option.Selectable && !string.IsNullOrWhiteSpace(option.BlockReason))?.BlockReason
            ?? "当前授权名单无匹配账号，可在运行设置读取授权账号。";
    }

    partial void OnSelectedChanged(CollectionBindingChoice? value) => SaveCommand.NotifyCanExecuteChanged();
    partial void OnLoadingChanged(bool value) => RefreshActions();
    partial void OnSavingChanged(bool value) => RefreshActions();
    partial void OnErrorChanged(string value) => OnPropertyChanged(nameof(ShowReload));

    private void RefreshActions()
    {
        OnPropertyChanged(nameof(CurrentBinding));
        OnPropertyChanged(nameof(CanChoose));
        OnPropertyChanged(nameof(CanClose));
        OnPropertyChanged(nameof(ShowReload));
        OnPropertyChanged(nameof(SaveLabel));
        SaveCommand.NotifyCanExecuteChanged();
    }

    private void RefreshBinding()
    {
        OnPropertyChanged(nameof(AccountHandle));
        OnPropertyChanged(nameof(CurrentBinding));
        OnPropertyChanged(nameof(CacheStatus));
        OnPropertyChanged(nameof(ChoiceHint));
    }

    [RelayCommand]
    public async Task LoadAsync()
    {
        if (Loading || Saving || pending is not null)
            return;
        Loading = true;
        Error = "";
        loaded = null;
        Choices = [];
        Selected = null;
        RefreshBinding();
        try
        {
            var state = await client.GetAsync<CachedCollectionBinding>($"/api/v4/accounts/{accountId}/collection", lifetime);
            if (state.AccountId != accountId)
                throw new InvalidOperationException("返回的采集绑定与选中账号不一致。");
            loaded = state;
            if (state.AccountStatus != "disabled")
            {
                var available = (state.Options ?? []).Where(option => option.Selectable)
                    .Select(option => new CollectionBindingChoice(option.SecUid, option.Label));
                Choices = state.CanUnbind && !string.IsNullOrEmpty(state.CurrentSecUid)
                    ? [new CollectionBindingChoice("", "解除采集绑定"), ..available] : [..available];
            }
            Selected = Choices.FirstOrDefault(choice => choice.SecUid == state.CurrentSecUid);
            RefreshBinding();
        }
        catch (OperationCanceledException) when (lifetime.IsCancellationRequested) { }
        catch (Exception error) when (AccountTransport.IsExpected(error))
        {
            Error = AccountTransport.Explain(error, "暂时无法读取采集绑定，请重试。");
        }
        finally
        {
            Loading = false;
        }
    }

    private bool CanSave() => !Loading && !Saving &&
        (pending is not null || loaded is { } state && Selected is { } choice && choice.SecUid != state.CurrentSecUid);

    [RelayCommand(CanExecute = nameof(CanSave))]
    private async Task SaveAsync()
    {
        if (!CanSave())
            return;
        var request = pending ?? new ChangeCollectionBinding(loaded!.Revision, Selected!.SecUid, Guid.NewGuid().ToString("N"));
        Saving = true;
        Error = "";
        try
        {
            var result = await client.WriteAsync<SavedCollectionBinding>(HttpMethod.Post, $"/api/v2/accounts/{accountId}/identity",
                request, lifetime);
            if (!result.Ok || result.Id != accountId)
                throw new HttpRequestException("本机服务尚未确认这个账号的绑定操作。");
            pending = null;
            Saving = false;
            Close?.Invoke(true);
        }
        catch (OperationCanceledException) when (lifetime.IsCancellationRequested) { }
        catch (ServiceException error) when ((int)error.StatusCode is >= 400 and < 500)
        {
            pending = null;
            Saving = false;
            await LoadAsync();
            Error = error.Message;
        }
        catch (Exception error) when (AccountTransport.IsExpected(error))
        {
            pending = request;
            Error = AccountTransport.Explain(error, "暂未收到保存结果，可用相同选择重试。");
        }
        finally
        {
            Saving = false;
        }
    }

    [RelayCommand]
    private void Cancel()
    {
        if (CanClose)
            Close?.Invoke(false);
    }
}
