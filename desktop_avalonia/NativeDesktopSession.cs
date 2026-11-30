using Avalonia.Controls;
using Avalonia.Controls.ApplicationLifetimes;
using Avalonia.Threading;

namespace Xuzuo.Desktop;

internal static class NativeDesktopSession
{
    public const string Flag = "--supervised";

    public static void Attach(IClassicDesktopStyleApplicationLifetime desktop, Window window, Uri endpoint)
    {
        window.Opened += (_, _) => _ = SendReadinessAsync(endpoint);
        // A Windows console text reader can block in ReadLineAsync. Keep it off the UI thread.
        _ = Task.Run(() => ReadControlAsync(desktop, window));
    }

    private static async Task SendReadinessAsync(Uri endpoint)
    {
        try
        {
            using var client = new WorkspaceClient(endpoint);
            var health = await client.GetAsync<ServiceHealth>("/api/health");
            if (health.Service != "XuzuoStudio"
                || WorkspaceClient.ExpectedInstance is { } expected && health.InstanceId != expected)
            {
                Console.WriteLine("unavailable");
                return;
            }
            var overview = await client.GetAsync<Overview>("/api/v4/overview");
            Console.WriteLine(string.IsNullOrEmpty(overview.Cursor) ? "unavailable" : "ready");
        }
        catch (Exception error) when (error is HttpRequestException or InvalidOperationException
                                      or OperationCanceledException or System.Text.Json.JsonException or IOException)
        {
            try { Console.WriteLine("unavailable"); }
            catch (IOException) { }
        }
    }

    private static async Task ReadControlAsync(IClassicDesktopStyleApplicationLifetime desktop, Window window)
    {
        try
        {
            while (await Console.In.ReadLineAsync() is { } message)
            {
                if (message == "stop")
                    break;
                if (message == "activate")
                    await Dispatcher.UIThread.InvokeAsync(() =>
                    {
                        if (window.WindowState == WindowState.Minimized)
                            window.WindowState = WindowState.Normal;
                        window.Activate();
                    });
            }
        }
        catch (IOException) { }
        // The launcher's pipe also closes if its process exits unexpectedly.
        await Dispatcher.UIThread.InvokeAsync(() => desktop.Shutdown());
    }
}
