using Avalonia;
using Avalonia.Controls;
using Avalonia.Controls.ApplicationLifetimes;
using Avalonia.Interactivity;

namespace Xuzuo.Desktop;

public sealed partial class RuntimeSettingsView : UserControl
{
    public RuntimeSettingsView()
    {
        InitializeComponent();
        DataContextChanged += (_, _) => AttachUpdateActions();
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

    private async void OpenReleaseNotesClicked(object? sender, RoutedEventArgs args)
    {
        if (DataContext is RuntimeSettingsViewModel model && model.Updates.Update is { } release &&
            TopLevel.GetTopLevel(this) is { } top && !await top.Launcher.LaunchUriAsync(release.Notes))
            model.Updates.Message = "无法打开浏览器。";
    }

    private void AttachUpdateActions()
    {
        if (DataContext is RuntimeSettingsViewModel model)
        {
            model.Updates.InstallRequest = RequestUpdateInstallAsync;
            model.Updates.ConfirmInstall = ConfirmUpdateInstallAsync;
            model.Updates.DownloadPageLauncher = uri => _ = LaunchDownloadPageAsync(model, uri);
        }
    }

    /// <summary>Open the public releases/tag page so the installer can be downloaded manually.</summary>
    private async Task LaunchDownloadPageAsync(RuntimeSettingsViewModel model, Uri uri)
    {
        if (TopLevel.GetTopLevel(this) is { } top && !await top.Launcher.LaunchUriAsync(uri))
            model.Updates.Message = "无法打开浏览器，请在浏览器中访问 GitHub 发布页手动下载安装。";
    }

    /// <summary>Ask before interrupting a busy publication queue.</summary>
    private async Task<bool> ConfirmUpdateInstallAsync()
    {
        if (TopLevel.GetTopLevel(this) is not Window owner ||
            owner.DataContext is not ShellViewModel shell)
            return true;
        bool busy = true;
        try
        {
            busy = await shell.HasProcessingQueueAsync(CancellationToken.None);
        }
        catch
        {
            // If the queue state cannot be read, stay conservative and ask.
        }
        if (!busy)
            return true;
        return await NativeConfirmation.ShowAsync(owner, "发布队列仍有任务",
            "发布队列中还有处理中的任务。安装更新会退出序作；如果当前正在投稿，会中断这一条。\n\n" +
            "建议等当前投稿完成后再更新；确认要继续吗？", "仍要更新并退出");
    }

    /// <summary>Hand the verified installer to the launcher, then close the window so the files unlock.</summary>
    private static async Task<bool> RequestUpdateInstallAsync(string installerPath, CancellationToken cancellation)
    {
        if (!await NativeDesktopSession.RequestUpdateInstallAsync(installerPath, cancellation))
            return false;
        // Let the update page show that the app is about to restart.
        await Task.Delay(TimeSpan.FromMilliseconds(700), CancellationToken.None);
        if (Application.Current?.ApplicationLifetime is not IClassicDesktopStyleApplicationLifetime desktop)
            return false;
        desktop.Shutdown();
        return true;
    }
}
