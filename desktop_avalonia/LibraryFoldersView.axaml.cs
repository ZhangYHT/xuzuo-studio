using Avalonia;
using Avalonia.Automation;
using Avalonia.Controls;
using Avalonia.Interactivity;
using Avalonia.Layout;
using Avalonia.Media;

namespace Xuzuo.Desktop;

public sealed partial class LibraryFoldersView : UserControl
{
    public LibraryFoldersView() => InitializeComponent();

    private async void CreateClicked(object? sender, RoutedEventArgs args) => await AskAndChangeAsync("create_folder");
    private async void RenameClicked(object? sender, RoutedEventArgs args) => await AskAndChangeAsync("rename_folder");
    private async void RecycleClicked(object? sender, RoutedEventArgs args) => await AskAndChangeAsync("remove_folder");

    private async Task AskAndChangeAsync(string operation)
    {
        if (DataContext is not LibraryFoldersViewModel { Selected: { } selected, Changing: false } folders ||
            TopLevel.GetTopLevel(this) is not Window owner)
            return;
        bool creating = operation == "create_folder";
        bool removing = operation == "remove_folder";
        if (creating ? !folders.CanCreate : !folders.CanEdit)
            return;

        int revision = folders.Revision;
        var dialog = new Window
        {
            Title = creating ? "新建文件夹" : removing ? "回收文件夹" : "重命名文件夹",
            Width = 408, SizeToContent = SizeToContent.Height, CanResize = false,
            WindowStartupLocation = WindowStartupLocation.CenterOwner
        };
        dialog.Classes.Add("dialog");
        var cancel = new Button { Content = "返回", IsCancel = true };
        var confirm = new Button { Content = removing ? "移入回收站" : "保存", IsDefault = true };
        confirm.Classes.Add("primary");
        cancel.Click += (_, _) => dialog.Close();
        var content = new StackPanel { Margin = new Thickness(18, 15), Spacing = 11 };
        if (removing)
        {
            content.Children.Add(new TextBlock { Text = selected.Breadcrumb, FontWeight = FontWeight.SemiBold, TextWrapping = TextWrapping.Wrap });
            content.Children.Add(new TextBlock
            {
                Text = "此文件夹及其中的子文件夹和作品将一起移入回收站，可以一起恢复。",
                TextWrapping = TextWrapping.Wrap
            });
            confirm.Click += (_, _) => dialog.Close("");
        }
        else
        {
            var name = new TextBox
            {
                PlaceholderText = "文件夹名称", Text = creating ? "" : selected.Name, MaxLength = 1024
            };
            AutomationProperties.SetName(name, "文件夹名称");
            confirm.IsEnabled = !string.IsNullOrWhiteSpace(name.Text);
            name.TextChanged += (_, _) => confirm.IsEnabled = !string.IsNullOrWhiteSpace(name.Text);
            confirm.Click += (_, _) => dialog.Close(name.Text?.Trim());
            dialog.Opened += (_, _) => { name.Focus(); name.SelectAll(); };
            content.Children.Add(name);
        }
        content.Children.Add(new StackPanel
        {
            Orientation = Orientation.Horizontal, HorizontalAlignment = HorizontalAlignment.Right,
            Spacing = 7, Children = { cancel, confirm }
        });
        dialog.Content = content;
        if (await dialog.ShowDialog<string?>(owner) is { } result)
            await folders.ChangeFolderAsync(operation, selected, revision, removing ? null : result);
    }
}
