using Avalonia;
using Avalonia.Controls;
using Avalonia.Headless;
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
        await VerifyQuickTileHoverAsync(window);
        await ClickAsync("查看已完成");
        Require(model.QueueCompleted && model.QueueRows.Length == 1, "Recent-publication shortcut must open the completed queue.");
        await OpenAsync("home");
        await ClickAsync("查看队列");
        Require(model.QueueIsProcessing && !model.IsRelatedQueue && model.SelectedQueueAccount?.Id is null &&
                model.SelectedQueueState?.Id is null && model.QueueRows.Length == 2,
            "The global Home shortcut must reset transient views and open the processing section.");
        Require(model.QueueRows.Single(row => row.IsChecked).Item.Id == paused.Item.Id,
            "Navigating from Home must retain previous explicit checks.");

        await VerifyUpdateHintAsync(window, model);

        await OpenAsync("home");
        model.StartGuideCommand.Execute(null);
        await model.NavigationLoad;
        Dispatcher.UIThread.RunJobs();
        Require(model.IsGuiding && model.SelectedGuideStep == model.GuideSteps[0] &&
                !model.GuidePreviousCommand.CanExecute(null),
            "The tour must open on the first step with no earlier step available.");
        Require(model.SelectedPage.Id == "accounts",
            "The tour must bring the screen of the current step on top before pointing at it.");

        // Simulate the poll's ApplyGuide with every step already complete: neither the
        // highlight nor the tour itself may be changed by background progress.
        model.ApplyGuide(new OnboardingProgress(true, true, true, true, true, true));
        Dispatcher.UIThread.RunJobs();
        Require(model.IsGuiding && model.SelectedGuideStep == model.GuideSteps[0] &&
                model.GuideCompletedCount == model.GuideSteps.Length && model.GuideSteps.All(step => step.Complete),
            "A refreshed all-complete progress must update completion only, without finishing or moving the tour.");
        await model.RefreshProgressAsync(CancellationToken.None);
        Dispatcher.UIThread.RunJobs();
        Require(model.IsGuiding && model.SelectedGuideStep == model.GuideSteps[0],
            "A real progress poll must leave the tour open on the same step.");

        await ClickAsync("下一步");
        Require(model.SelectedGuideStep == model.GuideSteps[1] && model.GuidePreviousCommand.CanExecute(null) &&
                model.SelectedPage.Id == "works",
            "Next must advance one step, enable Previous and move to that step's screen.");
        await ClickAsync("上一步");
        Require(model.SelectedGuideStep == model.GuideSteps[0] && model.GuideNextCommand.CanExecute(null) &&
                model.SelectedPage.Id == "accounts",
            "Previous must return to the earlier step and its screen.");

        // Only an explicit Finish or StopGuide ends the tour.
        model.GuideNextCommand.Execute(null);
        model.GuideNextCommand.Execute(null);
        model.GuideNextCommand.Execute(null);
        Dispatcher.UIThread.RunJobs();
        Require(model.IsGuiding && model.SelectedGuideStep == model.GuideSteps[3] && model.GuideNextCaption == "完成",
            "Stepping to the last page must turn Next into the Finish action without ending the tour.");
        await ClickAsync("完成");
        Require(!model.IsGuiding && model.ActionMessage.Contains("新手向导已完成"),
            "The Finish button must end the tour and confirm it in the action message.");
        model.StartGuideCommand.Execute(null);
        await model.NavigationLoad;
        Dispatcher.UIThread.RunJobs();
        Require(model.IsGuiding && model.SelectedGuideStep == model.GuideSteps[0],
            "Reopening the tour must start again from the first step.");
        await ClickAsync("退出引导");
        Require(!model.IsGuiding, "Leaving the tour must hide the overlay.");
        model.ClearQueueChecksCommand.Execute(null);
        Dispatcher.UIThread.RunJobs();

        async Task VerifyUpdateHintAsync(Window owner, ShellViewModel shell)
        {
            var hint = owner.GetVisualDescendants().OfType<Button>().Single(control => control.Name == "UpdateHint");
            Require(!hint.IsEffectivelyVisible, "The update hint must stay hidden while no release is available.");
            var updates = shell.RuntimePage!.Updates;
            updates.Update = new(new Version(99, 0, 0), "fixture.exe", 1, "",
                new Uri("https://github.com/"), new Uri("https://github.com/"), "隔离发行日志");
            updates.Phase = ReleaseUpdatePhase.Available;
            Dispatcher.UIThread.RunJobs();
            Require(updates.HasUnseenUpdate && hint.IsEffectivelyVisible &&
                    hint.GetVisualDescendants().OfType<TextBlock>().Any(text => text.Text == "发现新版本"),
                "An available release must show the update hint in the navigation rail.");
            Require(hint.GetValue(ToolTip.TipProperty) is string tip && tip.Contains("99.0.0"),
                "The hint must carry the discovered version from the update view model.");
            hint.Command!.Execute(hint.CommandParameter);
            await shell.NavigationLoad;
            Dispatcher.UIThread.RunJobs();
            Require(shell.SelectedPage.Id == "settings", "The update hint must open the runtime settings page.");
            updates.Update = null;
            updates.Phase = ReleaseUpdatePhase.Idle;
            Dispatcher.UIThread.RunJobs();
            Require(!hint.IsEffectivelyVisible, "The hint must disappear once the update is no longer available.");
        }

        async Task VerifyQuickTileHoverAsync(Window owner)
        {
            Dispatcher.UIThread.RunJobs();
            var tile = owner.GetVisualDescendants().OfType<Button>()
                .First(control => control.IsEffectivelyVisible && control.Classes.Contains("quickTile"));
            var root = tile.GetVisualDescendants().OfType<Border>()
                .First(border => border.Name == "PART_Root");
            var before = root.Background;
            var center = tile.TranslatePoint(new Point(tile.Bounds.Width / 2, tile.Bounds.Height / 2), owner)
                ?? throw new InvalidOperationException("The quick tile must be attached to the headless window.");
            owner.MouseMove(center);
            Dispatcher.UIThread.RunJobs();
            var hover = root.Background;
            bool hovered = tile.IsPointerOver;
            owner.MouseMove(new Point(0, 0));
            Dispatcher.UIThread.RunJobs();
            var card = owner.GetVisualDescendants().OfType<Border>().First(border =>
                border.IsEffectivelyVisible && border.Classes.Contains("card") &&
                border.GetVisualDescendants().Contains(tile));
            Require(hovered &&
                    hover is Avalonia.Media.ISolidColorBrush actual && actual.Color.A > 0 &&
                    before is Avalonia.Media.ISolidColorBrush idle && actual.Color != idle.Color &&
                    card.Background is Avalonia.Media.ISolidColorBrush surface && actual.Color != surface.Color,
                $"Hovering a quick tile must apply a visible gray distinct from the idle tile and its card " +
                $"(pointerOver={hovered}, before={before}, after={hover}, card={card.Background}).");
        }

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
