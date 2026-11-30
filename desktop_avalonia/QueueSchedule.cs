using System.Globalization;
using System.Text.Json;
using System.Text.Json.Serialization;
using CommunityToolkit.Mvvm.ComponentModel;
using CommunityToolkit.Mvvm.Input;

namespace Xuzuo.Desktop;

internal sealed record QueueScheduleRequest(int ExpectedRevision, string IdempotencyKey, PublicationIntent Publication,
    bool LocalSchedule, [property: JsonIgnore(Condition = JsonIgnoreCondition.WhenWritingNull)] string? LocalDueAt);

internal sealed partial class QueueScheduleViewModel : ObservableObject
{
    private static readonly TimeSpan BeijingOffset = TimeSpan.FromHours(8);
    private readonly DateTimeOffset now;
    private readonly int revision;
    private readonly Func<QueueScheduleRequest, Task> save;
    private readonly Dictionary<(PublicationIntent Intent, bool Enabled, string? Minute), string> requestIds = [];

    [ObservableProperty] private bool softwareScheduled;
    [ObservableProperty] private DateTime? selectedDate;
    [ObservableProperty] private TimeSpan? selectedTime;
    [ObservableProperty] private bool saving;
    [ObservableProperty] private string error = "";

    public string WorkLabel { get; }
    public string AccountLabel { get; }
    public DateTime FirstDate => now.Date;
    public DateTime CalendarMonth => SelectedDate ?? FirstDate;
    public bool CanUseControls => !Saving;
    public string TimeHint => TryGetMinute(out _) ? "北京时间 · 本机届时开始投稿"
        : "请选择未来日期和时间，使用北京时间。";
    public event Action<bool>? Close;

    internal QueueScheduleViewModel(string workLabel, string accountLabel, PublicationIntent? publication,
        string? localDueAt, PublicationScheduleWindow window, int controlRevision, Func<QueueScheduleRequest, Task> save)
    {
        WorkLabel = workLabel;
        AccountLabel = accountLabel;
        now = window.Now.ToOffset(BeijingOffset);
        revision = controlRevision;
        this.save = save;
        var date = PublicationScheduleWindow.ParseDate(publication?.Date);
        if (date >= FirstDate)
            selectedDate = date;
        if (DateTimeOffset.TryParse(localDueAt, CultureInfo.InvariantCulture, DateTimeStyles.None, out var appointment))
        {
            appointment = appointment.ToOffset(BeijingOffset);
            softwareScheduled = true;
            if (appointment >= now)
            {
                selectedDate = appointment.Date;
                selectedTime = appointment.TimeOfDay;
            }
        }
    }

    partial void OnSoftwareScheduledChanged(bool value) => SaveScheduleCommand.NotifyCanExecuteChanged();
    partial void OnSelectedDateChanged(DateTime? value) => RefreshMinute();
    partial void OnSelectedTimeChanged(TimeSpan? value) => RefreshMinute();

    partial void OnSavingChanged(bool value)
    {
        OnPropertyChanged(nameof(CanUseControls));
        SaveScheduleCommand.NotifyCanExecuteChanged();
    }

    private void RefreshMinute()
    {
        OnPropertyChanged(nameof(TimeHint));
        SaveScheduleCommand.NotifyCanExecuteChanged();
    }

    private bool TryGetMinute(out DateTimeOffset minute)
    {
        minute = default;
        if (SelectedDate is not { } day || SelectedTime is not { } time
            || time < TimeSpan.Zero || time >= TimeSpan.FromDays(1) || time.Ticks % TimeSpan.TicksPerMinute != 0)
            return false;
        minute = new DateTimeOffset(DateTime.SpecifyKind(day.Date + time, DateTimeKind.Unspecified), BeijingOffset);
        return minute > now;
    }

    private bool CanSaveSchedule() => SoftwareScheduled && !Saving && TryGetMinute(out _);

    [RelayCommand(CanExecute = nameof(CanSaveSchedule))]
    private Task SaveScheduleAsync() => CanSaveSchedule() && TryGetMinute(out var minute)
        ? SaveAsync(new PublicationIntent("platform_scheduled", PublicationScheduleWindow.FormatDate(minute.Date)),
            true, minute.ToString("yyyy-MM-dd'T'HH:mm:sszzz", CultureInfo.InvariantCulture))
        : Task.CompletedTask;

    [RelayCommand]
    private Task SaveImmediateAsync() => SaveAsync(new PublicationIntent("immediate", null), false, null);

    [RelayCommand]
    private void Cancel()
    {
        if (!Saving)
            Close?.Invoke(false);
    }

    private async Task SaveAsync(PublicationIntent intent, bool enabled, string? dueAt)
    {
        if (Saving)
            return;
        var key = (intent, enabled, dueAt);
        if (!requestIds.TryGetValue(key, out var requestId))
            requestIds.Add(key, requestId = Guid.NewGuid().ToString("N"));
        Saving = true;
        Error = "";
        try
        {
            await save(new QueueScheduleRequest(revision, requestId, intent, enabled, dueAt));
            Saving = false;
            Close?.Invoke(true);
        }
        catch (InvalidOperationException error)
        {
            Error = error.Message;
        }
        catch (Exception error) when (error is HttpRequestException or JsonException or OperationCanceledException)
        {
            Error = "暂未收到保存结果。可保留当前时间并重试。";
        }
        finally
        {
            Saving = false;
        }
    }
}
