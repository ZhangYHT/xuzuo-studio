using System.Text.Json;
using Avalonia.Controls;
using Avalonia.Threading;
using Avalonia.VisualTree;
using Xuzuo.Desktop;

internal static class ArrangementChecks
{
    internal static async Task VerifyAsync(Window owner)
    {
        PublicationWorkOption[] works = [new("果", "作品甲", 3), new("竹", "作品乙", 7)];
        var accounts = Enumerable.Range(0, 5)
            .Select(index => new PublicationAccountOption($"account-{index}", $"隔离账号 {index + 1}"))
            .ToArray();
        var model = new PublicationArrangementViewModel(works, accounts);
        var dialog = new PublishWindow(model);
        int confirmations = 0;
        model.Close += result => confirmations += result is null ? 0 : 1;
        var completion = dialog.ShowDialog<PublicationArrangement?>(owner);
        Dispatcher.UIThread.RunJobs();

        try
        {
            var checkboxes = dialog.GetVisualDescendants().OfType<CheckBox>().Where(control => control.IsEffectivelyVisible).ToArray();
            Require(checkboxes.Length == 8 && checkboxes.All(control => control.IsChecked == false),
                "The native matrix must show both works, first four accounts, and no default pair.");
            Require(!model.ConfirmCommand.CanExecute(null), "An explicit account selection is required.");
            model.ConfirmCommand.Execute(null);
            Require(!completion.IsCompleted, "A direct command invocation must also require a checked target.");
            checkboxes[0].IsChecked = true;
            Require(model.Rows[0].Choices[0].IsChecked && model.ConfirmCommand.CanExecute(null),
                "Changing a native checkbox must authorize its single target.");

            model.NextAccountsCommand.Execute(null);
            model.Columns[0].ToggleCommand.Execute(null);
            Require(model.Rows.All(row => row.Choices[0].IsChecked), "The account header must select both works.");
            model.PreviousAccountsCommand.Execute(null);
            Require(model.Rows[0].Choices[0].IsChecked && !model.Rows[1].Choices[0].IsChecked,
                "Changing the visible accounts must keep individual earlier choices.");
            model.ConfirmCommand.Execute(null);
            var arranged = await completion;
            model.ConfirmCommand.Execute(null);
            Require(confirmations == 1, "A closed confirmation must not produce a new batch.");
            Require(arranged is not null && arranged.Targets.SequenceEqual([
                new PublicationTarget("果", "account-0", 3), new PublicationTarget("果", "account-4", 3),
                new PublicationTarget("竹", "account-4", 7)
            ]), "Confirmation must include only explicitly selected pairs and their source revisions.");
        }
        finally
        {
            if (!completion.IsCompleted)
                dialog.Close();
        }

        var large = new PublicationArrangement(Guid.NewGuid().ToString("N"), Enumerable.Range(0, 501)
            .Select(index => new PublicationTarget($"work-{index}", "account", 1)).ToArray());
        var requests = large.Requests().ToArray();
        Require(requests.Select(request => request.Targets.Length).SequenceEqual([500, 1]) &&
                requests.Select(request => request.ChunkOffset).SequenceEqual([0, 500]) &&
                requests.All(request => request.OperationId == large.OperationId && request.ExpectedTargets == 501 && request.Start) &&
                requests.Select(request => request.IdempotencyKey).SequenceEqual(large.Requests().Select(request => request.IdempotencyKey)),
            "Chunking must preserve one confirmation scope and stable retry keys.");
        VerifyTargetJson();
        await VerifyRenamingAsync(owner);
        await VerifyReconciliationAsync(owner);
        await VerifyReceivedConfirmationAsync(owner);
        QueueFilterChecks.Verify();
    }

    private static void VerifyTargetJson()
    {
        var json = new JsonSerializerOptions { PropertyNamingPolicy = JsonNamingPolicy.SnakeCaseLower };
        Require(JsonSerializer.Serialize(new PublicationTarget("work", "account", 3), json) ==
            "{\"work_id\":\"work\",\"account_id\":\"account\",\"expected_revision\":3}",
            "An unchanged target must not carry an overrides field.");
        var changed = JsonSerializer.Serialize(new PublicationTarget("work", "account", 3,
            new PublicationOverrides("renamed", ["a", "b"])), json);
        Require(changed == "{\"work_id\":\"work\",\"account_id\":\"account\",\"expected_revision\":3," +
            "\"overrides\":{\"title\":\"renamed\",\"tags\":[\"a\",\"b\"]}}",
            "Only changed title/tags must be carried as snake_case overrides: " + changed);
        var pending = JsonSerializer.Deserialize<PublicationTarget>(
            "{\"work_id\":\"work\",\"account_id\":\"account\",\"expected_revision\":2,\"overrides\":{\"tags\":[\"a\"]}}", json);
        Require(pending?.Overrides is { Title: null, Tags: ["a"] },
            "A recovered confirmation must read the persisted overrides back.");
    }

    private static async Task VerifyRenamingAsync(Window owner)
    {
        var work = new PublicationWorkOption("work-rename", "原作品名称", 4, "立即发布", ["甲", "乙"]);
        var other = new PublicationWorkOption("work-other", "另一作品", 5, "立即发布", ["丙"]);
        var model = new PublicationArrangementViewModel([work, other],
            [new PublicationAccountOption("account", "隔离账号")]);
        var dialog = new PublishWindow(model);
        var completion = dialog.ShowDialog<PublicationArrangement?>(owner);
        Dispatcher.UIThread.RunJobs();

        try
        {
            Require(!model.HasManyTagsWarning, "Five or fewer tags must not show the plain-text warning.");
            model.Activate(work, PublicationCell.Title);
            Require(ReferenceEquals(model.SelectedRow?.Work, work) && !work.IsEditing &&
                    model.Rows.All(row => row.Choices.All(choice => !choice.IsChecked)),
                "The first click must select the row without editing or checking a target.");
            model.Activate(work, PublicationCell.Title);
            Require(work is { IsEditingTitle: true, IsEditingTags: false }, "The second click must open the title editor.");
            work.TitleDraft = "  本次改名  ";
            model.CommitEdit();
            Require(work.Title == "本次改名" && work.OriginalTitle == "原作品名称" && work.Overrides?.Title == "本次改名",
                "Committing must change only the publication copy, never the original name.");

            model.Activate(work, PublicationCell.Title);
            work.TitleDraft = "不应保存";
            model.CancelEdit();
            Require(work.Title == "本次改名" && !work.IsEditing, "Cancelling must discard the draft.");

            model.Activate(work, PublicationCell.Tags);
            Require(work.IsEditingTags, "The second click on the selected tags cell must open its editor.");
            work.TagsDraft = "#甲, 乙 丙，丁 戊 己,甲";
            model.CommitEdit();
            Require(work.Tags.SequenceEqual(["甲", "乙", "丙", "丁", "戊", "己"]),
                "Tags must be split on spaces, commas and hashes and deduplicated in order.");
            Require(model.HasManyTagsWarning && work.HasPlainTags &&
                    work.PlainTagsLabel.Contains("己") && work.PlainTagsLabel.Contains("纯文本"),
                "More than five tags must keep all of them, mark the extras as plain text and show the warning.");

            model.Rows[0].Choices[0].IsChecked = true;
            model.ConfirmCommand.Execute(null);
            var arrangement = await completion;
            Require(arrangement is not null && arrangement.Targets.Single() is
                { WorkId: "work-rename", AccountId: "account", ExpectedRevision: 4,
                  Overrides: { Title: "本次改名", Tags: ["甲", "乙", "丙", "丁", "戊", "己"] } },
                "Confirmation must carry the edited title and every tag as one-time overrides.");
        }
        finally
        {
            if (!completion.IsCompleted)
                dialog.Close();
        }
    }

    private static async Task VerifyReconciliationAsync(Window owner)
    {
        int openings = 0;
        var saved = new List<ReconcilePublicationRequest>();
        var model = new PublicationReconciliationViewModel("隔离作品", "隔离账号", "提交结果尚未确认", 9,
            () =>
            {
                openings++;
                return Task.CompletedTask;
            },
            request =>
            {
                saved.Add(request);
                return saved.Count == 1 ? Task.FromException(new HttpRequestException()) : Task.CompletedTask;
            });
        var dialog = new ResolvePublicationWindow(model);
        var closed = dialog.ShowDialog<bool>(owner);
        Dispatcher.UIThread.RunJobs();

        try
        {
            await model.ResolveCommand.ExecuteAsync(null);
            Require(saved.Count == 0, "A pending submission must remain fenced until explicitly confirmed.");
            await model.OpenCreatorCommand.ExecuteAsync(null);
            Require(openings == 1 && saved.Count == 0, "Opening the creator view must not save a result.");
            dialog.GetVisualDescendants().OfType<RadioButton>().Single(control => control.IsEffectivelyVisible).IsChecked = true;
            await model.ResolveCommand.ExecuteAsync(null);
            Require(model.Message.Length > 0 && !closed.IsCompleted, "An uncertain response must keep the dialog open.");
            await model.ResolveCommand.ExecuteAsync(null);
            Require(await closed && saved.Count == 2 && saved[0] == saved[1] && saved[0].ExpectedRevision == 9 &&
                saved[0].Confirmed && saved[0].Note.Length > 0,
                "A retry must keep the same explicitly confirmed result, revision and request key.");
        }
        finally
        {
            if (!closed.IsCompleted)
                dialog.Close();
        }
    }

    private static async Task VerifyReceivedConfirmationAsync(Window owner)
    {
        var requests = new List<ConfirmReceivedRequest>();
        var model = new PublicationReconciliationViewModel("隔离作品", "隔离账号", null, 11, null,
            _ => throw new InvalidOperationException("The explicit positive answer must not cancel the plan."),
            "isolated-account", request =>
            {
                requests.Add(request);
                return requests.Count == 1 ? Task.FromException(new HttpRequestException()) : Task.CompletedTask;
            });
        var dialog = new ResolvePublicationWindow(model);
        var closed = dialog.ShowDialog<bool>(owner);
        Dispatcher.UIThread.RunJobs();

        try
        {
            var choices = dialog.GetVisualDescendants().OfType<RadioButton>().Where(control => control.IsEffectivelyVisible).ToArray();
            Require(choices.Length == 2 && choices.All(control => control.IsChecked == false), "Verification requires an explicit result.");
            choices[0].IsChecked = true;
            Require(model.ReceivedConfirmed && !model.Confirmed && model.ResolveLabel == "登记平台已接收",
                "The selected native positive result must show its own action.");
            await model.ResolveCommand.ExecuteAsync(null);
            Require(requests.Count == 1 && !model.CanChangeOutcome && !closed.IsCompleted,
                "An unclear save result must retain the selected verification outcome.");
            await model.ResolveCommand.ExecuteAsync(null);
            Require(await closed.WaitAsync(TimeSpan.FromSeconds(3)) && model.ConfirmedReceived &&
                requests.Count == 2 && requests[0] == requests[1] && requests[0].ExpectedRevision == 11 &&
                requests[0].AccountId == "isolated-account" && requests[0].Confirmed,
                "The positive outcome must save for the same account, revision and request key.");
        }
        finally
        {
            if (!closed.IsCompleted)
                dialog.Close();
        }
    }

    private static void Require(bool success, string message)
    {
        if (!success)
            throw new InvalidOperationException(message);
    }
}
