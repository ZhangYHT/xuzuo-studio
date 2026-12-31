namespace Xuzuo.Desktop;

/// <summary>Music library categories the workspace service publishes.</summary>
internal static class MusicCatalog
{
    // Used until the service answers; the service list wins afterwards.
    private static readonly string[] BuiltIn =
    [
        "推荐", "热门榜", "收藏", "飙升榜", "原创榜",
        "卡点", "纯音乐", "旅行", "DJ", "搞笑", "流行", "伤感"
    ];

    public static string[] Categories { get; private set; } = BuiltIn;

    public static void Load(string[]? categories)
    {
        if (categories is { Length: > 0 })
            Categories = categories;
    }

    /// <summary>The list plus the value already saved on a work, so a dropdown keeps it.</summary>
    public static string[] With(string? current)
    {
        string value = (current ?? "").Trim();
        if (value.Length == 0 || Categories.Contains(value, StringComparer.Ordinal))
            return Categories;
        return [value, .. Categories];
    }
}

internal sealed record MusicCategoriesResponse(string[] Categories);