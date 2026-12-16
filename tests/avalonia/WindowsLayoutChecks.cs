using Avalonia;
using Avalonia.Controls;
using Avalonia.Threading;
using Avalonia.VisualTree;
using Xuzuo.Desktop;

internal static class WindowsLayoutChecks
{
    internal static int Run(string address)
    {
        if (!OperatingSystem.IsWindows() || WorkspaceClient.ParseEndpoint(["--connect", address]) is not { } endpoint)
            return 2;

        AppBuilder.Configure<App>().UsePlatformDetect().SetupWithoutStarting();
        using var deadline = new CancellationTokenSource(TimeSpan.FromSeconds(30));
        int exitCode = 1;
        Dispatcher.UIThread.Post(async () =>
        {
            using var model = new ShellViewModel(endpoint);
            var window = new MainWindow(model) { Title = "序作 · 隔离布局验收", ShowActivated = false };
            try
            {
                window.Show();
                await LayoutAsync();
                var monitor = window.Screens.ScreenFromWindow(window) ?? throw new InvalidOperationException("No Win32 monitor for the test window.");
                var frame = window.FrameSize ?? throw new InvalidOperationException("No Win32 window frame.");
                var area = monitor.WorkingArea;
                var origin = window.Position;
                Require(window.TryGetPlatformHandle()?.Handle is { } handle && handle != IntPtr.Zero && monitor.Scaling == window.RenderScaling,
                    "A real desktop window must use the monitor scaling.");
                Require(origin.X >= area.X && origin.Y >= area.Y &&
                        origin.X + Math.Ceiling(frame.Width * monitor.Scaling) <= area.Right + 1 &&
                        origin.Y + Math.Ceiling(frame.Height * monitor.Scaling) <= area.Bottom + 1,
                    $"The initial frame {frame} at {origin} does not fit the monitor work area {area}.");
                Console.WriteLine($"Win32 work area {area.Width}×{area.Height} px; scale {monitor.Scaling:P0}; initial client {window.ClientSize}.");

                await model.LoadAsync();
                Require(model.Connection == "本机已连接", $"Failed to load the isolated workspace: {model.Message}");
                await VerifyPageAsync("home", "查看队列", "新建作品");
                await VerifyPageAsync("queue", "查看稿件", "下一页");
                await VerifyPageAsync("works", "新建作品", "编辑作品", "批量编辑");
                await VerifyPageAsync("accounts", model.AccountsPage!.AddCaption, "登录抖音", "创作者中心");
                await VerifyPageAsync("receipts", "查看记录", "导出本条");
                await VerifyPageAsync("trash", "查看详情", "恢复所选", "彻底删除…");
                await VerifyPageAsync("settings", "保存配置", "核对连接");
                await VerifyGuideAsync();
                exitCode = 0;
            }
            catch (Exception error)
            {
                Console.Error.WriteLine(error);
            }
            finally
            {
                window.Close();
                deadline.Cancel();
            }

            async Task VerifyGuideAsync()
            {
                model.NavigateCommand.Execute("works");
                await model.NavigationLoad;
                await LayoutAsync();
                model.StartGuideCommand.Execute(null);
                await model.NavigationLoad;
                await LayoutAsync();
                Require(model.IsGuiding && model.GuideSteps.Length == model.GuideStepTotal,
                    "The tour must offer every onboarding step.");
                foreach (string caption in new[] { "退出引导", "上一步", "下一步" })
                {
                    var button = window.GetVisualDescendants().OfType<Button>()
                        .SingleOrDefault(candidate => candidate.IsEffectivelyVisible && Equals(candidate.Content, caption));
                    Require(button is not null && FitsClient(button, window), $"guide: {caption} must fit the visible Win32 client.");
                }
                var callout = window.GetVisualDescendants().OfType<Border>()
                    .Single(control => control.Name == "GuideCallout" && control.IsEffectivelyVisible);
                Require(FitsClient(callout, window), "The guide callout must fit the visible Win32 client.");
                foreach (var step in model.GuideSteps)
                {
                    model.SelectedGuideStep = step;
                    await LayoutAsync();
                    Require(FitsClient(callout, window), $"guide step {step.Number} callout must fit the visible Win32 client.");
                }
                model.StopGuideCommand.Execute(null);
                await LayoutAsync();
                Require(!model.IsGuiding, "Leaving the tour must hide the overlay.");
                Console.WriteLine($"{model.SelectedPage.Label}: guided tour fits the client on every step.");
            }

            async Task VerifyPageAsync(string page, params string[] actions)
            {
                model.NavigateCommand.Execute(page);
                await model.NavigationLoad;
                await LayoutAsync();
                var buttons = window.GetVisualDescendants().OfType<Button>().Where(button => button.IsEffectivelyVisible).ToArray();
                foreach (string action in actions)
                {
                    var button = buttons.SingleOrDefault(button => Equals(button.Content, action));
                    Require(button is not null && FitsClient(button, window), $"{page}: {action} must fit the visible Win32 client.");
                }
                Console.WriteLine($"{model.SelectedPage.Label}: {actions.Length} actions inside client.");
            }
        });
        Dispatcher.UIThread.MainLoop(deadline.Token);
        return exitCode;
    }

    private static async Task LayoutAsync()
    {
        await Dispatcher.UIThread.InvokeAsync(() => { }, DispatcherPriority.Background);
    }

    private static bool FitsClient(Control control, Window window) =>
        control.Bounds.Width > 0 && control.Bounds.Height > 0 &&
        control.TranslatePoint(default, window) is { X: >= 0, Y: >= 0 } &&
        control.TranslatePoint(new Point(control.Bounds.Width, control.Bounds.Height), window) is { } bottom &&
        bottom.X <= window.ClientSize.Width + 1 && bottom.Y <= window.ClientSize.Height + 1;

    private static void Require(bool valid, string message)
    {
        if (!valid)
            throw new InvalidOperationException(message);
    }
}
