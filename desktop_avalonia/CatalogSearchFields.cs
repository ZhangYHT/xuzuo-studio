namespace Xuzuo.Desktop;

internal sealed class CatalogSearchFields
{
    private readonly string[] terms;
    private readonly string[] topics;
    private readonly string[] paths;

    public CatalogSearchFields(IEnumerable<string?> copy, string[]? tags, WorkAsset[]? assets, string[]? category,
        string[]? accounts = null, string[]? originalCategory = null)
    {
        terms = DistinctText(copy.Concat(accounts ?? []));
        topics = DistinctText((tags ?? []).Where(tag => !string.IsNullOrWhiteSpace(tag))
            .Select(tag => "#" + tag.TrimStart('#', '＃')));
        paths = DistinctText((assets ?? []).OfType<WorkAsset>().SelectMany(asset => new[]
            {
                asset.Name, asset.OriginalName, asset.SourceReference, asset.SourceRelativePath, asset.SourcePath
            }).Append(string.Join("/", category ?? [])).Append(string.Join("/", originalCategory ?? []))
            .Select(path => path?.Replace('\\', '/')));
    }

    public bool Matches(string query, string topic, string path) =>
        terms.Any(text => text.Contains(query, StringComparison.OrdinalIgnoreCase)) ||
        topics.Any(text => text.Contains(topic, StringComparison.OrdinalIgnoreCase)) ||
        paths.Any(text => text.Contains(path, StringComparison.OrdinalIgnoreCase));

    private static string[] DistinctText(IEnumerable<string?> values) => values.OfType<string>()
        .Where(value => !string.IsNullOrWhiteSpace(value)).Distinct(StringComparer.OrdinalIgnoreCase).ToArray();
}
