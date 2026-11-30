namespace Xuzuo.Desktop;

internal enum OnboardingDestination { Works, Processing, Completed, Receipts }

internal sealed record OnboardingProgress(bool ActiveAccount, bool VerifiedAccount, bool Works, bool Received,
    bool OutstandingQueue, bool CompletedQueue, bool? ChromeInstalled = null)
{
    public string AccountAction => ChromeInstalled == false ? AccountLoginViewModel.MissingChromeHint
        : VerifiedAccount ? "已有账号完成登录核验。可在账号管理核对当前状态。"
        : ActiveAccount ? "已有启用账号。打开账号管理，核验抖音号与登录状态。"
        : "添加账号并扫码登录，确认抖音号后继续。";
    public string LibraryAction => Works ? "作品库已有素材。可在原目录继续整理或导入。"
        : "选择图文、视频或 ZIP，在预览中核对目录、正文和话题。";
    public OnboardingDestination PublicationDestination => OutstandingQueue ? OnboardingDestination.Processing
        : Received ? OnboardingDestination.Receipts
        : CompletedQueue ? OnboardingDestination.Completed : OnboardingDestination.Works;
    public string QueueAction => PublicationDestination switch
    {
        OnboardingDestination.Processing => "到发布队列查看尚待处理的投稿。",
        OnboardingDestination.Receipts => "到发布记录查看已接收的稿件。",
        OnboardingDestination.Completed => "到发布队列查看平台已接收的投稿。",
        _ => "在作品库勾选稿件和发布账号。确认后会打开本批队列。"
    };
    public string QueueButton => PublicationDestination switch
    {
        OnboardingDestination.Processing => "查看待处理投稿",
        OnboardingDestination.Receipts => "查看已接收记录",
        OnboardingDestination.Completed => "查看已完成投稿",
        _ => "打开作品库"
    };
    public string ReceiptAction => Received ? "已有平台接收记录。可预览原图、截图并打包导出。"
        : "平台接收后，可在发布记录中查看并导出。";
}
