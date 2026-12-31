using CommunityToolkit.Mvvm.Input;
using System.Text.Json;

namespace Xuzuo.Desktop;

internal sealed partial class ShellViewModel
{
    internal Func<string, Task<UploadFile[]>>? PickImportFiles { get; set; }
    internal Func<ImportReviewViewModel, Task<ImportResult?>>? ShowImportReview { get; set; }
    private CancellationTokenSource? importCancellation;
    private string? importKey;
    private bool importing;

    public bool IsImporting => importing;
    public bool CanCancelImport => importing;

    private void SetImporting(bool value)
    {
        if (importing == value)
            return;
        importing = value;
        OnPropertyChanged(nameof(IsImporting));
        OnPropertyChanged(nameof(CanCancelImport));
    }

    [RelayCommand]
    private async Task CancelImportAsync()
    {
        if (importKey is not { } key)
            return;
        SetImporting(false);
        ActionMessage = "正在取消导入…";
        try
        {
            await client!.CancelImportAsync(key);
        }
        catch (Exception error) when (error is HttpRequestException or JsonException or InvalidOperationException or OperationCanceledException)
        {
        }
        importCancellation?.Cancel();
    }

    [RelayCommand]
    private Task ImportAsync(string source) => ReviewFilesAsync(source);

    [RelayCommand]
    private Task NewWorkAsync()
    {
        if (!IsWorks)
            return Task.CompletedTask;
        var folders = WorksFolderTree.Roots.SelectMany(Descendants).Where(folder => folder.FolderId is not null)
            .Select(folder => new FolderDestination(folder.FolderId, folder.Breadcrumb));
        FolderDestination[] choices = [new(null, "未分类"), .. folders];
        var current = choices.FirstOrDefault(folder => folder.Id == WorksFolderTree.Selected?.FolderId) ?? choices[0];
        return ReviewFilesAsync("new-work", new NewWorkFolders(choices, current));
    }

    private Task ReviewFilesAsync(string source, NewWorkFolders? newWork = null) => ChangeAsync(async () =>
    {
        if (PickImportFiles is null || ShowImportReview is null)
            return "";

        UploadFile[] files;
        try
        {
            files = await PickImportFiles(source);
        }
        catch (Exception error) when (error is IOException or UnauthorizedAccessException)
        {
            return "无法读取所选素材。请检查文件夹访问权限。";
        }
        if (files.Length == 0)
            return "";
        ActionMessage = "正在读取素材…";
        ImportPreview preview;
        string key = RequestId();
        using var cancellation = new CancellationTokenSource();
        importCancellation = cancellation;
        importKey = key;
        SetImporting(true);
        try
        {
            var read = client!.PreviewImportAsync(files, key, cancellation.Token);
            while (!read.IsCompleted)
            {
                var finished = await Task.WhenAny(read, Task.Delay(500, cancellation.Token));
                if (finished == read)
                    break;
                try
                {
                    var progress = await client.GetImportProgressAsync(key, cancellation.Token);
                    if (progress.Active && !cancellation.IsCancellationRequested)
                    {
                        string amount = progress.TotalBytes > 0 ? $"，{progress.Bytes * 100 / progress.TotalBytes}%" : "";
                        ActionMessage = $"正在读取素材… {progress.Files}/{progress.TotalFiles} 个文件{amount}";
                    }
                }
                catch (Exception error) when (error is HttpRequestException or JsonException or InvalidOperationException or OperationCanceledException)
                {
                    if (cancellation.IsCancellationRequested)
                        throw new OperationCanceledException(cancellation.Token);
                }
            }
            preview = await read;
        }
        catch (OperationCanceledException) when (cancellation.IsCancellationRequested)
        {
            return "已取消导入。";
        }
        catch (HttpRequestException)
        {
            return "读取素材失败，未产生导入结果。请检查文件是否可读取后重试。";
        }
        catch (JsonException)
        {
            return "读取素材失败，未产生导入结果。请重试。";
        }
        catch (Exception error) when (error is IOException or UnauthorizedAccessException)
        {
            return "有文件无法读取，请重新选择素材。";
        }
        finally
        {
            importCancellation = null;
            importKey = null;
            SetImporting(false);
        }
        ActionMessage = "";
        var review = new ImportReviewViewModel(preview, client, newWork);
        var result = await ShowImportReview(review);
        if (result is not null)
        {
            if (result.Created != 0 && review.ConfirmedWorkFolder is { } destination)
            {
                var node = WorksFolderTree.Roots.SelectMany(Descendants).FirstOrDefault(folder =>
                    folder.FolderId == destination.Id && WorksFolderTree.IsMoveDestination(folder, forFolder: false));
                if (node is not null)
                    WorksFolderTree.Selected = node;
            }
            return $"新增 {result.Created} 条，替换 {result.Replaced} 条，跳过 {result.Skipped} 条。";
        }
        if (!review.CanDiscard)
            return "正在刷新作品库，请核对上次导入结果。";
        await client.WriteAsync<ActionResult>(HttpMethod.Post, $"/api/v2/imports/{preview.Id}/discard", new { });
        return "";
    });
}
