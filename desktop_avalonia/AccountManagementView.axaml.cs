using Avalonia;
using Avalonia.Controls;
using Avalonia.Interactivity;
using Avalonia.Layout;
using Avalonia.Media;
using Avalonia.Threading;

namespace Xuzuo.Desktop;

public sealed partial class AccountManagementView : UserControl
{
    private readonly DispatcherTimer refresh = new() { Interval = TimeSpan.FromSeconds(15) };
    private bool dialogOpen;

    public AccountManagementView()
    {
        InitializeComponent();
        refresh.Tick += async (_, _) =>
        {
            if (IsEffectivelyVisible && !dialogOpen && DataContext is AccountManagementViewModel model && !model.Changing && !model.Loading)
                await model.LoadAsync();
        };
        AttachedToVisualTree += (_, _) => refresh.Start();
        DetachedFromVisualTree += (_, _) => refresh.Stop();
    }

    private async void AddClicked(object? sender, RoutedEventArgs args)
    {
        if (dialogOpen || DataContext is not AccountManagementViewModel model || !model.CanAdd ||
            TopLevel.GetTopLevel(this) is not Window owner)
            return;
        dialogOpen = true;
        try
        {
            var dialog = new AccountLoginWindow(model.LoginDialog());
            await model.AccountDialogClosedAsync(await dialog.ShowDialog<string?>(owner));
        }
        finally
        {
            dialogOpen = false;
        }
    }

    private async void RecycleClicked(object? sender, RoutedEventArgs args)
    {
        if (dialogOpen || DataContext is not AccountManagementViewModel model || !model.CanRecycle ||
            model.Selected is not { } account || TopLevel.GetTopLevel(this) is not Window owner)
            return;
        dialogOpen = true;
        try
        {
            if (await ConfirmRecycleAsync(owner, account))
                await model.RecycleAsync(account);
        }
        finally
        {
            dialogOpen = false;
        }
    }

    private async void CollectionBindingClicked(object? sender, RoutedEventArgs args)
    {
        if (dialogOpen || DataContext is not AccountManagementViewModel model ||
            TopLevel.GetTopLevel(this) is not Window owner || model.CollectionDialog() is not { } binding)
            return;
        dialogOpen = true;
        try
        {
            var dialog = new AccountCollectionBindingWindow(binding);
            await model.CollectionDialogClosedAsync(await dialog.ShowDialog<bool>(owner));
        }
        finally
        {
            dialogOpen = false;
        }
    }

    private static Task<bool> ConfirmRecycleAsync(Window owner, ManagedAccountRow account)
    {
        var dialog = new Window
        {
            Title = "确认回收账号", Width = 440, SizeToContent = SizeToContent.Height,
            CanResize = false, WindowStartupLocation = WindowStartupLocation.CenterOwner
        };
        dialog.Classes.Add("dialog");
        var cancel = new Button { Content = "返回", IsCancel = true };
        var confirm = new Button { Content = "移入回收站" };
        confirm.Classes.Add("primary");
        cancel.Click += (_, _) => dialog.Close(false);
        confirm.Click += (_, _) => dialog.Close(true);
        dialog.Content = new StackPanel
        {
            Margin = new Thickness(22, 17), Spacing = 15,
            Children =
            {
                new TextBlock { Text = $"「{account.Name}」  {account.Handle}", FontWeight = FontWeight.SemiBold, TextWrapping = TextWrapping.Wrap },
                new TextBlock { Text = "账号可从回收站恢复。关联的未完成计划会暂停，恢复账号后可手动继续。", TextWrapping = TextWrapping.Wrap },
                new StackPanel { Orientation = Orientation.Horizontal, HorizontalAlignment = HorizontalAlignment.Right,
                    Spacing = 8, Children = { cancel, confirm } }
            }
        };
        return dialog.ShowDialog<bool>(owner);
    }
}
