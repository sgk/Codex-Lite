using System.Windows;
using CodexLite.Models;

namespace CodexLite;

public partial class MainWindow
{
    private long _historySizeRefresh;

    private async void StartHandoffPreview_Click(object sender, RoutedEventArgs e)
    {
        if (GetChatFromMenu(sender) is not { } item)
            return;

        try
        {
            var accepted = await _client.StartHandoffPreviewAsync(item.Project.Id, item.Chat.Id, Guid.NewGuid().ToString("N"));
            StatusText.Text = "引き継ぎ要約を作成中です。完了後、チャットメニューから確認できます。";
            if (accepted is not null)
                await TrackHandoffRunAsync(accepted.RunId, item.Project.Id, item.Chat.Id);
        }
        catch (Exception ex)
        {
            StatusText.Text = $"引き継ぎ要約を作成できませんでした | {ShortError(ex)}";
        }
    }

    private async void ConfirmHandoff_Click(object sender, RoutedEventArgs e)
    {
        if (GetChatFromMenu(sender) is not { } item)
            return;

        try
        {
            var preview = await _client.GetHandoffPreviewAsync(item.Project.Id, item.Chat.Id);
            if (preview is null || _isClosing)
                return;

            var dialog = new HandoffPreviewDialog(item.Chat.Title, preview.Summary) { Owner = this };
            if (dialog.ShowDialog() != true || dialog.HistoryAction is not { } action)
                return;

            var accepted = await _client.ConfirmHandoffAsync(item.Project.Id, item.Chat.Id, preview.RunId, action, Guid.NewGuid().ToString("N"));
            StatusText.Text = "新しい履歴で引き継ぎ指示を実行中です。";
            if (accepted is not null)
                await TrackHandoffRunAsync(accepted.RunId, item.Project.Id, item.Chat.Id);
        }
        catch (Exception ex)
        {
            StatusText.Text = $"引き継ぎを開始できませんでした | {ShortError(ex)}";
        }
    }

    private async Task TrackHandoffRunAsync(string runId, string projectId, string chatId)
    {
        RunDto? run;
        try
        {
            run = await _client.GetRunAsync(runId);
        }
        catch (Exception ex)
        {
            StatusText.Text = $"引き継ぎを受け付けました。実行状況の取得に失敗しました | {ShortError(ex)}";
            return;
        }
        if (run is null || _isClosing || _activeRunsByChat.ContainsKey(chatId))
            return;

        var cancellation = new CancellationTokenSource();
        _activeRunsByChat[chatId] = new ActiveUiRun(runId, projectId, chatId, cancellation);
        UpdateChatRunningIndicator(chatId);
        UpdateCommandButtonState();
        _ = TrackRecoveredRunAsync(run with { ProjectId = projectId }, 0, cancellation.Token);
    }

    private async Task RefreshChatHistorySizeAsync()
    {
        if (DiagnosticsHistorySizeText is null || !ReferenceEquals(MainTabs.SelectedItem, DiagnosticsTab))
            return;

        var request = ++_historySizeRefresh;
        var project = _selectedProject;
        var chat = _selectedChat;
        ArchivedHistoriesButton.IsEnabled = project is not null;
        if (project is null || chat is null)
        {
            DiagnosticsHistorySizeText.Text = "履歴ファイル：チャットを選択";
            return;
        }

        DiagnosticsHistorySizeText.Text = "履歴ファイル：読み込み中…";
        string label;
        try
        {
            var size = await _client.GetChatHistorySizeAsync(project.Id, chat.Id);
            label = size is { Files.Count: > 0 }
                ? $"履歴ファイル：{FormatHistoryBytes(size.TotalBytes)}（{FormatHistoryFiles(size.Files)}）"
                : "履歴ファイル：なし";
        }
        catch (Exception ex)
        {
            label = $"履歴ファイル：取得できませんでした | {ShortError(ex)}";
        }

        if (!_isClosing && request == _historySizeRefresh && _selectedProject?.Id == project.Id
            && _selectedChat?.Id == chat.Id && _selectedChat?.CodexSessionId == chat.CodexSessionId)
        {
            DiagnosticsHistorySizeText.Text = label;
        }
    }

    private void OpenArchivedHistories_Click(object sender, RoutedEventArgs e)
    {
        if (_selectedProject is { } project)
        {
            new ArchivedHistoriesDialog(_client, project) { Owner = this }.ShowDialog();
        }
    }

    internal static string FormatHistoryFiles(IEnumerable<HistoryFileSizeDto> files) =>
        string.Join("、", files.Select(file =>
            $"{(file.Provider == "openai" ? "OpenAI" : file.Provider == "deepseek" ? "DeepSeek" : file.Provider)} {FormatHistoryBytes(file.Bytes)}"));

    internal static string FormatHistoryBytes(long bytes)
    {
        if (bytes >= 1024L * 1024 * 1024)
            return $"{bytes / (1024d * 1024 * 1024):N2} GiB";
        if (bytes >= 1024L * 1024)
            return $"{bytes / (1024d * 1024):N2} MiB";
        if (bytes >= 1024)
            return $"{bytes / 1024d:N2} KiB";
        return $"{bytes:N0} B";
    }
}
