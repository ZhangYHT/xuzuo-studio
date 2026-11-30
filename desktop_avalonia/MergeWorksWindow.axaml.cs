using Avalonia.Controls;

namespace Xuzuo.Desktop;

public sealed partial class MergeWorksWindow : Window
{
    public MergeWorksWindow()
    {
        InitializeComponent();
        WindowPlacement.FitDialogOnOpen(this);
    }

    internal MergeWorksWindow(MergeWorksViewModel viewModel) : this()
    {
        DataContext = viewModel;
        WindowFeedback.GuardClose(this, () => viewModel.Saving, message => viewModel.Error = message);
        viewModel.Close += result => Close(result);
    }
}
