using Avalonia;
using Avalonia.Controls;
using Avalonia.Headless;
using Avalonia.Threading;
using Avalonia.VisualTree;
using Xuzuo.Desktop;

internal static class AccountManagementSmoke
{
    public static int Run(string address)
    {
        var endpoint = WorkspaceClient.ParseEndpoint(["--connect", address]);
        if (endpoint is null)
            return 2;
        AppBuilder.Configure<App>()
            .UseSkia()
            .UseHeadless(new AvaloniaHeadlessPlatformOptions { UseHeadlessDrawing = false })
            .SetupWithoutStarting();
        using var deadline = new CancellationTokenSource(TimeSpan.FromSeconds(32));
        int result = 1;
        Dispatcher.UIThread.Post(async () =>
        {
            var shell = new ShellViewModel(endpoint);
            var model = shell.AccountsPage!;
            var window = new MainWindow(shell) { Width = 1100, Height = 630 };
            try
            {
                window.Show();
                shell.SelectedPage = shell.Navigation.Single(page => page.Id == "accounts");
                await shell.NavigationLoad;
                Dispatcher.UIThread.RunJobs();
                Require(model.LoadError.Length == 0 && model.Rows.Length == 2, model.LoadError);
                var visible = window.GetVisualDescendants().OfType<TextBlock>().Where(control => control.IsEffectivelyVisible)
                    .Select(control => control.Text).ToHashSet();
                Require(visible.Contains("上次核验") && visible.Contains("最近更新") && visible.Contains("采集联动"),
                    "Account verification times and collection state must be distinct columns.");
                var browserAccount = model.Rows.Single(row => row.Handle == "login_fixture_4829");
                Require(browserAccount.Name == "虚构登录账号" && browserAccount.Login == "登录状态未核实" &&
                    browserAccount.VerifiedAt != "未核验" && browserAccount.LastVerification == "已登录" &&
                    browserAccount.UpdatedAt != "—", "Persisted verification was confused with current login or edit time.");
                model.Search = "fixture_4829";
                Require(model.Rows.Length == 1 && model.Rows[0] == browserAccount, "Handle search lost its account.");
                model.Selected = browserAccount;
                model.StatusFilter = "启用";
                Require(model.CanOpen && !model.CanRecycle && model.RecycleReason.Contains("Chrome"), "Open browser did not block recycling.");
                await model.OpenCommand.ExecuteAsync("open");
                Require(model.Message == "已打开测试页" && model.Selected?.Login == "登录状态未核实",
                    "The immediate reload must retain the unverified state before the background observation is visible.");
                for (int retry = 0; retry < 320 && model.Selected?.Login != "已登录"; retry++)
                    await Task.Delay(50, deadline.Token);
                Require(shell.IsAccounts && model.Search == "fixture_4829" && model.StatusFilter == "启用" &&
                    model.Rows is [var refreshed] && model.Selected == refreshed && refreshed.Item.Id == browserAccount.Item.Id &&
                    refreshed.Login == "已登录" && refreshed.Item.LoginVerifiedAt != browserAccount.Item.LoginVerifiedAt &&
                    refreshed.Item.UpdatedAt == browserAccount.Item.UpdatedAt && model.Message == "已打开测试页",
                    "Passive login refresh must update the same selected account in place, preserving filters, edit time and manual feedback.");
                model.Search = "";
                model.StatusFilter = "全部状态";
                foreach (var destination in new[] { "open-homepage", "open-creator" })
                {
                    await model.OpenCommand.ExecuteAsync(destination);
                    Require(model.Message == "已打开测试页", $"Wrong result for {destination}: {model.Message}");
                }
                for (int retry = 0; retry < 40 && model.Selected?.Avatar is null; retry++)
                    await Task.Delay(50, deadline.Token);
                Require(model.Selected?.Avatar is not null, "Valid proxy avatar did not render.");
                await VerifyCollectionBindingAsync(window, model, deadline.Token);

                var previous = model.PendingLogin?.Id;
                Require(previous is not null && model.AddCaption == "继续添加账号", "Pending registration was not surfaced.");
                using (var login = model.LoginDialog())
                {
                    await login.OpenAsync();
                    Require(login.Session?.Id == previous && login.Waiting && login.CanCancel, "Resume created a different profile.");
                    await login.CancelCommand.ExecuteAsync(null);
                    Require(login.Session?.Status == "cancelled", "Existing login session did not cancel.");
                }
                await model.LoadAsync(deadline.Token);
                Require(model.PendingLogin is null && model.AddCaption == "添加账号", "Cancelled registration remained pending.");
                using (var login = model.LoginDialog())
                {
                    await login.OpenAsync();
                    Require(login.Session is { Status: "waiting_login" } fresh && fresh.Id != previous,
                        "Starting a new registration did not allocate its own session.");
                    await login.CancelCommand.ExecuteAsync(null);
                }

                var other = model.Rows.Single(row => row.Name == "可回收虚构账号");
                model.Selected = other;
                Require(model.CanToggle && model.CanRecycle, "Inactive profile should have account management controls.");
                var previouslyOpened = model.CollectionDialog();
                await model.ToggleCommand.ExecuteAsync(null);
                Require(model.Selected?.Item.Id == other.Item.Id && model.Selected.Status == "停用", "Status change lost account selection.");
                Require(!model.CanConfigureCollection && model.CollectionDialog() is null, "Disabled accounts must not offer binding edits.");
                Require(previouslyOpened is not null, "The old dialog must represent the prior active revision.");
                await previouslyOpened!.LoadAsync();
                Require(previouslyOpened.Choices.Length == 0 && previouslyOpened.ChoiceHint.Contains("已停用"),
                    "A dialog opened before a status change must not expose binding writes after loading.");
                await model.RecycleAsync(model.Selected!);
                Require(model.Rows.All(row => row.Item.Id != other.Item.Id), "Recycled account remained visible.");
                result = 0;
                Console.WriteLine("Avalonia account view, scoped actions and login sessions verified.");
            }
            catch (Exception error)
            {
                Console.Error.WriteLine(error);
            }
            finally
            {
                window.Close();
                deadline.Cancel();
            }
        });
        Dispatcher.UIThread.MainLoop(deadline.Token);
        return result;
    }

    private static async Task VerifyCollectionBindingAsync(Window owner, AccountManagementViewModel catalog, CancellationToken cancellation)
    {
        Require(catalog.CanConfigureCollection && catalog.Selected?.CollectionBinding == "未绑定",
            "The active Douyin account must offer its cached binding action.");
        await SaveAsync(false);
        Require(catalog.Selected?.CollectionBinding == "已绑定 · 监控暂停",
            "Binding a cached authorized account must preserve its paused collection status.");
        await SaveAsync(true);
        Require(catalog.Selected?.CollectionBinding == "未绑定", "Unbinding must refresh the same account.");

        async Task SaveAsync(bool unbind)
        {
            var model = catalog.CollectionDialog() ?? throw new InvalidOperationException("Missing account binding action.");
            var dialog = new AccountCollectionBindingWindow(model);
            var closed = dialog.ShowDialog<bool>(owner);
            try
            {
                for (int retry = 0; retry < 40 && model.Choices.Length == 0 && model.Error.Length == 0; retry++)
                    await Task.Delay(50, cancellation);
                Dispatcher.UIThread.RunJobs();
                Require(model.Error.Length == 0 && model.Choices.Length == (unbind ? 2 : 1), model.Error);
                Require(model.Choices.Count(choice => choice.SecUid == "fixture_public_uid") == 1 &&
                    model.Choices.All(choice => choice.SecUid != "different_fixture_uid"),
                    "Only the sync service matching the selected browser identity is editable.");
                var combo = dialog.GetVisualDescendants().OfType<ComboBox>().Single();
                combo.SelectedItem = model.Choices.Single(choice => unbind ? choice.SecUid.Length == 0 : choice.SecUid.Length > 0);
                Require(model.SaveCommand.CanExecute(null), "An explicit valid choice must enable save.");
                await model.SaveCommand.ExecuteAsync(null);
                Require(await closed.WaitAsync(TimeSpan.FromSeconds(3), cancellation), model.Error);
                await catalog.CollectionDialogClosedAsync(true);
            }
            finally
            {
                if (!closed.IsCompleted)
                    dialog.Close();
            }
        }
    }

    private static void Require(bool condition, string message)
    {
        if (!condition)
            throw new InvalidOperationException(message);
    }
}
