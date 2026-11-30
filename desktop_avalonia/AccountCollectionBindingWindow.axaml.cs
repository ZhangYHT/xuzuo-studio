using Avalonia.Controls;

namespace Xuzuo.Desktop;

public sealed partial class AccountCollectionBindingWindow : Window
{
    public AccountCollectionBindingWindow() => InitializeComponent();

    internal AccountCollectionBindingWindow(AccountCollectionBindingViewModel model) : this()
    {
        DataContext = model;
        Opened += async (_, _) => await model.LoadAsync();
        WindowFeedback.GuardClose(this, () => model.Saving, message => model.Error = message);
        model.Close += saved => Close(saved);
    }
}
