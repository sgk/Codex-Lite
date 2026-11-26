using System.Windows;
using MessageBox = System.Windows.MessageBox;

namespace CodexLite;

public partial class HandoffPreviewDialog : Window
{
    public string? HistoryAction { get; private set; }

    public HandoffPreviewDialog(string title, string summary)
    {
        InitializeComponent();
        DescriptionText.Text = $"「{title}」の新しい履歴の最初に、以下の要約を送ります。オートメーションと実行設定は維持します。";
        SummaryBox.Text = summary;
    }

    private void Archive_Click(object sender, RoutedEventArgs e)
    {
        HistoryAction = "archive";
        DialogResult = true;
    }

    private void Delete_Click(object sender, RoutedEventArgs e)
    {
        if (MessageBox.Show(this, "引き継ぎが完了したら古い履歴を完全に削除します。よろしいですか？",
                Title, MessageBoxButton.YesNo, MessageBoxImage.Warning, MessageBoxResult.No) != MessageBoxResult.Yes)
        {
            return;
        }

        HistoryAction = "delete";
        DialogResult = true;
    }
}
