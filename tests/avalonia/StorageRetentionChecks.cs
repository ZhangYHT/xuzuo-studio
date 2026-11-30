using Avalonia.Controls;
using Avalonia.Threading;
using Avalonia.VisualTree;
using Xuzuo.Desktop;

internal static class StorageRetentionChecks
{
    internal static async Task VerifyAsync(RuntimeSettingsView view, StorageRetentionViewModel model, Uri endpoint)
    {
        var tabs = view.FindControl<TabControl>("SettingsTabs")!;
        tabs.SelectedIndex = 2;
        await model.LoadCommand.ExecutionTask!;
        Dispatcher.UIThread.RunJobs();
        var checks = view.GetVisualDescendants().OfType<CheckBox>().Where(box => box.IsEffectivelyVisible).ToArray();
        Require(model.CanEdit && checks.Length == 4 && model.Rules.Select(rule => rule.Enabled)
                .SequenceEqual([true, false, false, false]), "Each retention scope must have its own persisted default.");
        using var client = new WorkspaceClient(endpoint);
        const string path = "/api/v4/storage-retention";
        var before = await client.GetAsync<StorageRetention>(path);
        checks.Single(box => Equals(box.Content, model.Rules[1].Label)).IsChecked = true;
        model.Rules[1].Days = "75";
        model.Rules[2].Days = "0";
        await model.SaveAsync(_ => throw new InvalidOperationException("Invalid duration reached confirmation."));
        Require(model.Message.Contains("3650"), "Invalid retention days must be reported before a write.");
        model.Rules[2].Days = "35";
        model.Rules[2].Enabled = true;
        string? description = null;
        await model.SaveAsync(text => { description = text; return Task.FromResult(false); });
        Require(description is not null && description.Contains("移入回收站（75 天）") &&
            description.Contains("彻底删除回收站中的发布历史（35 天）") && before == await client.GetAsync<StorageRetention>(path),
            "Declining must leave both policies unchanged and describe the two separate aging periods.");
        // A separate settings client changes an untouched scope after the form was loaded.
        await client.WriteAsync<StorageRetention>(HttpMethod.Patch, path, new { CleanupHistoryDays = 700 });
        await model.SaveAsync(_ => Task.FromResult(true));
        var saved = await client.GetAsync<StorageRetention>(path);
        Require(saved == before with { CompletedHistoryEnabled = true, CompletedHistoryDays = 75,
                RecycledHistoryEnabled = true, RecycledHistoryDays = 35, CleanupHistoryDays = 700 },
            "The partial save must preserve edits to unrelated settings.");
        await client.WriteAsync<StorageRetention>(HttpMethod.Patch, path, before);
        await model.LoadAsync();
        Require(!model.Rules[1].Enabled && !model.Rules[2].Enabled, "Reload must reflect the saved policies.");
    }

    private static void Require(bool valid, string message)
    {
        if (!valid)
            throw new InvalidOperationException(message);
    }
}
