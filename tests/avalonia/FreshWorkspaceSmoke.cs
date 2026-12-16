using Avalonia;
using Avalonia.Controls;
using Avalonia.Headless;
using Avalonia.Threading;
using Avalonia.VisualTree;
using Xuzuo.Desktop;

internal static class FreshWorkspaceSmoke
{
    public static int Run(string address, string installMarker)
    {
        if (WorkspaceClient.ParseEndpoint(["--connect", address]) is not { } endpoint)
            return 2;
        AppBuilder.Configure<App>()
            .UseSkia()
            .UseHeadless(new AvaloniaHeadlessPlatformOptions { UseHeadlessDrawing = false })
            .SetupWithoutStarting();
        using var deadline = new CancellationTokenSource(TimeSpan.FromSeconds(25));
        int result = 1;
        Dispatcher.UIThread.Post(async () =>
        {
            using var shell = new ShellViewModel(endpoint);
            var window = new MainWindow { DataContext = shell, Width = 900, Height = 610 };
            try
            {
                window.Show();
                await shell.LoadAsync();
                Require(shell.IsHome && shell.Statistics.Length > 0 && shell.Statistics.All(item => item.Value == "0"),
                    "The actual first window must be a fresh empty workspace.");
                shell.StartGuideCommand.Execute(null);
                await shell.NavigationLoad;
                Dispatcher.UIThread.RunJobs();
                Require(shell.IsGuiding && shell.SelectedPage.Id == "accounts" &&
                        shell.Guide is { ActiveAccount: false, Works: false, ChromeInstalled: false } &&
                        VisibleChromeHint(window), "The first-use tour must explain the missing Chrome prerequisite.");
                shell.StopGuideCommand.Execute(null);
                Dispatcher.UIThread.RunJobs();
                await OpenAsync("accounts");
                var catalog = shell.AccountsPage!;
                Require(catalog.Rows.Length == 0 && catalog.PendingLogin is null && !catalog.CanAdd && VisibleChromeHint(window),
                    "An empty account view must show Chrome instructions before trying to open a window.");
                var add = window.GetVisualDescendants().OfType<Button>().Single(button => button.IsEffectivelyVisible &&
                    Equals(button.Content, "添加账号"));
                Require(!add.IsEnabled, "The actual add control must not start a known unavailable browser.");
                await OpenAsync("works");
                var import = window.GetVisualDescendants().OfType<SplitButton>().Single(control => control.IsEffectivelyVisible &&
                    Equals(control.Content, "导入文件／ZIP"));
                Require(import.IsEnabled && shell.Rows.Length == 0, "A missing Chrome install must leave the empty library and import usable.");

                await OpenAsync("accounts");
                using var login = catalog.LoginDialog();
                await login.OpenAsync();
                Require(login.Session is { Status: "error", Code: "chrome_missing", CanRetry: true } &&
                        login.Instructions.Contains("Google Chrome"), "A loss of Chrome between opening and launch must stay retryable.");
                string pendingId = login.Session!.Id;
                File.WriteAllText(installMarker, "synthetic installed browser");
                await catalog.LoadAsync(deadline.Token);
                Require(catalog.ChromeInstalled == true && catalog.CanAdd && !VisibleChromeHint(window),
                    "A refresh after installation must enable account addition again.");
                await login.BeginOrRetryCommand.ExecuteAsync(null);
                Require(login.Session is { Status: "waiting_login" } ready && ready.Id == pendingId && catalog.Rows.Length == 0,
                    "Retry must resume the original session and wait for identity before creating an account.");
                result = 0;

                async Task OpenAsync(string page)
                {
                    shell.SelectedPage = shell.Navigation.Single(item => item.Id == page);
                    await shell.NavigationLoad;
                    Dispatcher.UIThread.RunJobs();
                }
            }
            catch (Exception error) { Console.Error.WriteLine(error); }
            finally
            {
                window.Close();
                deadline.Cancel();
            }
        });
        Dispatcher.UIThread.MainLoop(deadline.Token);
        return result;
    }

    private static bool VisibleChromeHint(Window window) => window.GetVisualDescendants().OfType<TextBlock>().Any(control =>
        control.IsEffectivelyVisible && control.Text?.Contains("未找到 Google Chrome", StringComparison.Ordinal) == true);

    private static void Require(bool condition, string message)
    {
        if (!condition)
            throw new InvalidOperationException(message);
    }
}
