using Avalonia.Controls;
using Avalonia.Threading;

namespace Xuzuo.Desktop;

public sealed partial class AccountLoginWindow : Window
{
    public AccountLoginWindow() => InitializeComponent();

    internal AccountLoginWindow(AccountLoginViewModel model) : this()
    {
        DataContext = model;
        var poll = new DispatcherTimer { Interval = TimeSpan.FromSeconds(1) };
        bool programmaticClose = false;
        void Finish(string? accountId)
        {
            programmaticClose = true;
            Close(accountId);
        }
        model.CloseRequested += Finish;
        poll.Tick += async (_, _) => await model.PollAsync();
        Opened += async (_, _) =>
        {
            poll.Start();
            await model.OpenAsync();
        };
        WindowFeedback.GuardClose(this, () => model.Busy && !programmaticClose, message => model.Error = message);
        Closed += (_, _) =>
        {
            poll.Stop();
            model.CloseRequested -= Finish;
            model.Dispose();
        };
    }
}
