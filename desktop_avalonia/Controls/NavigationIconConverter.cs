using System.Globalization;
using Avalonia;
using Avalonia.Controls;
using Avalonia.Data.Converters;

namespace Xuzuo.Desktop.Controls;

/// <summary>Maps a navigation page id to the matching Lucide geometry resource.</summary>
public sealed class NavigationIconConverter : IValueConverter
{
    private static readonly Dictionary<string, string> PageKeys = new(StringComparer.Ordinal)
    {
        ["home"] = "Icon.home",
        ["queue"] = "Icon.queue",
        ["works"] = "Icon.library",
        ["accounts"] = "Icon.account",
        ["receipts"] = "Icon.receipt",
        ["trash"] = "Icon.trash",
        ["settings"] = "Icon.settings",
        ["guide"] = "Icon.guide",
    };

    public object? Convert(object? value, Type targetType, object? parameter, CultureInfo culture)
    {
        if (value is not string id || Application.Current is null || !PageKeys.TryGetValue(id, out string? key))
            return null;
        return Application.Current.TryFindResource(key, out object? geometry) ? geometry : null;
    }

    public object? ConvertBack(object? value, Type targetType, object? parameter, CultureInfo culture) =>
        throw new NotSupportedException();
}
