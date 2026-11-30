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

        await OpenAsync("guide");
        Require(model.Guide?.PublicationDestination == OnboardingDestination.Processing,
            "An actionable queue must take precedence over previously received records.");
        await ClickAsync("查看待处理投稿");
        Require(model.IsQueue && model.QueueIsProcessing && model.QueueRows.Single(row => row.IsChecked).Item.Id == paused.Item.Id,
            "The guide label must lead to the same processing destination, preserving checked items.");
        model.ClearQueueChecksCommand.Execute(null);

        var noJobs = new OnboardingProgress(true, false, true, false, false, false);
        Require(noJobs.PublicationDestination == OnboardingDestination.Works &&
                (noJobs with { Received = true }).PublicationDestination == OnboardingDestination.Receipts &&
                (noJobs with { CompletedQueue = true }).PublicationDestination == OnboardingDestination.Completed,
            "Only available receipt or queue destinations should replace the works step.");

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
            await ((IAsyncRelayCommand)button.Command!).ExecuteAsync(null);
        }
    }

    private static void Require(bool condition, string message)
    {
        if (!condition)
            throw new InvalidOperationException(message);
    }
}
