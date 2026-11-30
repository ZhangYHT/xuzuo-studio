using System.Text.RegularExpressions;
using Avalonia.Media.Imaging;
using CommunityToolkit.Mvvm.ComponentModel;
using CommunityToolkit.Mvvm.Input;

namespace Xuzuo.Desktop;

internal sealed record WorkAsset(string Id, string Name, string? File, string? Mime, string? SourceReference = null,
    string? SourceRelativePath = null, string? SourcePath = null, string? OriginalName = null);

internal sealed partial class WorkAssetsViewModel : ObservableObject, IDisposable
{
    private readonly WorkspaceClient client;
    private readonly string[] originalOrder;
    private CancellationTokenSource? previewRequest;
    private bool disposed;

    [ObservableProperty] private WorkAsset[] items;
    [ObservableProperty] private WorkAsset? selected;
    [ObservableProperty] private Bitmap? preview;

    public bool CanReorder { get; }
    public string Heading => CanReorder ? "素材顺序" : "素材";
    public bool HasImage => Preview is not null;
    public bool IsVideo => Selected?.Mime?.StartsWith("video/", StringComparison.OrdinalIgnoreCase) == true;
    public bool CanMoveUp => Selected is not null && Array.IndexOf(Items, Selected) > 0;
    public bool CanMoveDown => Selected is not null && Array.IndexOf(Items, Selected) < Items.Length - 1;
    public string[]? ModifiedOrder
    {
        get
        {
            var order = Items.Select(asset => asset.Id).ToArray();
            return order.SequenceEqual(originalOrder) ? null : order;
        }
    }

    public WorkAssetsViewModel(WorkspaceClient client, WorkAsset[]? assets, bool canReorder = true)
    {
        this.client = client;
        CanReorder = canReorder;
        items = assets ?? [];
        originalOrder = Items.Select(asset => asset.Id).ToArray();
        Selected = Items.FirstOrDefault();
    }

    partial void OnSelectedChanged(WorkAsset? value)
    {
        OnPropertyChanged(nameof(IsVideo));
        UpdateMoveActions();
        _ = UpdatePreviewAsync(value);
    }

    partial void OnItemsChanged(WorkAsset[] value) => UpdateMoveActions();
    partial void OnPreviewChanged(Bitmap? oldValue, Bitmap? newValue)
    {
        oldValue?.Dispose();
        OnPropertyChanged(nameof(HasImage));
    }

    private void UpdateMoveActions()
    {
        OnPropertyChanged(nameof(CanMoveUp));
        OnPropertyChanged(nameof(CanMoveDown));
    }

    [RelayCommand]
    private void MoveUp() => Move(-1);

    [RelayCommand]
    private void MoveDown() => Move(1);

    private void Move(int by)
    {
        if (!CanReorder || Selected is not { } asset)
            return;
        int position = Array.IndexOf(Items, asset);
        int next = position + by;
        if (position < 0 || next < 0 || next >= Items.Length)
            return;
        var reordered = Items.ToArray();
        (reordered[position], reordered[next]) = (reordered[next], reordered[position]);
        Items = reordered;
        Selected = asset;
    }

    private async Task UpdatePreviewAsync(WorkAsset? asset)
    {
        previewRequest?.Cancel();
        Preview = null;
        if (disposed || asset?.File is not { } file || !HasPreviewExtension().IsMatch(file))
            return;
        using var request = new CancellationTokenSource(TimeSpan.FromSeconds(4));
        previewRequest = request;
        try
        {
            var bytes = await client.GetBytesAsync($"/api/v3/thumbnails/{file}", 4 * 1024 * 1024, request.Token);
            request.Token.ThrowIfCancellationRequested();
            using var stream = new MemoryStream(bytes);
            Preview = new Bitmap(stream);
        }
        catch (Exception error) when (error is HttpRequestException or IOException or OperationCanceledException or InvalidOperationException or ArgumentException)
        {
            // The source name is available even when a thumbnail cannot be read.
        }
        finally
        {
            if (previewRequest == request)
                previewRequest = null;
        }
    }

    public void Dispose()
    {
        disposed = true;
        previewRequest?.Cancel();
        Preview = null;
    }

    [GeneratedRegex("^[a-f0-9]{32}\\.(png|jpg|jpeg|gif|webp|avif|mp4|mov|m4v|webm)$", RegexOptions.CultureInvariant)]
    private static partial Regex HasPreviewExtension();
}
