using Avalonia.Controls;

namespace Xuzuo.Desktop;

public sealed partial class ResolvePublicationWindow : Window
{
    public ResolvePublicationWindow() => InitializeComponent();

    internal ResolvePublicationWindow(PublicationReconciliationViewModel viewModel) : this()
    {
        DataContext = viewModel;
        WindowFeedback.GuardClose(this, () => viewModel.Busy, message => viewModel.Message = message);
        viewModel.Close += completed => Close(completed);
    }
}
