using System.Globalization;
using System.Net.Http.Headers;
using System.Text.Json;
using System.Text.RegularExpressions;
using CommunityToolkit.Mvvm.ComponentModel;
using CommunityToolkit.Mvvm.Input;

namespace Xuzuo.Desktop;

internal sealed record BatchEditWork(string Id, string Label, int Revision, string? Title = null,
    string[]? CategoryPath = null, string[]? SourcePaths = null);
internal sealed record BatchEditOperation(string Mode, object? Value);
internal sealed record BatchEditTarget(string Id, int ExpectedRevision, Dictionary<string, object> Changes);
internal sealed record BatchEditSheetItem(string Source, int RowNumber, string? Title, string? Body,
    string[]? Tags, string? MusicCategory, string? Error);
internal sealed record BatchEditSheet(BatchEditSheetItem[] Rows);
internal sealed record BatchEditSheetChoice(string? Id, string Label);
internal sealed record BatchEditSheetSelection(int RowNumber, string Source, string? Id, string Error);
internal sealed record BatchEditSheetResult(int RowNumber, string Source, string? Id, bool? Ok, string? Error);
internal sealed record BatchEditPublicationWindow(string MinDate, string MaxDate);
internal sealed record BatchEditValues(string? Title, string? Body, string[]? Tags, string? MusicCategory, PublicationIntent? Publication);
internal sealed record BatchEditItem(string Id, bool Ok, string? Error, BatchEditValues? Before, BatchEditValues? After);
internal sealed record BatchEditPreview(string PreviewId, BatchEditItem[] Items, BatchEditSheetResult[]? SheetRows);
internal sealed record BatchEditApplied(BatchEditItem[] Items, int Succeeded, int Failed, BatchEditSheetResult[]? SheetRows);
internal sealed record BatchEditDisplay(string Label, string Summary, string Detail);

internal sealed partial class BatchEditRow(BatchEditWork work) : ObservableObject
{
    public BatchEditWork Work { get; } = work;
    public string Label => Work.Label;
    [ObservableProperty] private string title = work.Title ?? "";
    public bool Changed => !string.Equals(Title, Work.Title ?? "", StringComparison.Ordinal);
}

internal sealed partial class BatchEditMappedRow(BatchEditSheetItem item, BatchEditSheetChoice[] choices, BatchEditSheetChoice selected) : ObservableObject
{
    public BatchEditSheetItem Item { get; } = item;
    public BatchEditSheetChoice[] Choices { get; } = choices;
    public string Label => $"{Item.RowNumber} · {Item.Source}";
    public string? Error => Item.Error;
    [ObservableProperty] private BatchEditSheetChoice selectedChoice = selected;
}

internal sealed partial class BatchEditViewModel : ObservableObject
{
    private static readonly Regex TemplateTokens = new(@"\{(原标题|序号|文件夹)\}", RegexOptions.CultureInvariant);
    private readonly WorkspaceClient client;
    private readonly Dictionary<string, BatchEditWork> works;
    private readonly Dictionary<string, string> candidateTitles = new(StringComparer.Ordinal);
    private (BatchEditPreview Preview, string Key)[] frozen = [];
    private bool datesLoaded;

    public BatchEditRow[] Works { get; }
    public string ScopeLabel => $"已选 {Works.Length} 条作品";
    public string[] BodyModes { get; } = ["保持正文", "替换正文", "清空正文"];
    public string[] TagsModes { get; } = ["保持话题", "替换话题", "清空话题", "追加话题", "移除话题"];
    public string[] MusicModes { get; } = ["保持音乐分类", "设置音乐分类", "恢复卡点"];
    public string[] MusicCategories { get; } = MusicCatalog.With("卡点");
    public string[] PublicationModes { get; } = ["保持公开日期", "立即发布", "抖音定时发布"];
    public string[] GenerationModes { get; } = ["按模板生成", "从候选标题分配"];
    public bool HasBodyValue => BodyMode == 1;
    public bool HasTagsValue => TagsMode is 1 or 3 or 4;
    public bool HasMusicValue => MusicMode == 1;
    public bool Scheduled => DateMode == 2;
    public bool UseCandidates => GenerationMode == 1;
    public bool Editing => Stage == 0;
    public bool Reviewing => Stage == 1;
    public bool Finished => Stage == 2;
    public bool CanBack => Reviewing && !Changing && !ApplyUnknown;
    public bool CanApply => Reviewing && !Changing && frozen.Any(batch => batch.Preview.Items.Any(item => item.Ok));
    public string ApplyLabel => ApplyUnknown ? "核对并重试本次保存" : "应用预览";
    public event Action<bool>? Close;

    [ObservableProperty] private int stage;
    [ObservableProperty] private int titleMode;
    [ObservableProperty] private int generationMode;
    [ObservableProperty] private int bodyMode;
    [ObservableProperty] private int tagsMode;
    [ObservableProperty] private int musicMode;
    [ObservableProperty] private int dateMode;
    [ObservableProperty] private string body = "";
    [ObservableProperty] private string tags = "";
    [ObservableProperty] private string musicCategory = "卡点";
    [ObservableProperty] private string template = "{原标题} {序号}";
    [ObservableProperty] private decimal sequence = 1;
    [ObservableProperty] private string candidates = "";
    [ObservableProperty] private DateTime? selectedDay;
    [ObservableProperty] private DateTime? firstDay;
    [ObservableProperty] private DateTime? lastDay;
    [ObservableProperty] private BatchEditMappedRow[] sheetRows = [];
    [ObservableProperty] private BatchEditDisplay[] displayed = [];
    [ObservableProperty] private BatchEditDisplay? currentDisplay;
    [ObservableProperty] private string message = "";
    [ObservableProperty] private bool changing;
    [ObservableProperty] private bool applyUnknown;

    internal BatchEditViewModel(WorkspaceClient client, IEnumerable<BatchEditWork> selection)
    {
        this.client = client;
        var distinct = selection.DistinctBy(work => work.Id).ToArray();
        works = distinct.ToDictionary(work => work.Id, StringComparer.Ordinal);
        Works = distinct.Select(work => new BatchEditRow(work)).ToArray();
    }

    partial void OnBodyModeChanged(int value) => OnPropertyChanged(nameof(HasBodyValue));
    partial void OnTagsModeChanged(int value) => OnPropertyChanged(nameof(HasTagsValue));
    partial void OnMusicModeChanged(int value) => OnPropertyChanged(nameof(HasMusicValue));
    partial void OnDateModeChanged(int value)
    {
        OnPropertyChanged(nameof(Scheduled));
        if (Scheduled && !datesLoaded)
            _ = LoadPublicationWindowAsync();
    }
    partial void OnGenerationModeChanged(int value) => OnPropertyChanged(nameof(UseCandidates));
    partial void OnCandidatesChanged(string value) => candidateTitles.Clear();
    partial void OnChangingChanged(bool value) => UpdateCommands();
    partial void OnApplyUnknownChanged(bool value)
    {
        OnPropertyChanged(nameof(ApplyLabel));
        UpdateCommands();
    }
    partial void OnStageChanged(int value)
    {
        OnPropertyChanged(nameof(Editing));
        OnPropertyChanged(nameof(Reviewing));
        OnPropertyChanged(nameof(Finished));
        UpdateCommands();
    }

    private void UpdateCommands()
    {
        OnPropertyChanged(nameof(CanBack));
        OnPropertyChanged(nameof(CanApply));
    }

    internal async Task LoadPublicationWindowAsync()
    {
        try
        {
            var window = await client.GetAsync<BatchEditPublicationWindow>("/api/v4/publication-window");
            FirstDay = DateTime.ParseExact(window.MinDate, "yyyy-MM-dd", CultureInfo.InvariantCulture);
            LastDay = DateTime.ParseExact(window.MaxDate, "yyyy-MM-dd", CultureInfo.InvariantCulture);
            datesLoaded = true;
        }
        catch (Exception error) when (IsTransportError(error) || error is FormatException)
        {
            if (Scheduled)
                Message = "暂时无法读取抖音可预约日期，请稍后重试。";
        }
    }

    internal async Task LoadSheetAsync(string path, string name)
    {
        if (Changing || !Editing)
            return;
        Changing = true;
        Message = "";
        try
        {
            var parsed = await client.ReadBatchSheetAsync(path, name);
            BatchEditSheetChoice[] choices = [new(null, "跳过此行"), .. Works.Select(row => new BatchEditSheetChoice(row.Work.Id, row.Label))];
            var byId = choices.Skip(1).ToDictionary(choice => choice.Id!, StringComparer.Ordinal);
            var aliases = Works.SelectMany(row => (row.Work.SourcePaths ?? []).Append(row.Work.Id)
                .Where(alias => !string.IsNullOrWhiteSpace(alias)).Select(alias => (Alias: NormalizePath(alias), row.Work.Id)))
                .ToLookup(item => item.Alias, item => item.Id, StringComparer.OrdinalIgnoreCase);
            SheetRows = parsed.Rows.Select(item =>
            {
                var found = aliases[NormalizePath(item.Source)].Distinct(StringComparer.Ordinal).Take(2).ToArray();
                var selected = found.Length == 1 ? byId[found[0]] : choices[0];
                return new BatchEditMappedRow(item, choices, selected);
            }).ToArray();
        }
        catch (Exception error) when (IsTransportError(error))
        {
            Message = Explain(error, "无法读取表格，请核对文件后重试。");
        }
        finally
        {
            Changing = false;
        }
    }

    private static string NormalizePath(string value)
    {
        string normalized = value.Replace('\\', '/').TrimEnd('/');
        return normalized.StartsWith("./", StringComparison.Ordinal) ? normalized[2..] : normalized;
    }

    private Dictionary<string, BatchEditOperation> Operations()
    {
        var result = new Dictionary<string, BatchEditOperation>(StringComparer.Ordinal);
        if (BodyMode != 0)
            result["body"] = new(BodyMode == 2 ? "clear" : "set", Body);
        if (TagsMode != 0)
            result["tags"] = new(TagsMode switch { 2 => "clear", 3 => "append", 4 => "remove", _ => "set" }, Tags);
        if (MusicMode != 0)
            result["music_category"] = new(MusicMode == 2 ? "clear" : "set", MusicCategory);
        if (DateMode == 1)
            result["publication"] = new("set", new PublicationIntent("immediate", null));
        if (Scheduled)
        {
            if (SelectedDay is not { } day || FirstDay is null || LastDay is null || day < FirstDay || day > LastDay)
                throw new InvalidOperationException("请在可预约范围内选择公开日期。");
            result["publication"] = new("set", new PublicationIntent("platform_scheduled", day.ToString("yyyy-MM-dd", CultureInfo.InvariantCulture)));
        }
        return result;
    }

    private List<BatchEditTarget> Targets(bool anyCommonFields)
    {
        if (TitleMode == 1)
            return SheetRows.Where(row => row.SelectedChoice.Id is not null).GroupBy(row => row.SelectedChoice.Id!, StringComparer.Ordinal)
                .Select(group =>
                {
                    var work = works[group.Key];
                    var row = group.First().Item;
                    var edits = new Dictionary<string, object>();
                    if (row.Title is not null) edits["title"] = row.Title;
                    if (row.Body is not null) edits["body"] = row.Body;
                    if (row.Tags is not null) edits["tags"] = row.Tags;
                    if (row.MusicCategory is not null) edits["music_category"] = row.MusicCategory;
                    return new BatchEditTarget(work.Id, work.Revision, edits);
                }).ToList();
        if (TitleMode == 2)
        {
            if (!UseCandidates && Template.Contains("{账号}", StringComparison.Ordinal))
                throw new InvalidOperationException("请在安排发布时选择账号，标题模板不用账号占位符。");
            var choices = Candidates.Split('\n', StringSplitOptions.TrimEntries | StringSplitOptions.RemoveEmptyEntries);
            if (UseCandidates && choices.Length == 0)
                throw new InvalidOperationException("请填写候选标题。");
            if (!UseCandidates && string.IsNullOrWhiteSpace(Template))
                throw new InvalidOperationException("请填写标题模板。");
            return Works.Select((row, index) =>
            {
                var work = row.Work;
                string title;
                if (UseCandidates)
                {
                    if (!candidateTitles.TryGetValue(work.Id, out title!))
                        candidateTitles[work.Id] = title = choices[Random.Shared.Next(choices.Length)];
                }
                else
                {
                    title = TemplateTokens.Replace(Template, match => match.Groups[1].Value switch
                    {
                        "原标题" => work.Title ?? "",
                        "序号" => (Math.Clamp(decimal.Truncate(Sequence), 0, 1000000) + index).ToString(CultureInfo.InvariantCulture),
                        _ => work.CategoryPath is { Length: > 0 } path ? path[^1] : "未分类"
                    });
                }
                return new BatchEditTarget(work.Id, work.Revision, new Dictionary<string, object> { ["title"] = title });
            }).ToList();
        }
        return Works.Where(row => anyCommonFields || row.Changed).Select(row => new BatchEditTarget(row.Work.Id, row.Work.Revision,
            row.Changed ? new Dictionary<string, object> { ["title"] = row.Title } : new Dictionary<string, object>())).ToList();
    }

    [RelayCommand]
    private async Task PreviewAsync()
    {
        if (!Editing || Changing)
            return;
        Changing = true;
        Message = "";
        try
        {
            if (Scheduled && !datesLoaded)
                await LoadPublicationWindowAsync();
            var operations = Operations();
            var targets = Targets(operations.Count > 0);
            if (targets.Count == 0)
                throw new InvalidOperationException(TitleMode == 1 ? "请为表格行选择对应作品。" : "请先填写要修改的内容。");
            var previews = new List<(BatchEditPreview, string)>();
            foreach (var chunk in targets.Chunk(500))
            {
                var payload = new Dictionary<string, object> { ["items"] = chunk, ["operations"] = operations };
                if (TitleMode == 1)
                {
                    var ids = chunk.Select(item => item.Id).ToHashSet(StringComparer.Ordinal);
                    payload["sheet_rows"] = SheetRows.Where(row => row.SelectedChoice.Id is { } id
                            ? ids.Contains(id) : previews.Count == 0)
                        .Select(row => new BatchEditSheetSelection(row.Item.RowNumber, row.Item.Source,
                            row.SelectedChoice.Id, row.Item.Error ?? "")).ToArray();
                }
                var preview = await client.WriteAsync<BatchEditPreview>(HttpMethod.Post, "/api/v2/works/batch-preview", payload);
                previews.Add((preview, Guid.NewGuid().ToString("N")));
            }
            frozen = previews.ToArray();
            var checks = frozen.SelectMany(batch => batch.Preview.Items).ToArray();
            Displayed = [.. checks.Select(PreviewRow), .. frozen.SelectMany(batch => Unmapped(batch.Preview.SheetRows))];
            CurrentDisplay = Displayed.FirstOrDefault();
            Message = $"可保存 {checks.Count(item => item.Ok)} 条，需处理 {checks.Count(item => !item.Ok)} 条。";
            Stage = 1;
        }
        catch (Exception error) when (IsTransportError(error))
        {
            Message = Explain(error, "暂未收到预览结果，请重试。");
        }
        finally
        {
            Changing = false;
        }
    }

    [RelayCommand]
    private async Task ApplyAsync()
    {
        if (!CanApply)
            return;
        Changing = true;
        Message = "";
        try
        {
            var batches = new List<BatchEditApplied>();
            foreach (var (preview, key) in frozen)
                batches.Add(await client.WriteAsync<BatchEditApplied>(HttpMethod.Post, "/api/v2/works/batch-apply",
                    new { preview.PreviewId, IdempotencyKey = key }));
            Displayed = [.. batches.SelectMany(batch => batch.Items.Select(item =>
                new BatchEditDisplay(Label(item.Id), item.Ok ? "已保存" : "未保存", item.Error ?? ""))),
                .. batches.SelectMany(batch => Unmapped(batch.SheetRows))];
            CurrentDisplay = Displayed.FirstOrDefault();
            Message = $"已保存 {batches.Sum(batch => batch.Succeeded)} 条，未保存 {batches.Sum(batch => batch.Failed)} 条。";
            ApplyUnknown = false;
            Stage = 2;
        }
        catch (Exception error) when (IsTransportError(error))
        {
            ApplyUnknown = true;
            Message = Explain(error, "暂未收到保存结果，请使用同一次预览核对并重试。");
        }
        finally
        {
            Changing = false;
        }
    }

    [RelayCommand]
    private void Back()
    {
        if (!CanBack)
            return;
        Stage = 0;
        frozen = [];
        Message = "";
    }

    [RelayCommand]
    private void Dismiss()
    {
        if (!Changing)
            Close?.Invoke(Finished || ApplyUnknown);
    }

    private BatchEditDisplay PreviewRow(BatchEditItem item) => new(Label(item.Id), item.Ok ? "可保存" : "未通过校验",
        item.Ok ? string.Join("\n\n", Differences(item.Before, item.After)) : item.Error ?? "");

    private static IEnumerable<string> Differences(BatchEditValues? before, BatchEditValues? after)
    {
        if (before is null || after is null)
            yield break;
        static string Display(string? value) => string.IsNullOrEmpty(value) ? "（空）" : value;
        static string ShownDate(PublicationIntent? intent) =>
            intent?.Mode == "platform_scheduled" ? $"抖音定时 {intent.ScheduledLabel}" : "立即发布";
        (string Field, string? Before, string? After)[] values =
        [
            ("标题", before.Title, after.Title), ("正文", before.Body, after.Body),
            ("话题", string.Join(" ", before.Tags ?? []), string.Join(" ", after.Tags ?? [])),
            ("音乐分类", before.MusicCategory, after.MusicCategory),
            ("公开日期", ShownDate(before.Publication), ShownDate(after.Publication))
        ];
        foreach (var (field, oldValue, newValue) in values)
            if (!string.Equals(oldValue, newValue, StringComparison.Ordinal))
                yield return $"{field}\n原内容  {Display(oldValue)}\n新内容  {Display(newValue)}";
    }

    private static IEnumerable<BatchEditDisplay> Unmapped(BatchEditSheetResult[]? rows) =>
        (rows ?? []).Where(row => row.Id is null).Select(row =>
            new BatchEditDisplay($"{row.RowNumber} · {row.Source}", "表格行已跳过", row.Error ?? "未选择对应作品"));

    private string Label(string id) => works.GetValueOrDefault(id)?.Label ?? id;
    internal static bool IsTransportError(Exception error) => error is HttpRequestException or JsonException
        or OperationCanceledException or InvalidOperationException or IOException or UnauthorizedAccessException;
    private static string Explain(Exception error, string fallback) => error is InvalidOperationException ? error.Message : fallback;
}

internal sealed partial class WorkspaceClient
{
    internal async Task<BatchEditSheet> ReadBatchSheetAsync(string path, string name)
    {
        if (!Path.IsPathFullyQualified(path) || !new[] { ".csv", ".xlsx" }.Contains(Path.GetExtension(name), StringComparer.OrdinalIgnoreCase))
            throw new InvalidOperationException("请选择本机 CSV 或 XLSX 文件。");
        if (new FileInfo(path).Length is <= 0 or > 8 * 1024 * 1024)
            throw new InvalidOperationException("请选择 8 MB 以内的非空表格。");
        using var request = new HttpRequestMessage(HttpMethod.Post, "/api/v2/title-mappings");
        request.Headers.Add("X-Workspace-Token", await GetWorkspaceTokenAsync());
        using var form = new MultipartFormDataContent();
        request.Content = form;
        var part = new StreamContent(File.OpenRead(path));
        form.Add(part);
        part.Headers.ContentDisposition = new ContentDispositionHeaderValue("form-data") { Name = "files", FileNameStar = name };
        using var deadline = RequestDeadline(default);
        using var response = await http.SendAsync(request, deadline.Token);
        if (response.StatusCode == System.Net.HttpStatusCode.Forbidden)
            workspaceToken = null;
        return await ReadAsync<BatchEditSheet>(response, deadline.Token);
    }
}
