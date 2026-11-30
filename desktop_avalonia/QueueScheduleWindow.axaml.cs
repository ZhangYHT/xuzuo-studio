using Avalonia.Controls;

namespace Xuzuo.Desktop;

public sealed partial class QueueScheduleWindow : Window
{
    public QueueScheduleWindow() => InitializeComponent();

    internal QueueScheduleWindow(QueueScheduleViewModel viewModel) : this()
    {
        DataContext = viewModel;
        WindowFeedback.GuardClose(this, () => viewModel.Saving, message => viewModel.Error = message);
        viewModel.Close += saved => Close(saved);
    }
}
