using Avalonia;
using Avalonia.Controls;
using Avalonia.Input;
using Avalonia.Interactivity;
using Avalonia.VisualTree;

namespace Xuzuo.Desktop;

public sealed partial class ImportReviewWindow : Window
{
    private const string DropHighlight = "library-drop-target";
    private static readonly DataFormat<string> DraftDragFormat = DataFormat.CreateStringApplicationFormat("xuzuo-import-draft");
    private (ImportReviewRow Row, PointerPressedEventArgs Press, Point Origin)? pressedDraft;
    private (ImportReviewViewModel Owner, ImportReviewRow Row, string Nonce)? draggedDraft;
    private TreeViewItem? highlightedFolder;

    public ImportReviewWindow()
    {
        InitializeComponent();
        WindowPlacement.FitDialogOnOpen(this);
        PointerMoved += StartDraftDrag;
        PointerReleased += (_, _) => pressedDraft = null;
        AddHandler(DragDrop.DragEnterEvent, (_, args) => HandleDrop(args, commit: false));
        AddHandler(DragDrop.DragOverEvent, (_, args) => HandleDrop(args, commit: false));
        AddHandler(DragDrop.DropEvent, (_, args) => HandleDrop(args, commit: true));
        AddHandler(DragDrop.DragLeaveEvent, (_, _) => HighlightFolder(null));
    }

    internal ImportReviewWindow(ImportReviewViewModel viewModel) : this()
    {
        DataContext = viewModel;
        WindowFeedback.GuardClose(this, () => viewModel.Saving, message => viewModel.Message = message);
        viewModel.Close += result => Close(result);
    }

    private async void ChooseFolder(object? sender, RoutedEventArgs args)
    {
        if (DataContext is not ImportReviewViewModel { SelectedRow: { } row } review)
            return;
        var folders = review.FolderDestinations(row).ToArray();
        if (folders.Length > 0 && await FolderDestinationWindow.ChooseAsync(this,
                folders.Select(folder => new FolderDestination(folder.Key, folder.Breadcrumb))) is { } chosen &&
            folders.FirstOrDefault(folder => folder.Key == chosen.Id) is { } target)
            review.MoveDraft(row, target);
    }

    private void RowPointerPressed(object? sender, PointerPressedEventArgs args)
    {
        if (DataContext is not ImportReviewViewModel review || sender is not Control { DataContext: ImportReviewRow row } root ||
            !args.GetCurrentPoint(this).Properties.IsLeftButtonPressed)
            return;
        if (args.Source is Visual source && source.GetSelfAndVisualAncestors().OfType<Control>()
                .Any(control => control is CheckBox or TextBox || control.Name == "DragHandle"))
            return;
        if (review.Rows.FirstOrDefault(candidate => candidate.IsEditing) is { } editing && !ReferenceEquals(editing, row))
            editing.CommitEdit();
        if (!review.CanReview || row.IsEditing || !ReferenceEquals(review.SelectedRow, row))
            return;
        row.BeginEdit();
        if (root.GetVisualDescendants().OfType<TextBox>().FirstOrDefault(editor => editor.Name == "TitleEditor") is { } input)
        {
            input.Focus();
            input.SelectAll();
        }
        args.Handled = true;
    }

    private void TitleEditorKeyDown(object? sender, KeyEventArgs args)
    {
        if (sender is not TextBox { DataContext: ImportReviewRow row } editor)
            return;
        if (args.Key == Key.Enter)
        {
            row.CommitEdit();
            FocusRow(editor);
            args.Handled = true;
        }
        else if (args.Key == Key.Escape)
        {
            row.CancelEdit();
            FocusRow(editor);
            args.Handled = true;
        }
    }

    private void TitleEditorLostFocus(object? sender, RoutedEventArgs args)
    {
        if (sender is TextBox { DataContext: ImportReviewRow row })
            row.CommitEdit();
    }

    private static void FocusRow(Control editor) => editor.FindAncestorOfType<ListBoxItem>()?.Focus();

    private void BeginDraftDrag(object? sender, PointerPressedEventArgs args)
    {
        if (draggedDraft is null && sender is Control { DataContext: ImportReviewRow row } &&
            DataContext is ImportReviewViewModel review && review.CanDragDraft(row) &&
            args.Pointer.Type == PointerType.Mouse && args.GetCurrentPoint(this).Properties.IsLeftButtonPressed)
            pressedDraft = (row, args, args.GetPosition(this));
    }

    private async void StartDraftDrag(object? sender, PointerEventArgs args)
    {
        if (pressedDraft is not { } pressed || pressed.Press.Pointer.Id != args.Pointer.Id)
            return;
        var current = args.GetCurrentPoint(this);
        if (!current.Properties.IsLeftButtonPressed)
        {
            pressedDraft = null;
            return;
        }
        var distance = current.Position - pressed.Origin;
        if (Math.Abs(distance.X) < 5 && Math.Abs(distance.Y) < 5)
            return;

        pressedDraft = null;
        if (DataContext is not ImportReviewViewModel review || !review.CanDragDraft(pressed.Row))
            return;
        string nonce = Guid.NewGuid().ToString("N");
        draggedDraft = (review, pressed.Row, nonce);
        var transfer = new DataTransfer();
        transfer.Add(DataTransferItem.Create(DraftDragFormat, nonce));
        try
        {
            await DragDrop.DoDragDropAsync(pressed.Press, transfer, DragDropEffects.Move);
        }
        catch (Exception error) when (error is InvalidOperationException or NotSupportedException)
        {
            review.Message = "当前环境无法拖动，可使用「移动到…」或图片顺序按钮。";
        }
        finally
        {
            draggedDraft = null;
            HighlightFolder(null);
        }
    }

    private void HandleDrop(DragEventArgs args, bool commit)
    {
        if (draggedDraft is not { } active || !ReferenceEquals(DataContext, active.Owner) ||
            args.DataTransfer.TryGetValue(DraftDragFormat) != active.Nonce)
            return;

        args.Handled = true;
        args.DragEffects = DragDropEffects.None;
        var source = args.Source as Visual;
        var folder = source?.GetSelfAndVisualAncestors().OfType<TreeViewItem>().FirstOrDefault();
        if (folder?.DataContext is LibraryFolderNode target &&
            ReferenceEquals(folder.FindAncestorOfType<LibraryFoldersView>(), PreviewFolders) &&
            active.Owner.CanMoveDraft(active.Row, target))
        {
            args.DragEffects = DragDropEffects.Move;
            HighlightFolder(commit ? null : folder);
            if (commit)
            {
                draggedDraft = null;
                active.Owner.MoveDraft(active.Row, target);
            }
            return;
        }
        HighlightFolder(null);
        var item = source?.GetSelfAndVisualAncestors().OfType<ListBoxItem>().FirstOrDefault();
        if (item?.Content is not ImportReviewRow row || !active.Owner.CanDropImage(active.Row, row))
            return;

        args.DragEffects = DragDropEffects.Move;
        if (commit)
        {
            draggedDraft = null;
            active.Owner.MoveImage(active.Row, row, args.GetPosition(item).Y >= item.Bounds.Height / 2);
        }
    }

    private void HighlightFolder(TreeViewItem? folder)
    {
        if (ReferenceEquals(highlightedFolder, folder))
            return;
        highlightedFolder?.Classes.Remove(DropHighlight);
        highlightedFolder = folder;
        folder?.Classes.Add(DropHighlight);
    }
}
