using Avalonia.Controls;
using Avalonia.Interactivity;

namespace Xuzuo.Desktop;

internal sealed record BatchActionReportRow(string Item, string Account, string Outcome, string Reason);

internal sealed record BatchActionReport(string Title, string Summary, BatchActionReportRow[] Rows);

public sealed partial class BatchActionReportWindow : Window
{
    public BatchActionReportWindow() => InitializeComponent();

    internal BatchActionReportWindow(BatchActionReport report) : this() => DataContext = report;

    private void CloseReport(object? sender, RoutedEventArgs args) => Close();
}
