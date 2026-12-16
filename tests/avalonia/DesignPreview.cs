using Avalonia;
using Avalonia.Controls;
using Avalonia.Headless;
using Avalonia.Media.Imaging;
using Avalonia.Styling;
using Avalonia.Threading;
using Avalonia.VisualTree;
using Xuzuo.Desktop;

/// <summary>Renders every page in both themes against the isolated fixture service (design review artefacts).</summary>
internal static class DesignPreview
{
    private static readonly (string Id, string Name)[] Pages =
    [
        ("home", "01-workbench"), ("queue", "02-queue"), ("works", "03-works"), ("accounts", "04-accounts"),
        ("receipts", "05-receipts"), ("trash", "06-trash"), ("settings", "07-settings"),
    ];

    internal static int Run(string address, string output)
    {
        if (WorkspaceClient.ParseEndpoint(["--connect", address]) is not { } endpoint)
            return 2;
        AppBuilder.Configure<App>()
            .UseSkia()
            .UseHeadless(new AvaloniaHeadlessPlatformOptions { UseHeadlessDrawing = false })
            .SetupWithoutStarting();
        using var deadline = new CancellationTokenSource(TimeSpan.FromSeconds(180));
        int exitCode = 1;
        Dispatcher.UIThread.Post(async () =>
        {
            using var model = new ShellViewModel(endpoint);
            var window = new MainWindow(model) { Width = 1280, Height = 780 };
            try
            {
                window.Show();
                await model.LoadAsync();
                Directory.CreateDirectory(output);
                foreach (var (id, name) in Pages)
                {
                    model.NavigateCommand.Execute(id);
                    await model.NavigationLoad;
                    await Settle();
                    Capture(window, Path.Combine(output, $"light-{name}.png"));
                    if (Application.Current is { } app)
                        app.RequestedThemeVariant = ThemeVariant.Dark;
                    await Settle();
                    Capture(window, Path.Combine(output, $"dark-{name}.png"));
                    if (Application.Current is { } restore)
                        restore.RequestedThemeVariant = ThemeVariant.Light;
                    await Settle();
                }
                model.StartGuideCommand.Execute(null);
                await model.NavigationLoad;
                await Settle();
                Capture(window, Path.Combine(output, "light-08-guide.png"));
                if (Application.Current is { } tourApp)
                    tourApp.RequestedThemeVariant = ThemeVariant.Dark;
                await Settle();
                Capture(window, Path.Combine(output, "dark-08-guide.png"));
                if (Application.Current is { } tourRestore)
                    tourRestore.RequestedThemeVariant = ThemeVariant.Light;
                model.StopGuideCommand.Execute(null);
                await Settle();
                if (WorkspaceClient.ParseEndpoint(["--connect", address]) is { } dialogsEndpoint)
                    await DialogPreview.CaptureAsync(window, dialogsEndpoint, Path.Combine(output, "dialogs"));
                foreach (var width in new[] { 1076 })
                {
                    window.Width = width;
                    window.Height = 536;
                    model.NavigateCommand.Execute("home");
                    await model.NavigationLoad;
                    await Settle();
                    Capture(window, Path.Combine(output, $"dense-{width}-home.png"));
                    model.NavigateCommand.Execute("queue");
                    await model.NavigationLoad;
                    await Settle();
                    Capture(window, Path.Combine(output, $"dense-{width}-queue.png"));
                }
                window.Width = 1280;
                window.Height = 780;
                foreach (var density in new[] { "compact", "comfortable", "spacious" })
                {
                    window.Classes.Remove("density-compact");
                    window.Classes.Remove("density-default");
                    window.Classes.Remove("density-spacious");
                    window.Classes.Add("density-" + density);
                    model.NavigateCommand.Execute("works");
                    await model.NavigationLoad;
                    await Settle();
                    Capture(window, Path.Combine(output, $"density-{density}-works.png"));
                }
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
        });
        Dispatcher.UIThread.MainLoop(deadline.Token);
        return exitCode;
    }

    private static async Task Settle()
    {
        for (int i = 0; i < 3; i++)
        {
            await Task.Delay(60);
            Dispatcher.UIThread.RunJobs();
        }
    }

    private static void Capture(Window window, string path)
    {
        using var frame = window.CaptureRenderedFrame();
        frame?.Save(path, PngBitmapEncoderOptions.Default);
        Console.WriteLine($"{Path.GetFileName(path)} {frame?.PixelSize}");
    }
}
