using Avalonia;
using Avalonia.Controls;
using Avalonia.Controls.Documents;
using Avalonia.Controls.Presenters;
using Avalonia.Headless;
using Avalonia.Media;
using Avalonia.Threading;
using Avalonia.VisualTree;
using System.Reflection;
using Xuzuo.Desktop;

internal static class TooltipChecks
{
    internal static int Run()
    {
        AppBuilder.Configure<App>().UseSkia()
            .UseHeadless(new AvaloniaHeadlessPlatformOptions { UseHeadlessDrawing = false })
            .SetupWithoutStarting();
        int result = 1;
        Dispatcher.UIThread.Post(() =>
        {
            try
            {
                Verify();
                Console.WriteLine("Tooltip contrast and content color inherited from the theme.");
                result = 0;
            }
            catch (Exception error)
            {
                Console.Error.WriteLine(error);
            }
        });
        Dispatcher.UIThread.RunJobs();
        return result;
    }

    private static void Verify()
    {
        var target = new TextBlock { Text = "AAA宝图批发商" };
        ToolTip.SetTip(target, "AAA宝图批发商");
        ToolTip.SetShowDelay(target, 0);
        var window = new Window { Width = 360, Height = 180, Content = target };
        try
        {
            window.Show();
            Dispatcher.UIThread.RunJobs();
            ToolTip.SetIsOpen(target, true);
            Dispatcher.UIThread.RunJobs();
            var attached = typeof(ToolTip).GetField("ToolTipProperty", BindingFlags.Static | BindingFlags.Public | BindingFlags.NonPublic)
                ?.GetValue(null) as AvaloniaProperty;
            var tip = attached is null ? null : target.GetValue(attached) as ToolTip;
            Require(tip is not null, "The tooltip control must be created when opened.");
            var contentText = tip!.GetVisualDescendants().OfType<TextBlock>().FirstOrDefault();
            var foreground = (contentText?.Foreground
                ?? tip.GetVisualDescendants().OfType<ContentPresenter>().FirstOrDefault()?.GetValue(TextElement.ForegroundProperty)
                ?? tip.Foreground) as ISolidColorBrush;
            var background = tip.Background as ISolidColorBrush;
            Require(background is not null && foreground is not null,
                $"Tooltip colors must be concrete brushes (background={tip.Background}, foreground={tip.Foreground}).");
            Require(Contrast(background!.Color, foreground!.Color) >= 4.5,
                $"Tooltip text must contrast with its surface (background={background.Color}, foreground={foreground.Color}).");
        }
        finally
        {
            window.Close();
        }
    }

    private static double Contrast(Color background, Color foreground)
    {
        static double Linear(byte channel)
        {
            double value = channel / 255d;
            return value <= 0.03928 ? value / 12.92 : Math.Pow((value + 0.055) / 1.055, 2.4);
        }
        double Luminance(Color color) => 0.2126 * Linear(color.R) + 0.7152 * Linear(color.G) + 0.0722 * Linear(color.B);
        double low = Math.Min(Luminance(background), Luminance(foreground));
        double high = Math.Max(Luminance(background), Luminance(foreground));
        return (high + 0.05) / (low + 0.05);
    }

    private static void Require(bool condition, string message)
    {
        if (!condition)
            throw new InvalidOperationException(message);
    }
}
