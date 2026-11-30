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
        Window.WindowOpenedEvent.AddClassHandler<Window>((window, _) => UserPreferences.ApplyDensity(window));
        if (ApplicationLifetime is IClassicDesktopStyleApplicationLifetime desktop)
        {
            var args = desktop.Args ?? [];
            bool supervised = args is [.., NativeDesktopSession.Flag];
            var endpoint = WorkspaceClient.ParseEndpoint(supervised ? args[..^1] : args);
            if (supervised && endpoint is null)
                throw new ArgumentException("Invalid local workspace endpoint for the native desktop.");
            var window = new MainWindow(new ShellViewModel(endpoint));
            desktop.MainWindow = window;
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
        }
        base.OnFrameworkInitializationCompleted();
    }
}
