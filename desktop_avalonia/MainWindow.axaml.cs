using Avalonia;
using Avalonia.Controls;
using Avalonia.Input;
using Avalonia.Platform.Storage;
using Avalonia.Threading;
using Avalonia.VisualTree;

namespace Xuzuo.Desktop;

public sealed partial class MainWindow : Window
{
    public event Action? Ready;

    public MainWindow()
    {
        InitializeComponent();
        ConfigureLibraryDrag();
        ConfigureGuide();
        SizeChanged += (_, _) => UpdateClientLayout();
        Opened += (_, _) => WindowPlacement.FitInitialWindowsPlacement(this);
    }

    protected override void OnPropertyChanged(AvaloniaPropertyChangedEventArgs change)
    {
        base.OnPropertyChanged(change);
        if (change.Property == WindowStateProperty)
            UpdateMaximizeGlyph();
    }

    private void UpdateMaximizeGlyph()
    {
        if (MaximizeIcon is null || Application.Current is null)
            return;
        string key = WindowState == WindowState.Maximized ? "Icon.windowRestore" : "Icon.windowMaximize";
        if (Application.Current.TryFindResource(key, out object? geometry) && geometry is Avalonia.Media.Geometry value)
            MaximizeIcon.Data = value;
    }

    private void TitleBarPointerPressed(object? sender, PointerPressedEventArgs args)
    {
        if (args.Source is Control source && (source is Button || source.FindAncestorOfType<Button>() is not null))
            return;
        if (!args.GetCurrentPoint(this).Properties.IsLeftButtonPressed)
            return;
        if (args.ClickCount == 2)
        {
            ToggleMaximize();
            args.Handled = true;
            return;
        }
        BeginMoveDrag(args);
    }

    private void MinimizeClicked(object? sender, Avalonia.Interactivity.RoutedEventArgs args) =>
        WindowState = WindowState.Minimized;

    private void MaximizeClicked(object? sender, Avalonia.Interactivity.RoutedEventArgs args) => ToggleMaximize();

    private void CloseClicked(object? sender, Avalonia.Interactivity.RoutedEventArgs args) => Close();

    private void ToggleMaximize() =>
        WindowState = WindowState == WindowState.Maximized ? WindowState.Normal : WindowState.Maximized;

    internal MainWindow(ShellViewModel viewModel) : this()
    {
        DataContext = viewModel;
        viewModel.PropertyChanged += (_, args) =>
        {
            if (args.PropertyName == nameof(ShellViewModel.SelectedPage) && !viewModel.IsSettings)
                RuntimeSettingsPanel.ClearCredential();
        };
        viewModel.ShowEditor = editor => new WorkEditorWindow(editor).ShowDialog<bool>(this);
        viewModel.ShowReconciliation = reconciliation => new ResolvePublicationWindow(reconciliation).ShowDialog<bool>(this);
        viewModel.ShowQueueSchedule = schedule => new QueueScheduleWindow(schedule).ShowDialog<bool>(this);
        viewModel.ShowBatchActionReport = report => new BatchActionReportWindow(report).ShowDialog(this);
        viewModel.ShowArrangement = arrangement => new PublishWindow(arrangement).ShowDialog<PublicationArrangement?>(this);
        viewModel.PickImportFiles = ChooseImportsAsync;
        viewModel.ShowImportReview = review => new ImportReviewWindow(review).ShowDialog<ImportResult?>(this);
        viewModel.ConfirmAction = (title, description, caption) => NativeConfirmation.ShowAsync(this, title, description, caption);
        viewModel.ChooseDestination = folders => FolderDestinationWindow.ChooseAsync(this, folders);
        viewModel.ShowBatchEditor = batch => new BatchEditWindow(batch).ShowDialog<bool>(this);
        viewModel.ShowMergeWorks = merge => new MergeWorksWindow(merge).ShowDialog<WorkMergeResult?>(this);
        viewModel.PickReceiptArchive = PickReceiptArchiveAsync;
        viewModel.ShowReceiptDetails = details => new ReceiptDetailsWindow(details).ShowDialog(this);
        var progressCancellation = new CancellationTokenSource();
        WindowFeedback.GuardClose(this, () => viewModel.Changing || viewModel.RuntimePage?.Changing == true ||
            viewModel.RuntimePage?.Retention.Saving == true, message => viewModel.Message = message);
        var progressTimer = new DispatcherTimer { Interval = TimeSpan.FromSeconds(2) };
        progressTimer.Tick += async (_, _) => await viewModel.RefreshProgressAsync(progressCancellation.Token);
        Opened += (_, _) =>
        {
            WindowPlacement.FitInitialWindowsPlacement(this);
            UpdateClientLayout();
            progressTimer.Start();
        };
        Opened += async (_, _) =>
        {
            try
            {
                await viewModel.LoadAsync();
            }
            finally
            {
                Ready?.Invoke();
            }
        };
        Closed += (_, _) =>
        {
            progressTimer.Stop();
            progressCancellation.Cancel();
            progressCancellation.Dispose();
            viewModel.Dispose();
        };
    }

    private void UpdateClientLayout()
    {
        bool shortClient = ClientSize.Height < 600;
        bool narrowNav = ClientSize.Width < 1120;
        Classes.Set("short-client", shortClient);
        Classes.Set("narrow-nav", narrowNav);
        ShellGrid.ColumnDefinitions[0].Width = new GridLength(narrowNav ? 76 : 208);
        NavRail.Padding = narrowNav ? new Thickness(8, 12, 8, 12) : new Thickness(12, 14, 12, 14);
        WorkspaceChip.IsVisible = !narrowNav;
        AccountBlock.IsVisible = !narrowNav;
        if (DataContext is ShellViewModel model)
            model.CompactLayout = ClientSize.Width < 1020 || shortClient;
    }

    private void AppearanceClicked(object? sender, Avalonia.Interactivity.RoutedEventArgs args)
    {
        if (sender is not Control { Tag: string tag } || !int.TryParse(tag, out int mode))
            return;
        UserPreferences.SetTheme((AppearanceMode)mode);
    }

    private async Task<string?> PickReceiptArchiveAsync()
    {
        var file = await StorageProvider.SaveFilePickerAsync(new FilePickerSaveOptions
        {
            Title = "保存发布记录", SuggestedFileName = "发布记录.zip", DefaultExtension = "zip",
            FileTypeChoices = [new FilePickerFileType("ZIP 压缩包") { Patterns = ["*.zip"] }],
            ShowOverwritePrompt = false
        });
        return file?.TryGetLocalPath();
    }

    private async void TrashRecordTapped(object? sender, TappedEventArgs args)
    {
        if (DataContext is ShellViewModel model && args.Source is Control control &&
            (control as ListBoxItem ?? control.FindAncestorOfType<ListBoxItem>())?.DataContext is TrashRow row)
        {
            model.CurrentTrashRow = row;
            await model.ViewTrashRecordCommand.ExecuteAsync(null);
        }
    }

    private async void ReceiptTapped(object? sender, TappedEventArgs args)
    {
        if (DataContext is ShellViewModel model && args.Source is Control control &&
            (control as ListBoxItem ?? control.FindAncestorOfType<ListBoxItem>())?.DataContext is CatalogRow row)
        {
            model.CurrentCatalogRow = row;
            await model.OpenReceiptCommand.ExecuteAsync(null);
        }
    }

    private async Task<UploadFile[]> ChooseImportsAsync(string source)
    {
        if (source == "folder")
        {
            var folders = await StorageProvider.OpenFolderPickerAsync(new FolderPickerOpenOptions
            {
                Title = "选择素材文件夹", AllowMultiple = true
            });
            return await Task.Run(() => folders.Select(folder => folder.TryGetLocalPath())
                .Where(path => path is not null).SelectMany(path => FilesIn(path!)).DistinctBy(file => file.Path)
                .Take(501).ToArray());
        }

        bool newWork = source == "new-work";
        var extensions = ImportExtensions.Where(extension => !newWork || extension != ".zip");
        var files = await StorageProvider.OpenFilePickerAsync(new FilePickerOpenOptions
        {
            Title = newWork ? "选择新作品的图片或视频" : "选择素材或 ZIP 文件", AllowMultiple = true,
            FileTypeFilter = [new FilePickerFileType(newWork ? "图片和视频" : "图片、视频和 ZIP")
                { Patterns = extensions.Select(extension => "*" + extension).ToArray() },
                FilePickerFileTypes.All]
        });
        return files.Select(file => file.TryGetLocalPath()).Where(path => path is not null)
            .Select(path => new UploadFile(path!, Path.GetFileName(path!))).ToArray();
    }

    private static readonly HashSet<string> ImportExtensions = new(StringComparer.OrdinalIgnoreCase)
        { ".png", ".jpg", ".jpeg", ".webp", ".avif", ".gif", ".mp4", ".mov", ".webm", ".m4v", ".zip" };

    internal static IEnumerable<UploadFile> FilesIn(string folder)
    {
        var directory = new DirectoryInfo(folder);
        var options = new EnumerationOptions { RecurseSubdirectories = true, AttributesToSkip = FileAttributes.ReparsePoint };
        foreach (var path in Directory.EnumerateFiles(directory.FullName, "*", options))
        {
            if (!IsImportCandidate(path))
                continue;
            string relative = Path.GetRelativePath(directory.FullName, path);
            string name = directory.Parent is null ? relative : Path.Combine(directory.Name, relative);
            yield return new UploadFile(path, name.Replace('\\', '/'));
        }
    }

    private static bool IsImportCandidate(string path)
    {
        if (ImportExtensions.Contains(Path.GetExtension(path)))
            return true;

        // Include recognizable containers with other names. The backend still
        // determines their format and whether the full content can be imported.
        Span<byte> header = stackalloc byte[12];
        try
        {
            using var input = File.Open(path, FileMode.Open, FileAccess.Read, FileShare.ReadWrite | FileShare.Delete);
            ReadOnlySpan<byte> prefix = header[..input.ReadAtLeast(header, header.Length, false)];
            return prefix.StartsWith<byte>([0x89, 0x50, 0x4E, 0x47, 0x0D, 0x0A, 0x1A, 0x0A]) ||
                   prefix.StartsWith<byte>([0xFF, 0xD8]) || prefix.StartsWith("GIF87a"u8) || prefix.StartsWith("GIF89a"u8) ||
                   prefix.StartsWith<byte>([0x1A, 0x45, 0xDF, 0xA3]) ||
                   prefix.StartsWith<byte>([0x50, 0x4B, 0x03, 0x04]) || prefix.StartsWith<byte>([0x50, 0x4B, 0x05, 0x06]) ||
                   prefix.StartsWith<byte>([0x50, 0x4B, 0x07, 0x08]) ||
                   prefix.Length == header.Length && (prefix.StartsWith("RIFF"u8) && prefix[8..].SequenceEqual("WEBP"u8) ||
                       IsMediaBox(prefix[4..8]));
        }
        catch (Exception error) when (error is IOException or UnauthorizedAccessException)
        {
            return false;
        }
    }

    private static bool IsMediaBox(ReadOnlySpan<byte> type) =>
        type.SequenceEqual("ftyp"u8) || type.SequenceEqual("moov"u8) || type.SequenceEqual("mdat"u8) ||
        type.SequenceEqual("wide"u8) || type.SequenceEqual("free"u8) || type.SequenceEqual("skip"u8);
}