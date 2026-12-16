using Avalonia;
using Avalonia.Controls;
using Avalonia.Layout;
using Avalonia.Media;

namespace Xuzuo.Desktop;

internal static class NativeConfirmation
{
    public static Task<bool> ShowAsync(Window owner, string title, string description, string confirmCaption)
    {
        var dialog = new Window
        {
            Title = title,
            Width = 490,
            SizeToContent = SizeToContent.Height,
            CanResize = false,
            WindowStartupLocation = WindowStartupLocation.CenterOwner
        };
        dialog.Classes.Add("dialog");
        var cancel = new Button { Content = "返回", IsCancel = true };
        var confirm = new Button { Content = confirmCaption };
        confirm.Classes.Add("primary");
        cancel.Click += (_, _) => dialog.Close(false);
        confirm.Click += (_, _) => dialog.Close(true);
        dialog.Content = new StackPanel
        {
            Margin = new Thickness(22, 18), Spacing = 16,
            Children =
            {
                new ScrollViewer { MaxHeight = 300, Content = new TextBlock
                    { Text = description, TextWrapping = TextWrapping.Wrap } },
                new StackPanel { Orientation = Orientation.Horizontal, HorizontalAlignment = HorizontalAlignment.Right,
                    Spacing = 8, Children = { cancel, confirm } }
            }
        };
        return dialog.ShowDialog<bool>(owner);
    }
}
