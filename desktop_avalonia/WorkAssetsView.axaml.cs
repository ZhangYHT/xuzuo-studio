using Avalonia;
using Avalonia.Controls;

namespace Xuzuo.Desktop;

public sealed partial class WorkAssetsView : UserControl
{
    public static readonly StyledProperty<double> PreviewHeightProperty =
        AvaloniaProperty.Register<WorkAssetsView, double>(nameof(PreviewHeight), 105);

    public double PreviewHeight
    {
        get => GetValue(PreviewHeightProperty);
        set => SetValue(PreviewHeightProperty, value);
    }

    public WorkAssetsView() => InitializeComponent();
}
