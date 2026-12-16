using Avalonia.Controls;
using Avalonia.Input;
using Avalonia.Interactivity;
using Avalonia.Threading;
using Avalonia.VisualTree;

namespace Xuzuo.Desktop;

public sealed partial class PublishWindow : Window
{
    public PublishWindow()
    {
        InitializeComponent();
        WindowPlacement.FitDialogOnOpen(this);
    }

    internal PublishWindow(PublicationArrangementViewModel viewModel) : this()
    {
        DataContext = viewModel;
        viewModel.Close += arrangement => Close(arrangement);
    }

    private void OnTitlePointerPressed(object? sender, PointerPressedEventArgs args) =>
        Activate(sender, args, PublicationCell.Title);

    private void OnTagsPointerPressed(object? sender, PointerPressedEventArgs args) =>
        Activate(sender, args, PublicationCell.Tags);

    private void Activate(object? sender, PointerPressedEventArgs args, PublicationCell cell)
    {
        if (sender is not Control { DataContext: PublicationWorkRow row } ||
            DataContext is not PublicationArrangementViewModel viewModel ||
            !args.GetCurrentPoint(this).Properties.IsLeftButtonPressed)
            return;
        viewModel.Activate(row.Work, cell);
        if (!row.Work.IsEditing)
            return;
        args.Handled = true;
        string editorName = row.Work.IsEditingTitle ? "TitleEditor" : "TagsEditor";
        Dispatcher.UIThread.Post(() => FocusEditor(row, editorName), DispatcherPriority.Loaded);
    }

    private void FocusEditor(PublicationWorkRow row, string editorName)
    {
        if (this.GetVisualDescendants().OfType<TextBox>()
                .FirstOrDefault(box => box.Name == editorName && ReferenceEquals(box.DataContext, row)) is not { } editor)
            return;
        editor.Focus();
        editor.SelectAll();
    }

    private void OnEditorKeyDown(object? sender, KeyEventArgs args)
    {
        if (sender is not TextBox editor || DataContext is not PublicationArrangementViewModel viewModel)
            return;
        if (args.Key == Key.Enter)
        {
            viewModel.CommitEdit();
            args.Handled = true;
            FocusRow(editor);
        }
        else if (args.Key == Key.Escape)
        {
            viewModel.CancelEdit();
            args.Handled = true;
            FocusRow(editor);
        }
    }

    private void OnEditorLostFocus(object? sender, RoutedEventArgs args)
    {
        if (sender is TextBox { DataContext: PublicationWorkRow row } &&
            DataContext is PublicationArrangementViewModel viewModel && row.Work.IsEditing)
            viewModel.CommitEdit();
    }

    private static void FocusRow(Control editor) => editor.FindAncestorOfType<ListBoxItem>()?.Focus();
}
