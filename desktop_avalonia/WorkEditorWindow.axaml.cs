using Avalonia.Controls;

namespace Xuzuo.Desktop;

public sealed partial class WorkEditorWindow : Window
{
    public WorkEditorWindow()
    {
        InitializeComponent();
        WindowPlacement.FitDialogOnOpen(this);
    }

    internal WorkEditorWindow(WorkEditorViewModel viewModel) : this()
    {
        DataContext = viewModel;
        WindowFeedback.GuardClose(this, () => viewModel.Saving, message => viewModel.Error = message);
        viewModel.Close += saved => Close(saved);
    }
}
