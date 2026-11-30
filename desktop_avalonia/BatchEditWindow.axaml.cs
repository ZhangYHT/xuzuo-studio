using Avalonia.Controls;
using Avalonia.Interactivity;
using Avalonia.Platform.Storage;

namespace Xuzuo.Desktop;

public sealed partial class BatchEditWindow : Window
{
    private bool selectingSheet;

    public BatchEditWindow()
    {
        InitializeComponent();
        WindowPlacement.FitDialogOnOpen(this);
    }

    internal BatchEditWindow(BatchEditViewModel viewModel) : this()
    {
        DataContext = viewModel;
        viewModel.Close += result => Close(result);
        WindowFeedback.GuardClose(this, () => viewModel.Changing, message => viewModel.Message = message);
    }

    private async void SelectSheetClicked(object? sender, RoutedEventArgs args)
    {
        if (selectingSheet || DataContext is not BatchEditViewModel { Changing: false, Editing: true } editor)
            return;
        selectingSheet = true;
        try
        {
            var files = await StorageProvider.OpenFilePickerAsync(new FilePickerOpenOptions
            {
                Title = "选择批量映射表格", AllowMultiple = false,
                FileTypeFilter = [new FilePickerFileType("CSV 或 XLSX") { Patterns = ["*.csv", "*.xlsx"] }]
            });
            if (files.FirstOrDefault() is not { } file)
                return;
            using (file)
            {
                if (file.TryGetLocalPath() is { } path)
                    await editor.LoadSheetAsync(path, file.Name);
                else
                    editor.Message = "请选择本机文件。";
            }
        }
        catch (Exception error) when (BatchEditViewModel.IsTransportError(error))
        {
            editor.Message = "暂时无法选择表格，请重试。";
        }
        finally
        {
            selectingSheet = false;
        }
    }
}
