using Avalonia;
using Avalonia.Controls.Primitives;
using Avalonia.Media;

namespace Xuzuo.Desktop.Controls;

/// <summary>Stroke icon rendered from a 24x24 geometry (Lucide subset); inherits the ambient text foreground.</summary>
public sealed class Icon : TemplatedControl
{
    public static readonly StyledProperty<Geometry?> DataProperty =
        AvaloniaProperty.Register<Icon, Geometry?>(nameof(Data));

    public static readonly StyledProperty<double> StrokeThicknessProperty =
        AvaloniaProperty.Register<Icon, double>(nameof(StrokeThickness), 1.9);

    public static readonly StyledProperty<Stretch> StretchProperty =
        AvaloniaProperty.Register<Icon, Stretch>(nameof(Stretch), Stretch.Uniform);

    public Geometry? Data
    {
        get => GetValue(DataProperty);
        set => SetValue(DataProperty, value);
    }

    public double StrokeThickness
    {
        get => GetValue(StrokeThicknessProperty);
        set => SetValue(StrokeThicknessProperty, value);
    }

    public Stretch Stretch
    {
        get => GetValue(StretchProperty);
        set => SetValue(StretchProperty, value);
    }
}
