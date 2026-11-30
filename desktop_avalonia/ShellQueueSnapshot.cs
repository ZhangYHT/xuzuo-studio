using CommunityToolkit.Mvvm.Input;

namespace Xuzuo.Desktop;

internal sealed partial class QueueRow
{
    public bool HasWorkSnapshot => Item.ControlRevision.HasValue && Permits("view");
}

internal sealed partial class ShellViewModel
{
    public bool CanViewQueueSnapshot => CurrentQueueRow?.HasWorkSnapshot == true && !Changing;

    [RelayCommand]
    private Task ViewQueueSnapshotAsync()
    {
        if (ShowEditor is not { } showEditor || CurrentQueueRow is not { HasWorkSnapshot: true } row)
            return Task.CompletedTask;

        return ChangeAsync(async () =>
        {
            var task = await client!.GetAsync<FrozenPublicationTask>($"/api/v2/publication-plans/{row.Item.Id}");
            if (task.Snapshot is not { } snapshot)
                return "暂时无法读取这条稿件的发布内容。";

            var work = new WorkItem(row.Item.WorkId, snapshot.PlatformTitle, snapshot.DescriptionBody ?? snapshot.Body,
                snapshot.Kind ?? "", null, null, task.Revision, snapshot.Tags, snapshot.MusicCategory,
                null, 0, 0, null, true, snapshot.Assets, null, null, null);
            using var editor = new WorkEditorViewModel(work, $"投稿稿件 · {row.Account} · {row.Schedule}",
                _ => Task.CompletedTask, client: client, readOnly: true);
            await showEditor(editor);
            return "";
        }, refresh: false);
    }

    private sealed record FrozenPublicationTask(int Revision, FrozenPublicationWork? Snapshot);
    private sealed record FrozenPublicationWork(string? PlatformTitle, string? DescriptionBody, string? Body,
        string? Kind, string[]? Tags, string? MusicCategory, WorkAsset[]? Assets);
}
