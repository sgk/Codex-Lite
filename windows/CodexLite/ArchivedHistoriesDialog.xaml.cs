using System.Windows;
using System.Windows.Controls;
using CodexLite.Models;
using CodexLite.Services;
using MessageBox = System.Windows.MessageBox;

namespace CodexLite;

public partial class ArchivedHistoriesDialog : Window
{
    private readonly DaemonClient _client;
    private readonly ProjectDto _project;
    private bool _busy;

    public ArchivedHistoriesDialog(DaemonClient client, ProjectDto project)
    {
        _client = client;
        _project = project;
        InitializeComponent();
        Title = $"{Title} — {project.Name}";
    }

    private async void Window_Loaded(object sender, RoutedEventArgs e) => await RefreshAsync();
    private async void Refresh_Click(object sender, RoutedEventArgs e) => await RefreshAsync();

    private async Task RefreshAsync()
    {
        SetBusy(true);
        StatusLabel.Text = "読み込み中…";
        try
        {
            var rows = await _client.ListArchivedHistoriesAsync(_project.Id) ?? [];
            HistoriesGrid.ItemsSource = rows.Select(row => new HistoryRow(row)).ToList();
            StatusLabel.Text = rows.Count == 0 ? "アーカイブ済みの履歴はありません。" : $"履歴ファイルのサイズ順で {rows.Count:N0} 件";
        }
        catch (Exception ex)
        {
            HistoriesGrid.ItemsSource = null;
            StatusLabel.Text = $"一覧の取得に失敗しました。{ex.Message}";
        }
        finally
        {
            SetBusy(false);
        }
    }

    private async void Delete_Click(object sender, RoutedEventArgs e)
    {
        if (_busy || HistoriesGrid.SelectedItem is not HistoryRow row)
            return;

        if (MessageBox.Show(this, $"「{row.Title}」（{row.Size}）の履歴ファイルと、このアーカイブに紐づく設定を完全に削除します。よろしいですか？",
                "アーカイブ済み履歴の削除", MessageBoxButton.YesNo, MessageBoxImage.Warning, MessageBoxResult.No) != MessageBoxResult.Yes)
        {
            return;
        }

        SetBusy(true);
        StatusLabel.Text = "削除中…";
        try
        {
            await _client.DeleteArchivedHistoryAsync(_project.Id, row.Id);
            await RefreshAsync();
        }
        catch (Exception ex)
        {
            StatusLabel.Text = $"削除に失敗しました。{ex.Message}";
        }
        finally
        {
            SetBusy(false);
        }
    }

    private void Histories_SelectionChanged(object sender, SelectionChangedEventArgs e)
    {
        if (DeleteButton is not null && HistoriesGrid is not null)
            DeleteButton.IsEnabled = !_busy && HistoriesGrid.SelectedItem is HistoryRow;
    }

    private void SetBusy(bool busy)
    {
        _busy = busy;
        RefreshButton.IsEnabled = !busy;
        DeleteButton.IsEnabled = !busy && HistoriesGrid.SelectedItem is HistoryRow;
    }

    private sealed class HistoryRow(ArchivedHistoryDto source)
    {
        public string Id => source.Id;
        public string Title => source.Title;
        public long Bytes => source.TotalBytes;
        public string Size => source.Files.Count == 0 ? "なし" : MainWindow.FormatHistoryBytes(Bytes);
        public string Files => MainWindow.FormatHistoryFiles(source.Files);
        public string ArchivedAt => DateTimeOffset.TryParse(source.ArchivedAt, out var time)
            ? time.ToLocalTime().ToString("yyyy-MM-dd HH:mm")
            : "—";
    }
}
