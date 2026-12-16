namespace Xuzuo.Desktop;

internal sealed record OnboardingProgress(bool ActiveAccount, bool VerifiedAccount, bool Works, bool Received,
    bool OutstandingQueue, bool CompletedQueue, bool? ChromeInstalled = null)
{
    public string AccountAction => ChromeInstalled == false ? AccountLoginViewModel.MissingChromeHint
        : VerifiedAccount ? "已有账号完成登录核验。可在账号管理核对当前状态。"
        : ActiveAccount ? "已有启用账号。打开账号管理，核验抖音号与登录状态。"
        : "添加账号并扫码登录，确认抖音号后继续。";
    public string LibraryAction => Works ? "作品库已有素材。可在原目录继续整理或导入。"
        : "选择图文、视频或 ZIP，在预览中核对目录、正文和话题。";
    public string QueueAction => OutstandingQueue || CompletedQueue
        ? "到发布队列查看已经安排好的投稿，处理中与已完成分开展示。"
        : Received ? "到发布记录查看已接收的稿件。"
        : "在作品库勾选作品和发布账号，再点「发布作品」。";
    public string ReceiptAction => Received ? "已有平台接收记录。可预览原图、截图并打包导出。"
        : "平台接收后，可在发布记录中查看并导出。";
}

internal sealed record GuideStep(int Number, string Title, string Body, string Action, bool Complete, string Page,
    string Target)
{
    public string Status => Complete ? "已完成" : "待完成";
}
