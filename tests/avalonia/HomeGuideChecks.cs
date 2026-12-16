using Avalonia.Controls;
using Avalonia.Threading;
using Avalonia.VisualTree;
using CommunityToolkit.Mvvm.Input;
using Xuzuo.Desktop;

internal static class HomeGuideChecks
{
    internal static async Task VerifyAsync(Window window, ShellViewModel model)
    {
        await ClickAsync("查看队列");
        var paused = model.QueueRows.Single(row => row.Item.State == "paused");
        paused.IsChecked = true;
        model.SelectedQueueAccount = model.QueueAccountOptions.Single(option => option.Id is not null);
        await model.QueueFilterLoad;
        model.SelectedQueueState = model.QueueStateOptions.Single(option => option.Id == "cancelled");
        await model.QueueFilterLoad;
        Require(model.QueueRows is [{ Item.State: "cancelled" }], "Fixture must have a transient state filter hiding the checked item.");

        await OpenAsync("home");
        await ClickAsync("查看已完成");
        Require(model.QueueCompleted && model.QueueRows.Length == 1, "Recent-publication shortcut must open the completed queue.");
        await OpenAsync("home");
        await ClickAsync("查看队列");
        Require(model.QueueIsProcessing && !model.IsRelatedQueue && model.SelectedQueueAccount?.Id is null &&
                model.SelectedQueueState?.Id is null && model.QueueRows.Length == 2,
            "The global Home shortcut must reset transient views and open the processing section.");
        Require(model.QueueRows.Single(row => row.IsChecked).Item.Id == paused.Item.Id,
            "Navigating from Home must retain previous explicit checks.");

        await OpenAsync("home");
        model.StartGuideCommand.Execute(null);
        await model.NavigationLoad;
        Dispatcher.UIThread.RunJobs();
        Require(model.IsGuiding && model.SelectedGuideStep == model.GuideSteps[0] &&
                !model.GuidePreviousCommand.CanExecute(null),
            "The tour must open on the first unfinished step with no earlier step available.");
        Require(model.SelectedPage.Id == "accounts",
            "The tour must bring the screen of the current step on top before pointing at it.");
        await ClickAsync("下一步");
        Require(model.SelectedGuideStep == model.GuideSteps[1] && model.GuidePreviousCommand.CanExecute(null) &&
                model.SelectedPage.Id == "works",
            "Next must advance one step, enable Previous and move to that step's screen.");
        await ClickAsync("上一步");
        Require(model.SelectedGuideStep == model.GuideSteps[0] && model.GuideNextCommand.CanExecute(null) &&
                model.SelectedPage.Id == "accounts",
            "Previous must return to the earlier step and its screen.");
        await ClickAsync("退出引导");
        Require(!model.IsGuiding, "Leaving the tour must hide the overlay.");
        model.ClearQueueChecksCommand.Execute(null);
        Dispatcher.UIThread.RunJobs();

        async Task OpenAsync(string page)
        {
            model.SelectedPage = model.Navigation.Single(item => item.Id == page);
            await model.NavigationLoad;
            Dispatcher.UIThread.RunJobs();
        }

        async Task ClickAsync(string label)
        {
            Dispatcher.UIThread.RunJobs();
            var button = window.GetVisualDescendants().OfType<Button>()
                .Single(control => control.IsEffectivelyVisible && Equals(control.Content, label));
            Require(button.IsEnabled, $"The visible shortcut {label} must be usable.");
            if (button.Command is IAsyncRelayCommand asyncCommand)
                await asyncCommand.ExecuteAsync(null);
            else
                button.Command!.Execute(null);
        }
    }

    private static void Require(bool condition, string message)
    {
        if (!condition)
            throw new InvalidOperationException(message);
    }
}
