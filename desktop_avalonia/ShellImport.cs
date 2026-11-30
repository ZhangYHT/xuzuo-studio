using CommunityToolkit.Mvvm.Input;

namespace Xuzuo.Desktop;

internal sealed partial class ShellViewModel
{
    internal Func<string, Task<UploadFile[]>>? PickImportFiles { get; set; }
    internal Func<ImportReviewViewModel, Task<ImportResult?>>? ShowImportReview { get; set; }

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
        if (files.Length > 500)
            return "单次最多导入 500 个文件，请分批选择。";

        ActionMessage = "正在读取素材…";
        ImportPreview preview;
        try
        {
            preview = await client!.PreviewImportAsync(files, RequestId());
        }
        catch (Exception error) when (error is IOException or UnauthorizedAccessException)
        {
            return "有文件无法读取，请重新选择素材。";
        }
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
