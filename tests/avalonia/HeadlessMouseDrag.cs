using Avalonia;
using Avalonia.Controls;
using Avalonia.Headless;
using Avalonia.Input;
using Avalonia.Input.Raw;
using Avalonia.VisualTree;

internal static class HeadlessMouseDrag
{
    internal static void Run(Window window, Visual handle, Visual target, double targetHeight = 0.5,
        Action? whileOverTarget = null)
    {
        var start = LocalPoint(window, handle, 0.5);
        var finish = LocalPoint(window, target, targetHeight);
        window.MouseDown(start, MouseButton.Left);
        try
        {
            window.MouseMove(start + new Vector(9, 0), RawInputModifiers.LeftMouseButton);
            window.MouseMove(finish, RawInputModifiers.LeftMouseButton);
            whileOverTarget?.Invoke();
        }
        finally
        {
            window.MouseUp(finish, MouseButton.Left);
        }
    }

    private static Point LocalPoint(Window window, Visual visual, double height) =>
        visual.TranslatePoint(new Point(visual.Bounds.Width / 2, visual.Bounds.Height * height), window)
        ?? throw new InvalidOperationException("The drag target is not attached to its test window.");

}
