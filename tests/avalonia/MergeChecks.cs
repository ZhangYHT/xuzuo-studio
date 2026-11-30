using System.Text.Json;
using Avalonia.Controls;
using Avalonia.Threading;
using Avalonia.VisualTree;
using Xuzuo.Desktop;

internal static class MergeChecks
{
    internal static async Task VerifyAsync(Window owner)
    {
        var now = DateTimeOffset.Parse("2031-02-04T23:11:00+08:00");
        var bounds = new PublicationScheduleWindow("Asia/Shanghai", now, now.AddHours(2), now.AddDays(14),
            "2031-02-05", "2031-02-18");
        var json = new JsonSerializerOptions { PropertyNamingPolicy = JsonNamingPolicy.SnakeCaseLower };
        var sources = JsonSerializer.Deserialize<WorkItem[]>("""
            [
                {"id":"a","title":"图文甲","body":"文案甲","tags":["甲"],"kind":"image","revision":1,
                 "music_category":"卡点","assets":[{"id":"fig-a","name":"甲.png"}]},
                {"id":"b","title":"图文乙","body":"文案乙","tags":["乙"],"kind":"image","revision":8,
                 "music_category":"通用","assets":[{"id":"fig-b","name":"乙.png"}]}
            ]
            """, json)!;
        var attempts = new List<MergeWorksRequest>();
        var model = new MergeWorksViewModel(sources, bounds, request =>
        {
            attempts.Add(request);
            return attempts.Count == 1 ? Task.FromException<WorkMergeResult>(new HttpRequestException())
                : Task.FromResult(new WorkMergeResult("new-draft", 1));
        });
        var dialog = new MergeWorksWindow(model);
        var closed = dialog.ShowDialog<WorkMergeResult?>(owner);
        Dispatcher.UIThread.RunJobs();

        try
        {
            Require(model.CopySource is null && model.MusicCategory is null && model.ScheduleMode == -1,
                "Different copy and music plus a new schedule must require an explicit choice.");
            model.CopySource = model.CopySources[1];
            model.MusicCategory = "通用";
            await model.ConfirmCommand.ExecuteAsync(null);
            Require(attempts.Count == 0 && model.Error.Length > 0, "The merge must not send until the date choice is made.");
            model.ScheduleMode = 1;
            Dispatcher.UIThread.RunJobs();
            var picker = dialog.GetVisualDescendants().OfType<CalendarDatePicker>().Single();
            Require(picker.IsEffectivelyVisible && picker.DisplayDateStart == bounds.FirstDate, "Merge date must use the server window.");
            picker.SelectedDate = bounds.FirstDate;
            model.MoveDownCommand.Execute(null);
            await model.ConfirmCommand.ExecuteAsync(null);
            Require(attempts.Count == 1 && !model.CanEdit && !closed.IsCompleted, "Unknown result must retain the confirmed merge.");
            await model.ConfirmCommand.ExecuteAsync(null);
            var result = await closed.WaitAsync(TimeSpan.FromSeconds(3));
            var request = attempts[0];
            Require(result?.Id == "new-draft" && attempts.Count == 2 && ReferenceEquals(request, attempts[1]) &&
                request.Items.SequenceEqual([new MergeWorkSource("a", 1), new MergeWorkSource("b", 8)]) &&
                request.AssetIds.SequenceEqual(["fig-b", "fig-a"]) && request.Changes.Body == "文案乙" &&
                request.Changes.MusicCategory == "通用" &&
                request.Changes.Publication == new PublicationIntent("platform_scheduled", "2031-02-05"),
                "Merge must preserve source revisions, exact image order, chosen copy, music, and fresh date.");
        }
        finally
        {
            if (!closed.IsCompleted)
                dialog.Close();
        }
    }

    private static void Require(bool condition, string message)
    {
        if (!condition)
            throw new InvalidOperationException(message);
    }
}
