using Avalonia;
using Avalonia.Controls;
using Avalonia.Input;
using Avalonia.Interactivity;

namespace Xuzuo.Desktop;

/// <summary>
/// Draws the guided tour: everything but the current target dims, and a callout
/// explains the step next to the control the user has to use.
/// </summary>
public sealed partial class MainWindow
{
    private const double GuideCalloutWidth = 332;
    private const double GuideGap = 14;
    private const double GuideMargin = 16;
    private const double GuideHalo = 6;

    private bool guidePositioning;

    private void ConfigureGuide()
    {
        AddHandler(KeyDownEvent, GuideKeyDown, RoutingStrategies.Tunnel, handledEventsToo: true);
        LayoutUpdated += (_, _) => PositionGuide();
    }

    private void GuideKeyDown(object? sender, KeyEventArgs args)
    {
        if (args.Key != Key.Escape || DataContext is not ShellViewModel { IsGuiding: true } model)
            return;
        model.StopGuideCommand.Execute(null);
        args.Handled = true;
    }

    private Control? GuideTarget(string key) => key switch
    {
        "accounts-add" => AccountsPanel.FindControl<Button>("AddAccountButton"),
        "accounts-login" => AccountsPanel.FindControl<Button>("LoginAccountButton"),
        "works-import" => ImportButton,
        "works-arrange" => ArrangeButton,
        "receipts-open" => ReceiptButton,
        _ => null,
    };

    private void PositionGuide()
    {
        if (guidePositioning || DataContext is not ShellViewModel { IsGuiding: true } model || !GuideLayer.IsVisible)
            return;
        guidePositioning = true;
        try
        {
            var size = GuideLayer.Bounds.Size;
            if (size.Width < 1 || size.Height < 1)
                return;
            var spot = ResolveSpot(model, size);
            if (spot is { } area)
            {
                Place(new Rect(0, 0, size.Width, area.Y), GuideDimTop);
                Place(new Rect(0, area.Bottom, size.Width, size.Height - area.Bottom), GuideDimBottom);
                Place(new Rect(0, area.Y, area.X, area.Height), GuideDimLeft);
                Place(new Rect(area.Right, area.Y, size.Width - area.Right, area.Height), GuideDimRight);
                Place(area, GuideRing);
                GuideRing.IsVisible = true;
            }
            else
            {
                foreach (var dim in new[] { GuideDimTop, GuideDimBottom, GuideDimLeft, GuideDimRight })
                    Place(default, dim);
                GuideRing.IsVisible = false;
            }
            PlaceCallout(size, spot);
        }
        finally
        {
            guidePositioning = false;
        }
    }

    private Rect? ResolveSpot(ShellViewModel model, Size size)
    {
        if (model.SelectedGuideStep is not { Target: var key } || GuideTarget(key) is not { } target ||
            !target.IsEffectivelyVisible || target.Bounds.Width < 2 || target.Bounds.Height < 2)
            return null;
        if (target.TranslatePoint(default, this) is not { } origin)
            return null;
        var spot = new Rect(origin, target.Bounds.Size).Inflate(GuideHalo);
        var bounds = new Rect(size);
        var clamped = spot.Intersect(bounds);
        return clamped.Width > 2 && clamped.Height > 2 ? clamped : null;
    }

    private void PlaceCallout(Size size, Rect? spot)
    {
        GuideCallout.Measure(new Size(GuideCalloutWidth, double.PositiveInfinity));
        var desired = GuideCallout.DesiredSize;
        double x, y;
        if (spot is { } area)
        {
            x = area.Center.X - desired.Width / 2;
            y = area.Bottom + GuideGap;
            if (y + desired.Height > size.Height - GuideMargin)
                y = area.Y - GuideGap - desired.Height;
        }
        else
        {
            x = (size.Width - desired.Width) / 2;
            y = (size.Height - desired.Height) / 2;
        }
        x = Math.Clamp(x, GuideMargin, Math.Max(GuideMargin, size.Width - desired.Width - GuideMargin));
        y = Math.Clamp(y, GuideMargin, Math.Max(GuideMargin, size.Height - desired.Height - GuideMargin));
        Set(GuideCallout, x, y, desired.Width, desired.Height);
    }

    private static void Place(Rect rect, Control control) =>
        Set(control, rect.X, rect.Y, Math.Max(0, rect.Width), Math.Max(0, rect.Height));

    private static void Set(Control control, double x, double y, double width, double height)
    {
        if (!Nearly(Canvas.GetLeft(control), x))
            Canvas.SetLeft(control, x);
        if (!Nearly(Canvas.GetTop(control), y))
            Canvas.SetTop(control, y);
        if (!Nearly(control.Width, width))
            control.Width = width;
        if (!Nearly(control.Height, height))
            control.Height = height;
    }

    private static bool Nearly(double? left, double right) =>
        left is { } value && Math.Abs(value - right) < 0.01;
}
