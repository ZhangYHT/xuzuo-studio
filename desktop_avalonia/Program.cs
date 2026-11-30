using Avalonia;
using Avalonia.Media;
using System.Runtime.InteropServices;

namespace Xuzuo.Desktop;

internal static class Program
{
    internal const string UiFontFamily = "fonts:Inter#Inter";
    internal const string CjkFontFamily = "avares://Xuzuo.Desktop/Assets/Fonts#Noto Sans SC";

    [STAThread]
    public static int Main(string[] args)
    {
        if (args is ["--check-packaged-runtime"])
        {
            if (!OperatingSystem.IsWindows() || RuntimeInformation.ProcessArchitecture != Architecture.X64)
                return 2;
            BuildAvaloniaApp().SetupWithoutStarting();
            return 0;
        }
        return BuildAvaloniaApp().StartWithClassicDesktopLifetime(args);
    }

    public static AppBuilder BuildAvaloniaApp() => AppBuilder.Configure<App>()
        .UsePlatformDetect()
        .WithInterFont()
        .With(new FontManagerOptions
        {
            DefaultFamilyName = UiFontFamily,
            FontFallbacks =
            [
                new FontFallback { FontFamily = new FontFamily(CjkFontFamily) },
            ],
        })
        .LogToTrace();
}
