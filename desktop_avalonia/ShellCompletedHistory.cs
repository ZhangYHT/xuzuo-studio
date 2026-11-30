using System.Globalization;
using System.Windows.Input;
using CommunityToolkit.Mvvm.Input;

namespace Xuzuo.Desktop;

internal sealed record CompletedQueueHeading(QueueBatchGroup Group, bool Expanded, ICommand ToggleCommand)
{
    public string Marker => Expanded ? "▾" : "▸";
    public string Title => Group.Id == "legacy" ? "早期投稿（未分批）" : DateTimeOffset.TryParse(Group.CreatedAt, out var time)
        ? $"{time.ToOffset(TimeSpan.FromHours(8)).ToString("yyyy-MM-dd HH:mm:ss", CultureInfo.InvariantCulture)} 发布批次"
        : "发布批次";
    public string Count => $"{Group.Total} 条";
    public string AccessibleName => $"{(Expanded ? "收起" : "展开")} {Title}，{Count}";
}

internal sealed record CompletedQueueMemberPager(string Caption, bool CanPrevious, bool CanNext, ICommand MoveCommand);

internal sealed partial class ShellViewModel
{
    private const int CompletedGroupPageSize = 20;
    private QueuePage? completedHistory;
    private object[] completedEntries = [];
    private string? requestedCompletedGroup;
    private int completedMemberOffset;

    private bool RequestCompletedGroups => queueSection == "completed" && queueBatch is null && queueWork is null;
    private bool ShowsCompletedGroups => QueueCompleted && queueBatch is null && queueWork is null;
    private int QueueDisplayPageSize => RequestCompletedGroups ? CompletedGroupPageSize : QueuePageSize;

    public object[] QueueEntries => ShowsCompletedGroups ? completedEntries : QueueRows;
    public object? CurrentQueueEntry
    {
        get => CurrentQueueRow;
        set => CurrentQueueRow = value as QueueRow;
    }

    public string PreviousQueuePageCaption => ShowsCompletedGroups ? "上页批次" : "上一页";
    public string NextQueuePageCaption => ShowsCompletedGroups ? "下页批次" : "下一页";

    private void ResetCompletedHistory()
    {
        requestedCompletedGroup = null;
        completedMemberOffset = 0;
    }

    private string CompletedHistoryQuery() => !RequestCompletedGroups ? ""
        : $"&group_batches=1&member_offset={completedMemberOffset}&member_limit={QueuePageSize}" +
          (requestedCompletedGroup is null ? "" : "&expanded_group=" + Uri.EscapeDataString(requestedCompletedGroup));

    private void SetCompletedHistory(QueuePage? history, bool includeMembers = true)
    {
        completedHistory = history;
        var entries = new List<object>();
        foreach (var group in history?.Groups ?? [])
        {
            bool expanded = includeMembers && group.Id == history!.ExpandedGroup;
            entries.Add(new CompletedQueueHeading(group, expanded, ToggleCompletedGroupCommand));
            if (!expanded)
                continue;
            if (group.Total > history!.MemberLimit && QueueRows.Length != 0)
            {
                int end = history.MemberOffset + QueueRows.Length;
                entries.Add(new CompletedQueueMemberPager($"本批 {history.MemberOffset + 1}–{end} / {group.Total}",
                    history.MemberOffset > 0, end < group.Total, MoveCompletedMembersCommand));
            }
            entries.AddRange(QueueRows);
        }
        completedEntries = entries.ToArray();
        OnPropertyChanged(nameof(QueueEntries));
        OnPropertyChanged(nameof(CanCheckQueueFolder));
        OnPropertyChanged(nameof(PreviousQueuePageCaption));
        OnPropertyChanged(nameof(NextQueuePageCaption));
    }

    [RelayCommand]
    private Task ToggleCompletedGroupAsync(string groupId)
    {
        if (!IsQueue || !RequestCompletedGroups || Changing || completedHistory?.Groups?.Any(group => group.Id == groupId) != true)
            return Task.CompletedTask;
        requestedCompletedGroup = completedHistory.ExpandedGroup == groupId ? "none" : groupId;
        completedMemberOffset = 0;
        return LoadCompletedMembersAsync();
    }

    [RelayCommand]
    private Task MoveCompletedMembersAsync(string direction)
    {
        if (!IsQueue || !RequestCompletedGroups || Changing || completedHistory is not { ExpandedGroup: { } id, MemberLimit: > 0 } history ||
            history.Groups?.FirstOrDefault(group => group.Id == id) is not { } group)
            return Task.CompletedTask;
        int step = direction == "next" ? history.MemberLimit : -history.MemberLimit;
        int next = history.MemberOffset + step;
        if (next < 0 || next >= group.Total)
            return Task.CompletedTask;
        requestedCompletedGroup = id;
        completedMemberOffset = next;
        return LoadCompletedMembersAsync();
    }

    private Task LoadCompletedMembersAsync()
    {
        QueueRows = [];
        CurrentQueueRow = null;
        SetCompletedHistory(completedHistory, includeMembers: false);
        return LoadAsync();
    }
}
