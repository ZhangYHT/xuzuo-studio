using Avalonia.Controls;
using Avalonia.Interactivity;
using Avalonia.Platform.Storage;

namespace Xuzuo.Desktop;

public sealed partial class RuntimeSettingsView : UserControl
{
    public RuntimeSettingsView()
    {
        InitializeComponent();
        AttachedToVisualTree += (_, _) => ShowInterfacePreferences();
    }

    private void ShowInterfacePreferences()
    {
        ThemeSystem.IsChecked = UserPreferences.Theme == AppearanceMode.System;
        ThemeLight.IsChecked = UserPreferences.Theme == AppearanceMode.Light;
        ThemeDark.IsChecked = UserPreferences.Theme == AppearanceMode.Dark;
        DensityCompact.IsChecked = UserPreferences.Density == DensityMode.Compact;
        DensityComfortable.IsChecked = UserPreferences.Density == DensityMode.Comfortable;
        DensitySpacious.IsChecked = UserPreferences.Density == DensityMode.Spacious;
    }

    private void ThemeClicked(object? sender, RoutedEventArgs args)
    {
        if (sender is Control { Tag: string tag } && int.TryParse(tag, out int mode))
            UserPreferences.SetTheme((AppearanceMode)mode);
    }

    private void DensityClicked(object? sender, RoutedEventArgs args)
    {
        if (sender is Control { Tag: string tag } && int.TryParse(tag, out int mode))
            UserPreferences.SetDensity((DensityMode)mode);
    }

    internal void ClearCredential() => DeviceCredential.Text = "";

    private async void SettingsTabChanged(object? sender, SelectionChangedEventArgs args)
    {
        if (!ReferenceEquals(args.Source, SettingsTabs) || DataContext is not RuntimeSettingsViewModel model)
            return;
        model.Retention.IsOpen = SettingsTabs.SelectedIndex == 2;
        if (SettingsTabs.SelectedIndex == 1)
            await model.Notifications.RefreshCommand.ExecuteAsync(null);
        else if (model.Retention.IsOpen)
            await model.Retention.LoadCommand.ExecuteAsync(null);
    }

    private async void SaveRetentionClicked(object? sender, RoutedEventArgs args)
    {
        if (DataContext is RuntimeSettingsViewModel model && TopLevel.GetTopLevel(this) is Window owner)
            await model.Retention.SaveAsync(description =>
                NativeConfirmation.ShowAsync(owner, "确认自动处理历史记录", description, "确认保存"));
    }

    private async void SaveClicked(object? sender, RoutedEventArgs args)
    {
        if (DataContext is RuntimeSettingsViewModel model && model.CanConfigure)
        {
            var credential = DeviceCredential.Text;
            ClearCredential();
            await model.SaveCollectionAsync(credential);
        }
    }

    private async void DownloadUpdateClicked(object? sender, RoutedEventArgs args)
    {
        if (DataContext is RuntimeSettingsViewModel model && TopLevel.GetTopLevel(this) is { } top)
            await model.Updates.DownloadAsync(async () =>
            {
                var folders = await top.StorageProvider.OpenFolderPickerAsync(new FolderPickerOpenOptions
                {
                    Title = "选择安装包保存文件夹", AllowMultiple = false
                });
                using var folder = folders.FirstOrDefault();
                return folder?.TryGetLocalPath();
            });
    }

    private async void OpenReleaseNotesClicked(object? sender, RoutedEventArgs args)
    {
        if (DataContext is RuntimeSettingsViewModel model && model.Updates.Update is { } release &&
            TopLevel.GetTopLevel(this) is { } top && !await top.Launcher.LaunchUriAsync(release.Notes))
            model.Updates.Message = "无法打开浏览器。";
    }
}