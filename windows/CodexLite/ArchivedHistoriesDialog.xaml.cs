using System.Collections.ObjectModel;
using System.ComponentModel;
using System.Windows;
using System.Windows.Controls;
using System.Windows.Threading;
using CodexLite.Models;
using CodexLite.Services;
using MessageBox = System.Windows.MessageBox;

namespace CodexLite;

public partial class ArchivedHistoriesDialog : Window
{
    private readonly DaemonClient _client;
    private readonly ProjectDto _project;
    private readonly ObservableCollection<HistoryRow> _rows = new();
    private bool _busy;
    private bool _deleting;
    private bool _restoring;
    private bool _stopDeletionRequested;

    public bool RestoredAny { get; private set; }

    public ArchivedHistoriesDialog(DaemonClient client, ProjectDto project)
    {
        _client = client;
        _project = project;
        InitializeComponent();
        HistoriesGrid.ItemsSource = _rows;
        Title = $"{Title} — {project.Name}";
    }

    private async void Window_Loaded(object sender, RoutedEventArgs e) => await RefreshAsync();
    private async void Refresh_Click(object sender, RoutedEventArgs e) => await RefreshAsync();
    private void Window_Closing(object? sender, CancelEventArgs e) => e.Cancel = _deleting || _restoring;

    private async Task RefreshAsync()
    {
        if (_busy)
            return;

        SetBusy(true);
        StatusLabel.Text = "読み込み中…";
        try
        {
            var rows = await _client.ListArchivedHistoriesAsync(_project.Id) ?? [];
            _rows.Clear();
            foreach (var row in rows)
                _rows.Add(new HistoryRow(row));
            StatusLabel.Text = rows.Count == 0 ? "アーカイブ済みの履歴はありません。" : $"履歴ファイルのサイズ順で {rows.Count:N0} 件";
        }
        catch (Exception ex)
        {
            StatusLabel.Text = $"一覧の取得に失敗しました。{ex.Message}";
        }
        finally
        {
            SetBusy(false);
        }
    }

    private async void Delete_Click(object sender, RoutedEventArgs e)
    {
        var selected = HistoriesGrid.SelectedItems.Cast<HistoryRow>().ToArray();
        if (_busy || selected.Length == 0)
            return;

        var totalSize = MainWindow.FormatHistoryBytes(selected.Sum(row => row.Bytes));
        var target = selected.Length == 1 ? $"「{selected[0].Title}」" : $"選択した {selected.Length:N0} 件";
        if (MessageBox.Show(this, $"{target}（選択分 {totalSize}）と、紐づくサブエージェントの履歴・設定を完全に削除します。よろしいですか？",
                "アーカイブ済み履歴の削除", MessageBoxButton.YesNo, MessageBoxImage.Warning, MessageBoxResult.No) != MessageBoxResult.Yes)
        {
            return;
        }

        _deleting = true;
        _stopDeletionRequested = false;
        SetBusy(true);
        StopDeletionButton.Visibility = selected.Length > 1 ? Visibility.Visible : Visibility.Collapsed;
        DeleteProgressBar.Maximum = selected.Length;
        DeleteProgressBar.Value = 0;
        DeleteProgressBar.Visibility = Visibility.Visible;
        var deleted = 0;
        try
        {
            foreach (var row in selected)
            {
                if (_stopDeletionRequested)
                    break;
                if (!_rows.Contains(row))
                {
                    DeleteProgressBar.Value = ++deleted;
                    continue;
                }

                StopDeletionButton.IsEnabled = deleted + 1 < selected.Length;
                StatusLabel.Text = $"削除中 {deleted:N0} / {selected.Length:N0} 件完了 — {row.Title}";
                try
                {
                    var result = await _client.DeleteArchivedHistoryAsync(_project.Id, row.Id);
                    if (result?.DeletedChildIds is { Count: > 0 } childIds)
                    {
                        foreach (var child in _rows.Where(candidate => childIds.Contains(candidate.Id)).ToArray())
                            _rows.Remove(child);
                    }
                }
                catch (Exception ex)
                {
                    StatusLabel.Text = $"{deleted:N0} / {selected.Length:N0} 件完了。「{row.Title}」で削除を停止しました。{ex.Message}";
                    return;
                }
                DeleteProgressBar.Value = ++deleted;
                _rows.Remove(row);
                if (deleted < selected.Length)
                    await System.Windows.Threading.Dispatcher.Yield(DispatcherPriority.Background);
            }
            StatusLabel.Text = _stopDeletionRequested
                ? $"残りの削除を中止しました。{deleted:N0} 件を削除し、残り {selected.Length - deleted:N0} 件を保持しました。"
                : $"{deleted:N0} 件の履歴を削除しました。";
        }
        finally
        {
            _deleting = false;
            StopDeletionButton.IsEnabled = false;
            StopDeletionButton.Visibility = Visibility.Collapsed;
            DeleteProgressBar.Visibility = Visibility.Collapsed;
            SetBusy(false);
        }
    }

    private async void Restore_Click(object sender, RoutedEventArgs e)
    {
        var selected = HistoriesGrid.SelectedItems.Cast<HistoryRow>().ToArray();
        if (_busy || selected.Length == 0)
            return;

        _restoring = true;
        SetBusy(true);
        var restored = 0;
        try
        {
            foreach (var row in selected)
            {
                StatusLabel.Text = $"復元中 {restored:N0} / {selected.Length:N0} 件完了 — {row.Title}";
                try
                {
                    await _client.RestoreArchivedHistoryAsync(_project.Id, row.Id);
                }
                catch (Exception ex)
                {
                    StatusLabel.Text = $"{restored:N0} / {selected.Length:N0} 件完了。「{row.Title}」を戻せませんでした。{ex.Message}";
                    return;
                }
                RestoredAny = true;
                restored++;
                _rows.Remove(row);
            }
            StatusLabel.Text = $"{restored:N0} 件のチャットをプロジェクトツリーに戻しました。";
        }
        finally
        {
            _restoring = false;
            SetBusy(false);
        }
    }

    private void StopDeletion_Click(object sender, RoutedEventArgs e)
    {
        if (!_deleting || !StopDeletionButton.IsEnabled)
            return;

        _stopDeletionRequested = true;
        StopDeletionButton.IsEnabled = false;
        StatusLabel.Text = $"中止を受け付けました。{DeleteProgressBar.Value:N0} / {DeleteProgressBar.Maximum:N0} 件完了。処理中の結果を待っています…";
    }

    private void Histories_SelectionChanged(object sender, SelectionChangedEventArgs e)
    {
        if (DeleteButton is not null && RestoreButton is not null && HistoriesGrid is not null)
            UpdateSelectionButtons();
    }

    private void SetBusy(bool busy)
    {
        _busy = busy;
        HistoriesGrid.IsEnabled = !busy;
        RefreshButton.IsEnabled = !busy;
        CloseButton.IsEnabled = !_deleting && !_restoring;
        RestoreButton.Visibility = _deleting ? Visibility.Collapsed : Visibility.Visible;
        UpdateSelectionButtons();
    }

    private void UpdateSelectionButtons()
    {
        var count = HistoriesGrid.SelectedItems.Count;
        DeleteButton.IsEnabled = !_busy && count > 0;
        RestoreButton.IsEnabled = !_busy && count > 0;
        DeleteButton.Content = count > 0 ? $"選択した {count:N0} 件を完全に削除…" : "選択した履歴を完全に削除…";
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
