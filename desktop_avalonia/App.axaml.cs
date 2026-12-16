using Avalonia;
using Avalonia.Controls;
using Avalonia.Controls.ApplicationLifetimes;
using Avalonia.Markup.Xaml;
using Avalonia.Threading;

namespace Xuzuo.Desktop;

public sealed partial class App : Application
{
    public override void Initialize()
    {
        AvaloniaXamlLoader.Load(this);
        UserPreferences.ApplyTheme(this);
    }

    public override void OnFrameworkInitializationCompleted()
    {
        Window.WindowOpenedEvent.AddClassHandler<Window>((window, _) =>
        {
            UserPreferences.ApplyDensity(window);
            if (window.Owner is not Window owner)
                return;
            // A dialog inherits the application identity of the window that opened it.
            window.Icon ??= owner.Icon;
            WindowPlacement.FitInitialWindowsPlacement(window);
        });
        if (ApplicationLifetime is IClassicDesktopStyleApplicationLifetime desktop)
        {
            var args = desktop.Args ?? [];
            bool supervised = args is [.., NativeDesktopSession.Flag];
            var endpoint = WorkspaceClient.ParseEndpoint(supervised ? args[..^1] : args);
            if (supervised && endpoint is null)
                throw new ArgumentException("Invalid local workspace endpoint for the native desktop.");
            var splash = new SplashWindow();
            desktop.MainWindow = splash;
            _ = StartDesktopAsync(desktop, endpoint, supervised, splash);
        }
        base.OnFrameworkInitializationCompleted();
    }

    private static async Task StartDesktopAsync(IClassicDesktopStyleApplicationLifetime desktop, Uri? endpoint,
        bool supervised, SplashWindow splash)
    {
        var started = System.Diagnostics.Stopwatch.StartNew();
        try
        {
            // Let the splash render before the main window is created. The main
            // window owns the HTTP load, so the splash stays until it reports ready.
            await Task.Delay(650);
            var window = new MainWindow(new ShellViewModel(endpoint));
            var ready = new TaskCompletionSource<bool>(TaskCreationOptions.RunContinuationsAsynchronously);
            window.Ready += () => ready.TrySetResult(true);
            Dispatcher.UIThread.UnhandledException += (_, failure) =>
            {
                if (failure.Exception is OutOfMemoryException or AccessViolationException ||
                    window.DataContext is not ShellViewModel model)
                    return;
                // Event handlers and asynchronous commands resume on the UI dispatcher.
                // The operation may have reached the service, so never retry a write here.
                model.Message = "界面操作遇到错误。请返回工作台刷新，核对操作结果。";
                System.Diagnostics.Trace.TraceError("Desktop UI failure: {0}", failure.Exception.GetType().Name);
                failure.Handled = true;
            };
            if (supervised)
                NativeDesktopSession.Attach(desktop, window, endpoint!);
            desktop.MainWindow = window;
            window.Opacity = 0;
            window.ShowInTaskbar = false;
            window.Show();
            await Task.WhenAny(ready.Task, Task.Delay(3500));
            int remaining = 1200 - (int)started.ElapsedMilliseconds;
            if (remaining > 0)
                await Task.Delay(remaining);
            await splash.FadeOutAsync();
            window.Opacity = 1;
            window.ShowInTaskbar = true;
            window.Activate();
            splash.Close();
        }
        catch (Exception error)
        {
            System.Diagnostics.Trace.TraceError("Desktop startup failed: {0}", error);
            splash.Close();
            desktop.Shutdown();
        }
    }
}
