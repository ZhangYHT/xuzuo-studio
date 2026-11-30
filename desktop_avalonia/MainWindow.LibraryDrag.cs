using Avalonia;
using Avalonia.Controls;
using Avalonia.Input;
using Avalonia.Interactivity;
using Avalonia.VisualTree;

namespace Xuzuo.Desktop;

public sealed partial class MainWindow
{
    private static readonly DataFormat<string> LibraryDragToken = DataFormat.CreateStringApplicationFormat("xuzuo.work-library.drag");
    private const string LibraryDropClass = "library-drop-target";
    private sealed record LibraryPress(PointerPressedEventArgs Args, Point Origin, object Item);
    private sealed record ActiveLibraryDrag(ShellViewModel Owner, string Token, LibraryDragSelection Selection);

    private LibraryPress? libraryPress;
    private ActiveLibraryDrag? libraryDrag;
    private TreeViewItem? libraryDropTarget;

    private void ConfigureLibraryDrag()
    {
        WorksCatalogList.AddHandler(PointerPressedEvent, LibraryPointerPressed, RoutingStrategies.Tunnel);
        CatalogFolders.AddHandler(PointerPressedEvent, LibraryPointerPressed, RoutingStrategies.Tunnel);
        AddHandler(PointerMovedEvent, LibraryPointerMoved, RoutingStrategies.Tunnel);
        AddHandler(PointerReleasedEvent, LibraryPointerReleased, RoutingStrategies.Tunnel);
        DragDrop.SetAllowDrop(CatalogFolders, true);
        DragDrop.AddDragEnterHandler(CatalogFolders, LibraryDragOver);
        DragDrop.AddDragOverHandler(CatalogFolders, LibraryDragOver);
        DragDrop.AddDragLeaveHandler(CatalogFolders, (_, _) => HighlightLibraryDrop(null));
        DragDrop.AddDropHandler(CatalogFolders, LibraryDropped);
        Deactivated += (_, _) => libraryPress = null;
    }

    private void LibraryPointerPressed(object? sender, PointerPressedEventArgs args)
    {
        libraryPress = null;
        if (libraryDrag is not null || DataContext is not ShellViewModel { IsWorks: true } ||
            args.Pointer.Type != PointerType.Mouse || !args.GetCurrentPoint(this).Properties.IsLeftButtonPressed ||
            args.Source is not Control source || source is Button || source.FindAncestorOfType<Button>() is not null)
            return;

        object? item = ReferenceEquals(sender, WorksCatalogList)
            ? (source as ListBoxItem ?? source.FindAncestorOfType<ListBoxItem>())?.DataContext as CatalogRow
            : (source as TreeViewItem ?? source.FindAncestorOfType<TreeViewItem>())?.DataContext as LibraryFolderNode;
        if (item is not null)
            libraryPress = new(args, args.GetPosition(this), item);
    }

    private void LibraryPointerReleased(object? sender, PointerReleasedEventArgs args)
    {
        if (libraryPress?.Args.Pointer == args.Pointer)
            libraryPress = null;
    }

    private async void LibraryPointerMoved(object? sender, PointerEventArgs args)
    {
        if (libraryPress is not { } press || press.Args.Pointer != args.Pointer)
            return;
        if (!args.GetCurrentPoint(this).Properties.IsLeftButtonPressed)
        {
            libraryPress = null;
            return;
        }
        var point = args.GetPosition(this);
        if (Math.Abs(point.X - press.Origin.X) < 6 && Math.Abs(point.Y - press.Origin.Y) < 6)
            return;

        libraryPress = null;
        if (DataContext is not ShellViewModel model || model.BeginLibraryDrag(press.Item) is not { } selection)
            return;
        var current = new ActiveLibraryDrag(model, Guid.NewGuid().ToString("N"), selection);
        libraryDrag = current;
        var transfer = new DataTransfer();
        transfer.Add(DataTransferItem.Create(LibraryDragToken, current.Token));
        args.Handled = true;
        try
        {
            await DragDrop.DoDragDropAsync(press.Args, transfer, DragDropEffects.Move);
        }
        catch (Exception error) when (error is InvalidOperationException or NotSupportedException)
        {
            model.ActionMessage = "当前环境无法拖动，请使用「移动到…」。";
        }
        finally
        {
            libraryDrag = null;
            HighlightLibraryDrop(null);
        }
    }

    private (ActiveLibraryDrag Drag, TreeViewItem Row, LibraryFolderNode Target)? MatchLibraryDrop(DragEventArgs args)
    {
        if (libraryDrag is not { } drag || !ReferenceEquals(DataContext, drag.Owner) ||
            !ReferenceEquals(CatalogFolders.DataContext, drag.Owner.WorksFolderTree) ||
            args.DataTransfer.TryGetValue(LibraryDragToken) != drag.Token || args.Source is not Control source ||
            (source as TreeViewItem ?? source.FindAncestorOfType<TreeViewItem>()) is not { DataContext: LibraryFolderNode target } row ||
            !drag.Owner.CanDropLibraryItems(drag.Selection, target))
            return null;
        return (drag, row, target);
    }

    private void LibraryDragOver(object? sender, DragEventArgs args)
    {
        var target = MatchLibraryDrop(args);
        args.DragEffects = target is null ? DragDropEffects.None : DragDropEffects.Move;
        HighlightLibraryDrop(target?.Row);
        args.Handled = true;
    }

    private async void LibraryDropped(object? sender, DragEventArgs args)
    {
        var match = MatchLibraryDrop(args);
        args.DragEffects = match is null ? DragDropEffects.None : DragDropEffects.Move;
        args.Handled = true;
        HighlightLibraryDrop(null);
        if (match is not { } drop)
            return;

        libraryDrag = null;
        await drop.Drag.Owner.DropLibraryItemsAsync(drop.Drag.Selection, drop.Target);
    }

    private void HighlightLibraryDrop(TreeViewItem? row)
    {
        if (ReferenceEquals(row, libraryDropTarget))
            return;
        libraryDropTarget?.Classes.Remove(LibraryDropClass);
        libraryDropTarget = row;
        row?.Classes.Add(LibraryDropClass);
    }
}
