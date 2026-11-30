using Avalonia.Controls;
using Avalonia.Interactivity;
using Avalonia.Threading;

namespace Xuzuo.Desktop;

public sealed partial class ReceiptDetailsWindow : Window
{
    public ReceiptDetailsWindow()
    {
        InitializeComponent();
        WindowPlacement.FitDialogOnOpen(this);
    }

    internal ReceiptDetailsWindow(ReceiptDetailsViewModel viewModel) : this()
    {
        DataContext = viewModel;
        WindowFeedback.GuardClose(this, () => viewModel.SavingLink, message => viewModel.LinkMessage = message);
    }

    private void FocusLinkInput(object? sender, RoutedEventArgs args) =>
        Dispatcher.UIThread.Post(() => WorkLinkInput.Focus());
    private void CloseClicked(object? sender, RoutedEventArgs args) => Close();
}
