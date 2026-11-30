using Avalonia;
using Avalonia.Controls;

namespace Xuzuo.Desktop;

internal static class WindowPlacement
{
    internal static void FitDialogOnOpen(Window window)
    {
        void UpdateLayout() => window.Classes.Set("short-client", window.ClientSize.Height < 600);
        window.SizeChanged += (_, _) => UpdateLayout();
        window.Opened += (_, _) =>
        {
            FitInitialWindowsPlacement(window);
            UpdateLayout();
        };
    }

    internal static void FitInitialWindowsPlacement(Window window)
    {
        if (!OperatingSystem.IsWindows() || window.WindowState != WindowState.Normal ||
            (window.Screens.ScreenFromWindow(window) ?? window.Screens.Primary) is not { } screen ||
            screen.Scaling <= 0 || screen.WorkingArea is not { Width: > 0, Height: > 0 } area)
            return;

        var frame = window.FrameSize ?? window.ClientSize;
        // The non-client area can be unavailable before the first native resize.
        var chrome = new Size(Math.Max(16, frame.Width - window.ClientSize.Width),
            Math.Max(40, frame.Height - window.ClientSize.Height));
        Fit(window, area, screen.Scaling, chrome);
    }

    internal static void Fit(Window window, PixelRect area, double scaling, Size chrome)
    {
        var limit = ClientLimit(area.Size, scaling, chrome);
        double width = Math.Clamp(window.Width, window.MinWidth, Math.Max(window.MinWidth, limit.Width));
        double height = Math.Clamp(window.Height, window.MinHeight, Math.Max(window.MinHeight, limit.Height));
        if (width != window.Width)
            window.Width = width;
        if (height != window.Height)
            window.Height = height;

        int right = area.Right - (int)Math.Ceiling((width + chrome.Width) * scaling);
        int bottom = area.Bottom - (int)Math.Ceiling((height + chrome.Height) * scaling);
        var visiblePosition = new PixelPoint(Math.Clamp(window.Position.X, area.X, Math.Max(area.X, right)),
            Math.Clamp(window.Position.Y, area.Y, Math.Max(area.Y, bottom)));
        if (visiblePosition != window.Position)
            window.Position = visiblePosition;
    }

    internal static Size ClientLimit(PixelSize workingArea, double scaling, Size chrome) =>
        new(Math.Floor(workingArea.Width / scaling - chrome.Width), Math.Floor(workingArea.Height / scaling - chrome.Height));
}
