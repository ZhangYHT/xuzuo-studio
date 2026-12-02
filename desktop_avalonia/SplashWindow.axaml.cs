using System.Diagnostics;
using Avalonia;
using Avalonia.Controls;
using Avalonia.Media;
using Avalonia.Threading;

namespace Xuzuo.Desktop;

public sealed partial class SplashWindow : Window
{
    private readonly DispatcherTimer timer = new() { Interval = TimeSpan.FromMilliseconds(16) };
    private readonly Stopwatch clock = Stopwatch.StartNew();
    private readonly ScaleTransform cardScale = new(1, 1);
    private readonly TranslateTransform cardMove = new();
    private readonly TranslateTransform shine = new();
    private bool closing;

    public SplashWindow()
    {
        InitializeComponent();
        Opacity = 0;
        var cardTransform = new TransformGroup();
        cardTransform.Children.Add(cardScale);
        cardTransform.Children.Add(cardMove);
        SplashCard.RenderTransform = cardTransform;
        ProgressShine.RenderTransform = shine;
        timer.Tick += (_, _) => Advance();
        Opened += (_, _) =>
        {
            CenterOnScreen();
            timer.Start();
        };
        Closed += (_, _) => timer.Stop();
    }

    private void CenterOnScreen()
    {
        if ((Screens.ScreenFromWindow(this) ?? Screens.Primary) is not { } screen)
            return;
        var pixels = new PixelSize(
            (int)Math.Ceiling(Width * screen.Scaling),
            (int)Math.Ceiling(Height * screen.Scaling));
        var area = screen.WorkingArea;
        Position = new PixelPoint(
            area.X + Math.Max(0, (area.Width - pixels.Width) / 2),
            area.Y + Math.Max(0, (area.Height - pixels.Height) / 2));
    }

    private void Advance()
    {
        if (closing || ProgressTrack.Bounds.Width <= 1)
            return;

        double elapsed = clock.Elapsed.TotalSeconds;
        Opacity = Math.Min(1, elapsed / 0.18);

        // The whole splash composition enters as one unit: fade, rise and scale.
        double entrance = 1 - Math.Pow(1 - Math.Min(1, elapsed / 0.45), 3);
        cardScale.ScaleX = cardScale.ScaleY = 0.985 + 0.015 * entrance;
        cardMove.Y = 10 * (1 - entrance);
        StatusPulse.Opacity = 0.35 + 0.65 * (0.5 + 0.5 * Math.Sin(elapsed * Math.PI * 2 / 1.1));

        double track = ProgressTrack.Bounds.Width;
        double progress = Math.Min(0.92, 0.12 + elapsed * 0.42);
        ProgressBase.Width = track * progress;

        double shineWidth = ProgressShine.Bounds.Width > 0 ? ProgressShine.Bounds.Width : 100;
        shine.X = -shineWidth + ((elapsed * 190) % (track + shineWidth));

        int dots = 1 + (int)(elapsed * 3) % 3;
        StatusText.Text = "正在启动本地服务" + new string('.', dots);
    }

    public async Task FadeOutAsync()
    {
        if (closing)
            return;
        closing = true;
        timer.Stop();
        for (int step = 1; step <= 12; step++)
        {
            Opacity = 1 - step / 12.0;
            await Task.Delay(16);
        }
        Opacity = 0;
    }
}
