using Avalonia.Controls;

namespace Xuzuo.Desktop;

public sealed partial class PublishWindow : Window
{
    public PublishWindow()
    {
        InitializeComponent();
        WindowPlacement.FitDialogOnOpen(this);
    }

    internal PublishWindow(PublicationArrangementViewModel viewModel) : this()
    {
        DataContext = viewModel;
        viewModel.Close += arrangement => Close(arrangement);
    }
}
