using System.Text.Json;
using Avalonia.Controls;
using Avalonia.Threading;
using Avalonia.VisualTree;
using Xuzuo.Desktop;

internal static class ScheduleChecks
{
    private static readonly DateTimeOffset Now = DateTimeOffset.Parse("2031-02-04T23:11:00+08:00");
    private static readonly PublicationScheduleWindow Bounds = new("Asia/Shanghai", Now, Now.AddHours(2),
        Now.AddDays(14), "2031-02-05", "2031-02-18");
    private static readonly JsonSerializerOptions Json = new() { PropertyNamingPolicy = JsonNamingPolicy.SnakeCaseLower };

    internal static async Task VerifyAsync(Window owner)
    {
        await EditDraftAsync(owner, null);
        await EditDraftAsync(owner, new DateTime(2031, 2, 5));
        await SetFallbackAsync(owner);
    }

    private static async Task EditDraftAsync(Window owner, DateTime? newDate)
    {
        var work = JsonSerializer.Deserialize<WorkItem>("""
            {"id":"draft","title":"旧稿","revision":8,"kind":"image",
             "publication":{"mode":"platform_scheduled","date":"2031-02-03"}}
            """, Json)!;
        WorkChanges? changes = null;
        var editor = new WorkEditorViewModel(work, "", value =>
        {
            changes = value;
            return Task.CompletedTask;
        }, Bounds);
        var dialog = new WorkEditorWindow(editor);
        var closed = dialog.ShowDialog<bool>(owner);
        Dispatcher.UIThread.RunJobs();

        try
        {
            var picker = dialog.GetVisualDescendants().OfType<CalendarDatePicker>().Single();
            Require(picker.IsEffectivelyVisible && picker.DisplayDateStart == Bounds.FirstDate &&
                picker.DisplayDateEnd == Bounds.LastDate && picker.SelectedDate is null,
                "Native date selection must use the precise server date bounds.");
            Require(editor.Schedule?.Hint.Contains("2031-02-03") == true,
                "The expired saved date must remain understandable in the editor.");
            editor.Body = "只编辑文案";
            if (newDate.HasValue)
                picker.SelectedDate = newDate;
            await editor.SaveCommand.ExecuteAsync(null);
            Require(await closed.WaitAsync(TimeSpan.FromSeconds(3)) && changes is not null,
                "Saving the native library editor must complete.");
            var request = JsonSerializer.SerializeToElement(changes!.ForLibrary(8, "stable"), Json);
            if (newDate.HasValue)
                Require(request.GetProperty("publication").GetProperty("date").GetString() == "2031-02-05",
                    "Selecting a new calendar date must serialize the new Douyin intent.");
            else
                Require(!request.TryGetProperty("publication", out _), "Content-only editing must omit an expired schedule.");
        }
        finally
        {
            if (!closed.IsCompleted)
                dialog.Close();
        }
    }

    private static async Task SetFallbackAsync(Window owner)
    {
        QueueScheduleRequest? saved = null;
        var releaseSave = new TaskCompletionSource();
        var model = new QueueScheduleViewModel("测试图文", "离线渠道", new PublicationIntent("platform_scheduled", "2031-02-06"),
            null, Bounds, 3, request =>
            {
                saved = request;
                return releaseSave.Task;
            });
        var dialog = new QueueScheduleWindow(model);
        var closed = dialog.ShowDialog<bool>(owner);
        Dispatcher.UIThread.RunJobs();

        try
        {
            Require(!model.SoftwareScheduled && !model.SaveScheduleCommand.CanExecute(null),
                "Software scheduling requires an explicit opt-in and minute.");
            dialog.GetVisualDescendants().OfType<CheckBox>().Single().IsChecked = true;
            Dispatcher.UIThread.RunJobs();
            Require(!model.SaveScheduleCommand.CanExecute(null) && saved is null,
                "Enabling software scheduling alone must not change the task.");
            dialog.GetVisualDescendants().OfType<TimePicker>().Single().SelectedTime = new TimeSpan(9, 45, 0);
            Require(model.SaveScheduleCommand.CanExecute(null), "A valid future minute must enable the save button.");
            var saving = model.SaveScheduleCommand.ExecuteAsync(null);
            dialog.Close();
            Require(!closed.IsCompleted && model.Error.Contains("等待结果"), "A pending save must explain why closing is deferred.");
            releaseSave.SetResult();
            await saving;
            Require(await closed.WaitAsync(TimeSpan.FromSeconds(3)) &&
                saved is { ExpectedRevision: 3, LocalSchedule: true, LocalDueAt: "2031-02-06T09:45:00+08:00" },
                "Saving must record the exact selected Beijing minute, without requesting execution.");
        }
        finally
        {
            releaseSave.TrySetResult();
            if (!closed.IsCompleted)
                dialog.Close();
        }
    }

    private static void Require(bool success, string message)
    {
        if (!success)
            throw new InvalidOperationException(message);
    }
}
