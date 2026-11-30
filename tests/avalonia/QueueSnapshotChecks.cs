using System.Text.Json;
using Avalonia.Controls;
using Avalonia.Threading;
using Avalonia.VisualTree;
using CommunityToolkit.Mvvm.Input;
using Xuzuo.Desktop;

internal static class QueueSnapshotChecks
{
    public static async Task VerifyAsync(MainWindow window, ShellViewModel shell, Uri endpoint)
    {
        var selected = shell.CurrentQueueRow ?? throw new InvalidOperationException("Select a fixture task.");
        Dispatcher.UIThread.RunJobs();
        var button = window.GetVisualDescendants().OfType<Button>().Single(item => Equals(item.Content, "查看稿件"));
        Require(button.IsVisible && button.IsEnabled, "A paused task must expose the read-only action on the queue toolbar.");
        var action = (IAsyncRelayCommand)button.Command!;

        using var client = new WorkspaceClient(endpoint);
        string path = $"/api/v2/publication-plans/{selected.Item.Id}";
        var original = await client.GetAsync<JsonElement>(path);
        var previousEditor = shell.ShowEditor;
        bool opened = false;
        try
        {
            shell.ShowEditor = async editor =>
            {
                var dialog = new WorkEditorWindow(editor);
                var closed = dialog.ShowDialog<bool>(window);
                try
                {
                    Dispatcher.UIThread.RunJobs();
                    opened = true;
                    Require(editor.ReadOnly && dialog.Title == "作品详情", "The action must reuse the shared editor in read-only mode.");
                    Require(editor.Title == "" && editor.Body == "隔离测试：投稿暂停\n这是冻结正文" && editor.Tags == "隔离话题",
                        "The view must show the platform title, description and topics frozen in the task.");
                    Require(editor.Context.Contains("隔离测试账号") && editor.Context.Contains("立即发布") &&
                        editor.Assets is { CanReorder: false } media && media.Items.Single().Name == "测试图.png",
                        "The task account, date and stored assets must be available for inspection.");
                    var controls = dialog.GetVisualDescendants().ToArray();
                    Require(controls.OfType<TextBox>().All(control => control.IsReadOnly) &&
                        !controls.OfType<Button>().Any(item => item.IsVisible && Equals(item.Content, "保存")),
                        "The read-only dialog must prevent modifying or saving a task.");
                }
                finally
                {
                    editor.CancelCommand.Execute(null);
                }
                return await closed;
            };

            await action.ExecuteAsync(null);
        }
        finally
        {
            shell.ShowEditor = previousEditor;
        }

        var after = await client.GetAsync<JsonElement>(path);
        Require(opened && original.GetRawText() == after.GetRawText() && ReferenceEquals(shell.CurrentQueueRow, selected),
            "Inspecting the snapshot must leave task state, revision, authorization and selection intact.");
        shell.CurrentQueueRow = null;
        Dispatcher.UIThread.RunJobs();
        Require(!button.IsEnabled, "The snapshot action must be disabled when nothing is selected.");
        shell.CurrentQueueRow = selected;
    }

    private static void Require(bool condition, string message)
    {
        if (!condition)
            throw new InvalidOperationException(message);
    }
}
