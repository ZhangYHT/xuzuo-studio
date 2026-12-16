using Avalonia;
using Avalonia.Controls;
using Avalonia.Layout;

namespace Xuzuo.Desktop;

internal sealed record FolderDestination(string? Id, string Path)
{
    public override string ToString() => Path;
}

internal static class FolderDestinationWindow
{
    public static Task<FolderDestination?> ChooseAsync(Window owner, IEnumerable<FolderDestination> folders)
    {
        var dialog = new Window
        {
            Title = "移动作品", Width = 490, Height = 430, MinHeight = 300,
            WindowStartupLocation = WindowStartupLocation.CenterOwner
        };
        dialog.Classes.Add("dialog");
        var list = new ListBox { ItemsSource = folders, SelectedIndex = 0 };
        var confirm = new Button { Content = "移动到此目录" };
        confirm.Classes.Add("primary");
        var cancel = new Button { Content = "返回", IsCancel = true };
        confirm.Click += (_, _) => dialog.Close(list.SelectedItem as FolderDestination);
        cancel.Click += (_, _) => dialog.Close(null);
        var panel = new Grid { RowDefinitions = new("Auto,*,Auto"), RowSpacing = 10, Margin = new Thickness(20) };
        panel.Children.Add(new TextBlock { Text = "选择目标文件夹" });
        Grid.SetRow(list, 1);
        panel.Children.Add(list);
        var actions = new StackPanel { Orientation = Orientation.Horizontal, HorizontalAlignment = HorizontalAlignment.Right,
            Spacing = 8, Children = { cancel, confirm } };
        Grid.SetRow(actions, 2);
        panel.Children.Add(actions);
        dialog.Content = panel;
        return dialog.ShowDialog<FolderDestination?>(owner);
    }
}
