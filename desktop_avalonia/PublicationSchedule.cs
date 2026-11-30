using System.Globalization;
using CommunityToolkit.Mvvm.ComponentModel;

namespace Xuzuo.Desktop;

internal sealed record PublicationScheduleWindow(
    string Timezone, DateTimeOffset Now, DateTimeOffset MinAt, DateTimeOffset MaxAt, string MinDate, string MaxDate)
{
    public DateTime FirstDate => ParseDate(MinDate) ?? throw new InvalidOperationException("无法读取定时发布的可选范围。");
    public DateTime LastDate => ParseDate(MaxDate) ?? throw new InvalidOperationException("无法读取定时发布的可选范围。");
    public DateTime Today => Now.ToOffset(TimeSpan.FromHours(8)).Date;

    internal static DateTime? ParseDate(string? text) =>
        DateTime.TryParseExact(text, "yyyy-MM-dd", CultureInfo.InvariantCulture, DateTimeStyles.None, out var day) ? day : null;

    internal static string FormatDate(DateTime day) => day.ToString("yyyy-MM-dd", CultureInfo.InvariantCulture);
}

internal sealed partial class PublicationScheduleViewModel : ObservableObject
{
    private static readonly TimeSpan BeijingOffset = TimeSpan.FromHours(8);
    private readonly bool wasScheduled;
    private readonly DateTime? savedDate;
    private readonly string savedTime;
    private readonly DateTimeOffset minAt;
    private readonly DateTimeOffset maxAt;

    [ObservableProperty] private int modeIndex;
    [ObservableProperty] private DateTime? selectedDate;
    [ObservableProperty] private string time = "";

    public DateTime FirstDate { get; }
    public DateTime LastDate { get; }
    public DateTime CalendarMonth => SelectedDate ?? FirstDate;
    public bool ShowDate => ModeIndex == 1;
    public string Hint => !ShowDate ? ""
        : SelectedDate is null && savedDate is { } saved && (saved < FirstDate || saved > LastDate)
            ? $"已保存 {PublicationScheduleWindow.FormatDate(saved)}，已超出当前可选范围。只修改文案时可保留原日期。"
            : $"可选 {FirstDate:MM-dd} 至 {LastDate:MM-dd}，时刻按北京时间填写。";

    public PublicationScheduleViewModel(PublicationIntent? publication, PublicationScheduleWindow window)
    {
        FirstDate = window.FirstDate;
        LastDate = window.LastDate;
        minAt = window.MinAt.ToOffset(BeijingOffset);
        maxAt = window.MaxAt.ToOffset(BeijingOffset);
        wasScheduled = publication?.Mode == "platform_scheduled";
        savedDate = PublicationScheduleWindow.ParseDate(publication?.Date);
        savedTime = publication?.Time ?? "";
        time = savedTime;
        modeIndex = wasScheduled ? 1 : 0;
        if (wasScheduled && savedDate >= FirstDate && savedDate <= LastDate)
            selectedDate = savedDate;
    }

    partial void OnModeIndexChanged(int value)
    {
        OnPropertyChanged(nameof(ShowDate));
        OnPropertyChanged(nameof(Hint));
    }

    partial void OnSelectedDateChanged(DateTime? value)
    {
        if (ShowDate && Time.Trim().Length == 0 && DefaultMinute(value) is { } fallback)
            Time = fallback;
        OnPropertyChanged(nameof(Hint));
    }

    partial void OnTimeChanged(string value) => OnPropertyChanged(nameof(Hint));

    public PublicationIntent? ChangedIntent()
    {
        if (!ShowDate)
            return wasScheduled ? new PublicationIntent("immediate", null) : null;
        if (SelectedDate is null && wasScheduled && savedDate is { } saved &&
            (saved < FirstDate || saved > LastDate))
            return null;
        if (SelectedDate is not { } day || day.Date < FirstDate || day.Date > LastDate)
            throw new InvalidOperationException("请在日历中选择抖音定时发布日期。");
        day = day.Date;
        bool unchangedDay = wasScheduled && day == savedDate;
        string text = Time.Trim();
        if (text.Length == 0)
        {
            // An older day-only intent keeps its automatic minute until the user
            // chooses a moment or another day.
            if (unchangedDay)
                return null;
            throw new InvalidOperationException("请填写预约时刻，例如 20:00。");
        }
        if (!TryParseMinute(text, out var minute))
            throw new InvalidOperationException("请按 24 小时制填写预约时刻，例如 20:00。");
        string normalized = minute.ToString(@"hh\:mm", CultureInfo.InvariantCulture);
        var chosen = new DateTimeOffset(day + minute, BeijingOffset);
        if (chosen < minAt || chosen > maxAt)
            throw new InvalidOperationException($"预约时刻须在 {minAt:MM-dd HH:mm} 至 {maxAt:MM-dd HH:mm}（北京时间）之间。");
        if (unchangedDay && normalized == savedTime)
            return null;
        return new PublicationIntent("platform_scheduled", PublicationScheduleWindow.FormatDate(day), normalized);
    }

    private string? DefaultMinute(DateTime? value)
    {
        if (value is not { } day)
            return null;
        day = day.Date;
        DateTime candidate = day.AddHours(12);
        if (day == FirstDate && minAt.Date == day)
            candidate = minAt.DateTime.AddMinutes(5);   // leave room to queue and start
        if (candidate < minAt.DateTime)
            candidate = minAt.DateTime;
        if (candidate > maxAt.DateTime)
            candidate = maxAt.DateTime;
        return candidate.Date == day ? candidate.ToString("HH:mm", CultureInfo.InvariantCulture) : null;
    }

    private static bool TryParseMinute(string text, out TimeSpan minute)
    {
        minute = default;
        string[] parts = text.Split(':');
        if (parts.Length != 2 || parts[0].Length is < 1 or > 2 || parts[1].Length != 2)
            return false;
        if (!int.TryParse(parts[0], NumberStyles.None, CultureInfo.InvariantCulture, out int hour) ||
            !int.TryParse(parts[1], NumberStyles.None, CultureInfo.InvariantCulture, out int value) ||
            hour is < 0 or > 23 || value is < 0 or > 59)
            return false;
        minute = new TimeSpan(hour, value, 0);
        return true;
    }
}
