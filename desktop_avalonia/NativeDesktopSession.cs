using System.Text;
using Avalonia.Controls;
using Avalonia.Controls.ApplicationLifetimes;
using Avalonia.Threading;

namespace Xuzuo.Desktop;

internal static class NativeDesktopSession
{
    public const string Flag = "--supervised";
    internal const string UpdateInstallPrefix = "update-install ";
    internal const string UpdateInstallAccepted = "update-install-accepted";
    internal const string UpdateInstallRejected = "update-install-rejected";
    internal const string UpdateInstallCancel = "update-install-cancel";
    private static volatile TaskCompletionSource<bool>? installResponse;

    /// <summary>The launcher owns the workspace lifecycle when this window is a supervised child.</summary>
    internal static bool IsSupervised { get; private set; }

    public static void Attach(IClassicDesktopStyleApplicationLifetime desktop, Window window, Uri endpoint)
    {
        IsSupervised = true;
        window.Opened += (_, _) => _ = SendReadinessAsync(endpoint);
        // A Windows console text reader can block in ReadLineAsync. Keep it off the UI thread.
        _ = Task.Run(() => ReadControlAsync(desktop, window));
    }

    /// <summary>Encodes an installer path for the launcher; base64 keeps redirected-console encoding out of the path.</summary>
    internal static string EncodeUpdateInstallRequest(string installerPath) =>
        UpdateInstallPrefix + Convert.ToBase64String(Encoding.UTF8.GetBytes(installerPath));

    /// <summary>Asks the launcher to install the already verified installer after this window exits.</summary>
    internal static async Task<bool> RequestUpdateInstallAsync(string installerPath, CancellationToken cancellation)
    {
        if (!IsSupervised || string.IsNullOrEmpty(installerPath))
            return false;
        var response = new TaskCompletionSource<bool>(TaskCreationOptions.RunContinuationsAsynchronously);
        installResponse = response;
        try
        {
            Console.Out.WriteLine(EncodeUpdateInstallRequest(installerPath));
            Console.Out.Flush();
            using var deadline = CancellationTokenSource.CreateLinkedTokenSource(cancellation);
            deadline.CancelAfter(TimeSpan.FromSeconds(20));
            try
            {
                return await response.Task.WaitAsync(deadline.Token);
            }
            catch (OperationCanceledException)
            {
                return false;
            }
        }
        catch (IOException)
        {
            return false;
        }
        finally
        {
            installResponse = null;
        }
    }

    /// <summary>Withdraws a request whose acknowledgement never arrived so the launcher stops awaiting it.</summary>
    internal static void CancelUpdateInstall()
    {
        if (!IsSupervised)
            return;
        try
        {
            Console.Out.WriteLine(UpdateInstallCancel);
            Console.Out.Flush();
        }
        catch (IOException)
        {
            // The launcher is already gone; there is nothing left to cancel.
        }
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
                if (message == UpdateInstallAccepted)
                {
                    installResponse?.TrySetResult(true);
                    continue;
                }
                if (message == UpdateInstallRejected)
                {
                    installResponse?.TrySetResult(false);
                    continue;
                }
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
