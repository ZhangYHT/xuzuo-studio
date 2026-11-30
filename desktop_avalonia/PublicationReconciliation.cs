using System.Text.Json;
using CommunityToolkit.Mvvm.ComponentModel;
using CommunityToolkit.Mvvm.Input;

namespace Xuzuo.Desktop;

internal sealed record ReconcilePublicationRequest(int ExpectedRevision, bool Confirmed, string Note, string IdempotencyKey);
internal sealed record ConfirmReceivedRequest(int ExpectedRevision, string AccountId, bool Confirmed, string IdempotencyKey);

internal sealed partial class PublicationReconciliationViewModel(
    string workLabel, string accountLabel, string? problem, int controlRevision,
    Func<Task>? openCreator, Func<ReconcilePublicationRequest, Task> resolve,
    string? accountId = null, Func<ConfirmReceivedRequest, Task>? confirmReceived = null) : ObservableObject
{
    private const string DefaultNote = "已在创作者后台核对，确认平台未接收这次投稿。";
    private ReconcilePublicationRequest? pending;
    private ConfirmReceivedRequest? pendingReceived;
    private bool? retryReceived;

    [ObservableProperty] private string note = "";
    [ObservableProperty] private bool confirmed;
    [ObservableProperty] private bool receivedConfirmed;
    [ObservableProperty] private bool busy;
    [ObservableProperty] private string message = "";

    public string WorkLabel { get; } = workLabel;
    public string AccountLabel { get; } = accountLabel;
    public string Problem { get; } = problem ?? "";
    public bool HasProblem => Problem.Length > 0;
    public bool HasCreator => openCreator is not null;
    public bool CanRecordReceived => accountId is not null && confirmReceived is not null;
    public bool CanUseControls => !Busy;
    public bool CanChangeOutcome => !Busy && retryReceived is null;
    public bool ConfirmedReceived { get; private set; }
    public string ResolveLabel => (retryReceived ?? ReceivedConfirmed) ? "登记平台已接收" : "确认平台未发布";
    public event Action<bool>? Close;

    partial void OnConfirmedChanged(bool value)
    {
        if (value)
            ReceivedConfirmed = false;
        ResolveCommand.NotifyCanExecuteChanged();
    }

    partial void OnReceivedConfirmedChanged(bool value)
    {
        if (value)
            Confirmed = false;
        OnPropertyChanged(nameof(ResolveLabel));
        ResolveCommand.NotifyCanExecuteChanged();
    }

    partial void OnBusyChanged(bool value)
    {
        OnPropertyChanged(nameof(CanUseControls));
        OnPropertyChanged(nameof(CanChangeOutcome));
        OnPropertyChanged(nameof(ResolveLabel));
        ResolveCommand.NotifyCanExecuteChanged();
    }

    private bool CanResolve() => !Busy && (retryReceived is not null || Confirmed || ReceivedConfirmed && CanRecordReceived);

    [RelayCommand]
    private Task OpenCreatorAsync() => openCreator is null ? Task.CompletedTask : ExecuteAsync(openCreator);

    [RelayCommand(CanExecute = nameof(CanResolve))]
    private Task ResolveAsync()
    {
        if (!CanResolve())
            return Task.CompletedTask;
        bool received = retryReceived ?? ReceivedConfirmed;
        return ExecuteAsync(async () =>
        {
            if (received)
            {
                pendingReceived ??= new ConfirmReceivedRequest(controlRevision, accountId!, true, Guid.NewGuid().ToString("N"));
                await confirmReceived!(pendingReceived);
            }
            else
            {
                string text = string.IsNullOrWhiteSpace(Note) ? DefaultNote : Note.Trim();
                if (pending is null || (retryReceived is null && pending.Note != text))
                    pending = new ReconcilePublicationRequest(controlRevision, true, text, Guid.NewGuid().ToString("N"));
                await resolve(pending);
            }
            ConfirmedReceived = received;
            Busy = false;
            Close?.Invoke(true);
        }, received);
    }

    [RelayCommand]
    private void Cancel()
    {
        if (!Busy)
            Close?.Invoke(false);
    }

    private async Task ExecuteAsync(Func<Task> action, bool? reconciliation = null)
    {
        if (Busy)
            return;
        Busy = true;
        Message = "";
        try
        {
            await action();
        }
        catch (ServiceException error) when ((int)error.StatusCode >= 500)
        {
            if (reconciliation is not null)
                retryReceived = reconciliation;
            Message = error.Message;
        }
        catch (InvalidOperationException error)
        {
            if (reconciliation is not null)
                retryReceived = null;
            Message = error.Message;
        }
        catch (Exception error) when (error is HttpRequestException or JsonException or OperationCanceledException)
        {
            if (reconciliation is not null)
                retryReceived = reconciliation;
            Message = "暂未收到操作结果。可以保持这条任务待核对，或继续核对此次操作。";
        }
        finally
        {
            Busy = false;
        }
    }
}
