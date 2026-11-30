using Avalonia.Controls;

namespace Xuzuo.Desktop;

internal static class WindowFeedback
{
    internal static void GuardClose(Window window, Func<bool> busy, Action<string> show)
    {
        window.Closing += (_, args) =>
        {
            if (args.CloseReason is not (WindowCloseReason.ApplicationShutdown or WindowCloseReason.OSShutdown) && busy())
            {
                args.Cancel = true;
                show("操作正在进行，请等待结果后再关闭窗口。");
            }
        };
    }
}
