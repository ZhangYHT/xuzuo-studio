using System.Runtime.InteropServices;
using System.Text;
using Avalonia;
using Avalonia.Controls;
using Avalonia.Styling;

namespace Xuzuo.Desktop;

internal enum AppearanceMode
{
    System = 0,
    Light = 1,
    Dark = 2,
}

internal enum DensityMode
{
    Compact = 0,
    Comfortable = 1,
    Spacious = 2,
}

/// <summary>Per-user interface preferences stored beside the existing HKCU\Software\XuzuoStudio settings.</summary>
internal static class UserPreferences
{
    private const string SubKey = @"Software\XuzuoStudio";
    private const string ThemeValue = "InterfaceTheme";
    private const string DensityValue = "InterfaceDensity";
    private const int RegSz = 1;
    private const int KeyRead = 0x20019;
    private const int KeyWrite = 0x20006;
    private static readonly IntPtr HKeyCurrentUser = new(-2147483647);

    public static AppearanceMode Theme { get; private set; } = AppearanceMode.System;
    public static DensityMode Density { get; private set; } = DensityMode.Comfortable;

    static UserPreferences() => Load();

    internal static void Load()
    {
        Theme = ParseTheme(ReadValue(ThemeValue));
        Density = ParseDensity(ReadValue(DensityValue));
    }

    internal static void SetTheme(AppearanceMode mode)
    {
        Theme = mode;
        WriteValue(ThemeValue, ((int)mode).ToString());
        ApplyTheme(Application.Current);
    }

    internal static void SetDensity(DensityMode mode)
    {
        Density = mode;
        WriteValue(DensityValue, ((int)mode).ToString());
        if (Application.Current is { } app)
            ApplyDensityToOpenWindows(app);
    }

    internal static void ApplyTheme(Application? app)
    {
        if (app is null)
            return;
        app.RequestedThemeVariant = Theme switch
        {
            AppearanceMode.Light => ThemeVariant.Light,
            AppearanceMode.Dark => ThemeVariant.Dark,
            _ => ThemeVariant.Default,
        };
    }

    internal static void ApplyDensity(Window window)
    {
        window.Classes.Remove("density-compact");
        window.Classes.Remove("density-default");
        window.Classes.Remove("density-spacious");
        window.Classes.Add(Density switch
        {
            DensityMode.Compact => "density-compact",
            DensityMode.Spacious => "density-spacious",
            _ => "density-default",
        });
    }

    private static void ApplyDensityToOpenWindows(Application app)
    {
        if (app.ApplicationLifetime is not Avalonia.Controls.ApplicationLifetimes.IClassicDesktopStyleApplicationLifetime desktop)
            return;
        foreach (var window in desktop.Windows)
            ApplyDensity(window);
    }

    private static AppearanceMode ParseTheme(string? value) =>
        value is { Length: > 0 } && int.TryParse(value, out int parsed) && Enum.IsDefined(typeof(AppearanceMode), parsed)
            ? (AppearanceMode)parsed : AppearanceMode.System;

    private static DensityMode ParseDensity(string? value) =>
        value is { Length: > 0 } && int.TryParse(value, out int parsed) && Enum.IsDefined(typeof(DensityMode), parsed)
            ? (DensityMode)parsed : DensityMode.Comfortable;

    /// <summary>Hint that an update is waiting; the registry stores the same per-user values as the UI settings.</summary>
    internal static string? ReadSetting(string name) => ReadValue(name);

    internal static void WriteSetting(string name, string value) => WriteValue(name, value);

    internal static void DeleteSetting(string name)
    {
        if (!OperatingSystem.IsWindows())
            return;
        try
        {
            if (RegOpenKeyExW(HKeyCurrentUser, SubKey, 0, KeyWrite, out IntPtr key) != 0)
                return;
            try { RegDeleteValueW(key, name); }
            finally { RegCloseKey(key); }
        }
        catch
        {
            // Preferences are a convenience; never block the interface on registry access.
        }
    }

    private static string? ReadValue(string name)
    {
        if (!OperatingSystem.IsWindows())
            return null;
        try
        {
            if (RegOpenKeyExW(HKeyCurrentUser, SubKey, 0, KeyRead, out IntPtr key) != 0)
                return null;
            try
            {
                int size = 0;
                if (RegQueryValueExW(key, name, IntPtr.Zero, out int type, null, ref size) != 0 || type != RegSz || size <= 2)
                    return null;
                byte[] buffer = new byte[size];
                if (RegQueryValueExW(key, name, IntPtr.Zero, out type, buffer, ref size) != 0)
                    return null;
                return Encoding.Unicode.GetString(buffer, 0, Math.Max(0, size - 2));
            }
            finally
            {
                RegCloseKey(key);
            }
        }
        catch
        {
            return null;
        }
    }

    private static void WriteValue(string name, string value)
    {
        if (!OperatingSystem.IsWindows())
            return;
        try
        {
            if (RegCreateKeyExW(HKeyCurrentUser, SubKey, 0, null, 0, KeyWrite, IntPtr.Zero, out IntPtr key, out _) != 0)
                return;
            try
            {
                byte[] bytes = Encoding.Unicode.GetBytes(value + "\0");
                RegSetValueExW(key, name, 0, RegSz, bytes, bytes.Length);
            }
            finally
            {
                RegCloseKey(key);
            }
        }
        catch
        {
            // Preferences are a convenience; never block the interface on registry access.
        }
    }

    [DllImport("advapi32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    private static extern int RegOpenKeyExW(IntPtr key, string subKey, int options, int desired, out IntPtr result);

    [DllImport("advapi32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    private static extern int RegCreateKeyExW(IntPtr key, string subKey, int reserved, string? keyClass, int options,
        int desired, IntPtr security, out IntPtr result, out int disposition);

    [DllImport("advapi32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    private static extern int RegQueryValueExW(IntPtr key, string name, IntPtr reserved, out int type, byte[]? data, ref int size);

    [DllImport("advapi32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    private static extern int RegSetValueExW(IntPtr key, string name, int reserved, int type, byte[] data, int size);

    [DllImport("advapi32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    private static extern int RegDeleteValueW(IntPtr key, string name);

    [DllImport("advapi32.dll")]
    private static extern int RegCloseKey(IntPtr key);
}
