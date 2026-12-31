using Avalonia;
using Avalonia.Automation;
using Avalonia.Controls;
using Avalonia.Input;
using Avalonia.Interactivity;
using Avalonia.Layout;
using Avalonia.Media;
using Avalonia.VisualTree;

namespace Xuzuo.Desktop;

public sealed partial class LibraryFoldersView : UserControl
{
    public LibraryFoldersView()
    {
        InitializeComponent();
        Folders.AddHandler(PointerPressedEvent, OnFolderPointerPressed, RoutingStrategies.Tunnel);
    }

    private void OnFolderPointerPressed(object? sender, PointerPressedEventArgs args)
    {
        if (DataContext is not LibraryFoldersViewModel folders ||
            !args.GetCurrentPoint(Folders).Properties.IsLeftButtonPressed ||
            args.Source is not Visual source ||
            source.FindAncestorOfType<CheckBox>() is not null ||
            source.FindAncestorOfType<TreeViewItem>()?.DataContext is not LibraryFolderNode node)
            return;
        bool toggle = args.KeyModifiers.HasFlag(KeyModifiers.Control);
        bool range = args.KeyModifiers.HasFlag(KeyModifiers.Shift);
        if (!toggle && !range)
        {
            folders.SelectSingle(node);
            return;
        }
        folders.ClickNode(node, toggle, range);
        args.Handled = true;
    }

    private void FolderCheckClicked(object? sender, RoutedEventArgs args)
    {
        if (sender is CheckBox { DataContext: LibraryFolderNode node } && DataContext is LibraryFoldersViewModel folders)
            folders.ClickNode(node, toggle: true, range: false);
    }

    private void ClearSelectionClicked(object? sender, RoutedEventArgs args) =>
        (DataContext as LibraryFoldersViewModel)?.ClearSelection();

    private async void BulkRecycleClicked(object? sender, RoutedEventArgs args)
    {
        if (DataContext is not LibraryFoldersViewModel { HasMultiSelection: true, Changing: false } folders ||
            TopLevel.GetTopLevel(this) is not Window owner)
            return;
        var dialog = Dialog(owner, "批量回收", out var cancel, out var confirm);
        confirm.Content = $"移入回收站（{folders.SelectionCount} 个）";
        confirm.Click += (_, _) => dialog.Close(true);
        cancel.Click += (_, _) => dialog.Close(false);
        var content = Panel();
        content.Children.Add(new SelectableTextBlock
        {
            Text = string.Join(Environment.NewLine, folders.SelectedNodes.Select(node => node.Breadcrumb)),
            MaxHeight = 150, TextWrapping = TextWrapping.Wrap
        });
        content.Children.Add(new TextBlock
        {
            Text = "这些文件夹及其中的子文件夹和作品会一起移入回收站，可以一起恢复。",
            TextWrapping = TextWrapping.Wrap
        });
        content.Children.Add(Buttons(cancel, confirm));
        dialog.Content = content;
        if (await dialog.ShowDialog<bool>(owner))
            await folders.BulkRemoveAsync();
    }

    private async void BulkRenameClicked(object? sender, RoutedEventArgs args)
    {
        if (DataContext is not LibraryFoldersViewModel { HasMultiSelection: true, Changing: false } folders ||
            TopLevel.GetTopLevel(this) is not Window owner)
            return;
        var dialog = Dialog(owner, "批量重命名", out var cancel, out var confirm);
        var mode = new ComboBox { ItemsSource = new[] { "加前缀", "加后缀", "查找并替换" }, SelectedIndex = 0 };
        AutomationProperties.SetName(mode, "重命名方式");
        var value = new TextBox { PlaceholderText = "例如 1201-", MaxLength = 1024 };
        AutomationProperties.SetName(value, "添加的文字");
        var search = new TextBox { PlaceholderText = "要查找的文字", MaxLength = 1024, IsVisible = false };
        var replacement = new TextBox { PlaceholderText = "替换为（留空即删除）", MaxLength = 1024, IsVisible = false };
        mode.SelectionChanged += (_, _) =>
        {
            bool replace = mode.SelectedIndex == 2;
            value.IsVisible = !replace;
            search.IsVisible = replace;
            replacement.IsVisible = replace;
        };
        confirm.Click += (_, _) => dialog.Close(true);
        cancel.Click += (_, _) => dialog.Close(false);
        var content = Panel();
        content.Children.Add(new TextBlock
        {
            Text = $"将对已选的 {folders.SelectionCount} 个文件夹使用同一条规则。", TextWrapping = TextWrapping.Wrap
        });
        content.Children.Add(mode);
        content.Children.Add(value);
        content.Children.Add(search);
        content.Children.Add(replacement);
        content.Children.Add(Buttons(cancel, confirm));
        dialog.Content = content;
        if (!await dialog.ShowDialog<bool>(owner))
            return;
        string choice = mode.SelectedIndex switch { 1 => "suffix", 2 => "replace", _ => "prefix" };
        if (choice == "replace" && string.IsNullOrEmpty(search.Text))
        {
            folders.Message = "请填写要查找的文字。";
            return;
        }
        if (choice != "replace" && string.IsNullOrWhiteSpace(value.Text))
        {
            folders.Message = "请填写要添加的文字。";
            return;
        }
        await folders.BulkRenameAsync(choice, value.Text?.Trim() ?? "", search.Text ?? "", replacement.Text ?? "");
    }

    private async void BulkMoveClicked(object? sender, RoutedEventArgs args)
    {
        if (DataContext is not LibraryFoldersViewModel { HasMultiSelection: true, Changing: false } folders ||
            TopLevel.GetTopLevel(this) is not Window owner)
            return;
        if (await FolderDestinationWindow.ChooseAsync(owner, folders.MoveDestinations()) is { } destination)
            await folders.BulkMoveAsync(destination.Id);
    }

    private static Window Dialog(Window owner, string title, out Button cancel, out Button confirm)
    {
        var dialog = new Window
        {
            Title = title, Width = 430, SizeToContent = SizeToContent.Height, CanResize = false,
            WindowStartupLocation = WindowStartupLocation.CenterOwner
        };
        dialog.Classes.Add("dialog");
        cancel = new Button { Content = "返回", IsCancel = true };
        confirm = new Button { Content = "保存", IsDefault = true };
        confirm.Classes.Add("primary");
        return dialog;
    }

    private static StackPanel Panel() => new() { Margin = new Thickness(18, 15), Spacing = 11 };

    private static StackPanel Buttons(Button cancel, Button confirm) => new()
    {
        Orientation = Orientation.Horizontal, HorizontalAlignment = HorizontalAlignment.Right, Spacing = 7,
        Children = { cancel, confirm }
    };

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
        var dialog = Dialog(owner, creating ? "新建文件夹" : removing ? "回收文件夹" : "重命名文件夹", out var cancel, out var confirm);
        confirm.Content = removing ? "移入回收站" : "保存";
        var content = Panel();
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
        cancel.Click += (_, _) => dialog.Close();
        content.Children.Add(Buttons(cancel, confirm));
        dialog.Content = content;
        if (await dialog.ShowDialog<string?>(owner) is { } result)
            await folders.ChangeFolderAsync(operation, selected, revision, removing ? null : result);
    }
}