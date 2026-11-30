using Avalonia;
using Avalonia.Controls;
using Avalonia.Headless;
using Avalonia.Threading;
using Avalonia.VisualTree;
using Xuzuo.Desktop;

internal static class QueueCatchUpChecks
{
    internal static int Run(string endpointArg)
    {
        if (WorkspaceClient.ParseEndpoint(["--connect", endpointArg]) is not { } endpoint)
            return 2;
        AppBuilder.Configure<App>()
            .UseSkia()
            .UseHeadless(new AvaloniaHeadlessPlatformOptions { UseHeadlessDrawing = false })
            .SetupWithoutStarting();
        using var deadline = new CancellationTokenSource(TimeSpan.FromSeconds(30));
        int exitCode = 1;
        Dispatcher.UIThread.Post(async () =>
        {
            using var model = new ShellViewModel(endpoint);
            var window = new MainWindow { DataContext = model, Width = 1076, Height = 536 };
            try
            {
                window.Show();
                await VerifyAsync(window, model, endpoint);
                exitCode = 0;
            }
            catch (Exception error) { Console.Error.WriteLine(error); }
            finally
            {
                window.Close();
                deadline.Cancel();
            }
        });
        Dispatcher.UIThread.MainLoop(deadline.Token);
        return exitCode;
    }

    private static async Task VerifyAsync(Window window, ShellViewModel model, Uri endpoint)
    {
        model.SelectedPage = model.Navigation.Single(item => item.Id == "queue");
        await model.NavigationLoad;
        var catchUp = Find("立即补发");
        Require(!catchUp.IsEffectivelyVisible, "The action must stay hidden without an expired selection.");
        using var client = new WorkspaceClient(endpoint);
        var queue = await client.GetAsync<QueuePage>("/api/v4/publication-queue?section=processing");
        Require(!queue.ClaimingEnabled && queue.Items.Length == 2, "Fixture must expose two expired schedules and paused claiming.");
        var first = queue.Items.Single(item => item.WorkLabel == "隔离补发稿");
        var second = queue.Items.Single(item => item.WorkLabel == "隔离同批稿");
        model.DisplayQueue(queue with
        {
            Items = [first with { AllowedActions = ["configure-schedule"] }, second]
        });
        Select(first.Id);
        Require(!catchUp.IsEffectivelyVisible && model.CanSetQueueSchedule,
            "A denied catch-up must stay hidden without sacrificing the separate reschedule control.");
        model.DisplayQueue(queue);
        Select(first.Id);
        model.DispatchMode = "isolated";
        Dispatcher.UIThread.RunJobs();
        Require(!catchUp.IsEffectivelyVisible, "Sandboxed dispatch must never expose a publish action.");
        model.DispatchMode = "ready";
        Dispatcher.UIThread.RunJobs();
        Require(catchUp.IsEffectivelyVisible && model.CanSetQueueSchedule && catchUp.IsEnabled,
            "An eligible expired task must expose both its catch-up and existing reschedule controls.");
        var top = catchUp.TranslatePoint(new Point(0, 0), window);
        Require(top is { Y: >= 0 } origin && origin.Y + catchUp.Bounds.Height <= window.ClientSize.Height + 1,
            "The expired-task action must stay in the compact queue viewport.");

        int prompts = 0;
        model.ConfirmAction = (title, prompt, caption) =>
        {
            Require(title == "立即补发" && caption == title && prompt.Contains("隔离补发稿") && prompt.Contains("隔离排期账号") &&
                    prompt.Contains("2031-02-02 12:00") && !prompt.Contains("隔离同批稿"),
                "Confirmation must identify the original scoped work, account, and scheduled minute.");
            if (++prompts == 2)
                Select(second.Id);
            return Task.FromResult(prompts == 2);
        };
        await model.PublishMissedScheduleCommand.ExecuteAsync(null);
        var declined = await client.GetAsync<QueuePage>("/api/v4/publication-queue?section=processing");
        Require(model.ActionMessage.Length == 0 && declined.Items.All(item => item.State == "expired") &&
                declined.Items.Single(item => item.Id == first.Id).ControlRevision == first.ControlRevision,
            "Declining the prompt must not change the task or its authority.");
        await model.PublishMissedScheduleCommand.ExecuteAsync(null);
        Require(prompts == 2 && model.ActionMessage == "已安排本条立即补发。" &&
                model.QueueRows.Single(row => row.Item.Id == first.Id).Item.State == "queued" &&
                model.QueueRows.Single(row => row.Item.Id == second.Id).Item.State == "expired",
            "Confirming must enqueue exactly the original highlighted task, even if the highlight changes while the prompt is open.");

        Button Find(string label) => window.GetVisualDescendants().OfType<Button>().Single(button => Equals(button.Content, label));
        void Select(string id)
        {
            model.CurrentQueueRow = model.QueueRows.Single(row => row.Item.Id == id);
            Dispatcher.UIThread.RunJobs();
        }
    }

    private static void Require(bool condition, string message)
    {
        if (!condition)
            throw new InvalidOperationException(message);
    }
}