using System.Windows;
using CodexLite.Models;
using ConfirmMessageBox = System.Windows.MessageBox;

namespace CodexLite;

public partial class MainWindow
{
    private enum HandoffPhase { Stopping, Preparing, Ready, Confirming, Cancelling, Failed }

    private sealed class HandoffFlow(string projectId, string chatId)
    {
        public string ProjectId { get; } = projectId;
        public string ChatId { get; } = chatId;
        public HandoffPhase Phase { get; set; } = HandoffPhase.Stopping;
        public string? RunId { get; set; }
        public string? Error { get; set; }
    }

    private readonly Dictionary<string, HandoffFlow> _handoffsByChat = new();
    private long _historySizeRefresh;

    private HandoffFlow? SelectedHandoff() =>
        _selectedChat is { } chat ? _handoffsByChat.GetValueOrDefault(chat.Id) : null;

    private bool CanPrepareHandoff() =>
        _isDaemonHttpReady && !_isClosing && !_isPreparingSend
        && _selectedChat is { CanContinue: true } chat
        && FindChatItem(chat.Id)?.IsArchiving != true
        && !_cancellingRunChatIds.Contains(chat.Id)
        && !_queuedComposerSubmissions.Any(item => item.ChatId == chat.Id && item.State != "failed")
        && SelectedHandoff() is null;

    private void UpdateHandoffControls()
    {
        if (PrepareHandoffButton is null || HandoffPanel is null)
            return;

        var flow = SelectedHandoff();
        PrepareHandoffButton.IsEnabled = CanPrepareHandoff();
        ChatComposerPanel.Visibility = flow is null ? Visibility.Visible : Visibility.Collapsed;
        HandoffPanel.Visibility = flow is null ? Visibility.Collapsed : Visibility.Visible;
        if (flow is null)
        {
            ComposerQueueList.ClearValue(VisibilityProperty);
            return;
        }

        ComposerQueueList.Visibility = Visibility.Collapsed;
        HandoffStatusText.Text = flow.Phase switch
        {
            HandoffPhase.Stopping => "チャットの実行を確認し、停止を待っています…",
            HandoffPhase.Preparing => "引き継ぎ用の要約を作成中…",
            HandoffPhase.Ready => "会話に表示された要約を確認し、いまの履歴の扱いを選んでください。",
            HandoffPhase.Confirming => "新しい履歴に引き継ぎ中…",
            HandoffPhase.Cancelling => "要約の作成を停止中…",
            _ => flow.Error
        };
        var canConfirm = flow.Phase == HandoffPhase.Ready && _isDaemonHttpReady && !IsChatRunning(flow.ChatId);
        HandoffArchiveButton.IsEnabled = canConfirm;
        HandoffDeleteButton.IsEnabled = canConfirm;
        HandoffCancelButton.IsEnabled = flow.Phase is not (HandoffPhase.Confirming or HandoffPhase.Cancelling);
    }

    private async void StartHandoffPreview_Click(object sender, RoutedEventArgs e)
    {
        if (!CanPrepareHandoff() || _selectedProject is not { } project || _selectedChat is not { } chat)
            return;

        var flow = new HandoffFlow(project.Id, chat.Id);
        _handoffsByChat.Add(chat.Id, flow);
        ConversationTab.IsSelected = true;
        UpdateCommandButtonState();
        ScrollMessagesToEnd();
        HandoffCancelButton.Focus();
        try
        {
            await StopCurrentRunForHandoffAsync(flow);
            if (_isClosing || !IsCurrentHandoff(flow))
                return;

            flow.Phase = HandoffPhase.Preparing;
            UpdateCommandButtonState();
            var accepted = await _client.StartHandoffPreviewAsync(project.Id, chat.Id, Guid.NewGuid().ToString("N"))
                ?? throw new InvalidOperationException("要約作成の受付結果を取得できませんでした。");
            flow.RunId = accepted.RunId;
            if (flow.Phase == HandoffPhase.Cancelling)
                await StopHandoffPreviewAsync(flow);
            else
                await ObserveHandoffRunAsync(flow, accepted.RunId);
        }
        catch (Exception ex)
        {
            if (flow.Phase == HandoffPhase.Cancelling)
                FinishHandoff(flow);
            else if (flow.Phase == HandoffPhase.Stopping)
                FailHandoff(flow, $"チャットの停止を確認できませんでした。{ShortError(ex)}");
            else
                FailHandoff(flow, $"引き継ぎ要約を作成できませんでした。{ShortError(ex)}");
        }
    }

    private async Task StopCurrentRunForHandoffAsync(HandoffFlow flow)
    {
        using var timeout = new CancellationTokenSource(TimeSpan.FromSeconds(35));
        var runs = await _client.ListActiveRunsAsync(flow.ProjectId, flow.ChatId, timeout.Token);
        var active = runs.SingleOrDefault(run => run.ChatId == flow.ChatId && run.Status is ("queued" or "running"));
        if (active is null || !IsCurrentHandoff(flow) || _isClosing)
            return;

        var stopped = await _client.CancelRunAsync(active.Id, timeout.Token);
        while (stopped?.Status is "queued" or "running")
        {
            if (!IsCurrentHandoff(flow) || _isClosing)
                return;

            // A queued run can acknowledge the stop request before it stops.
            await Task.Delay(250, timeout.Token);
            stopped = await _client.GetRunAsync(active.Id, timeout.Token);
        }
        if (stopped?.Status is not ("cancelled" or "succeeded" or "failed"))
            throw new InvalidOperationException("実行の終了状態を取得できませんでした。");
    }

    private async void HandoffArchive_Click(object sender, RoutedEventArgs e) => await ConfirmHandoffAsync("archive");
    private async void HandoffDelete_Click(object sender, RoutedEventArgs e) => await ConfirmHandoffAsync("delete");

    private async Task ConfirmHandoffAsync(string action)
    {
        if (SelectedHandoff() is not { Phase: HandoffPhase.Ready, RunId: { } previewRunId } flow
            || IsChatRunning(flow.ChatId))
            return;

        if (action == "delete" && ConfirmMessageBox.Show(this, "引き継ぎが完了すると、いまの履歴を完全に削除します。よろしいですか？",
                "引き継ぎの確認", MessageBoxButton.YesNo, MessageBoxImage.Warning, MessageBoxResult.No) != MessageBoxResult.Yes)
            return;

        flow.Phase = HandoffPhase.Confirming;
        flow.RunId = null;
        UpdateCommandButtonState();
        try
        {
            var accepted = await _client.ConfirmHandoffAsync(flow.ProjectId, flow.ChatId, previewRunId, action, Guid.NewGuid().ToString("N"))
                ?? throw new InvalidOperationException("引き継ぎの受付結果を取得できませんでした。");
            flow.RunId = accepted.RunId;
            await ObserveHandoffRunAsync(flow, accepted.RunId);
        }
        catch (Exception ex)
        {
            FailHandoff(flow, $"引き継ぎを開始できませんでした。{ShortError(ex)}");
        }
    }

    private async void HandoffCancel_Click(object sender, RoutedEventArgs e)
    {
        if (SelectedHandoff() is not { } flow)
            return;

        if (flow.Phase is HandoffPhase.Stopping or HandoffPhase.Ready or HandoffPhase.Failed)
            FinishHandoff(flow, focusComposer: true);
        else if (flow.Phase == HandoffPhase.Preparing)
        {
            flow.Phase = HandoffPhase.Cancelling;
            UpdateCommandButtonState();
            if (flow.RunId is not null)
                await StopHandoffPreviewAsync(flow);
        }
    }

    private async Task StopHandoffPreviewAsync(HandoffFlow flow)
    {
        try
        {
            await _client.CancelRunAsync(flow.RunId!);
        }
        catch (Exception ex)
        {
            StatusText.Text = $"要約作成の停止を確認できませんでした。{ShortError(ex)}";
        }
        finally
        {
            FinishHandoff(flow, focusComposer: true);
        }
    }

    private async Task ObserveHandoffRunAsync(HandoffFlow flow, string runId)
    {
        var run = await _client.GetRunAsync(runId)
            ?? throw new InvalidOperationException("実行状況を取得できませんでした。");
        if (_isClosing || flow.Phase == HandoffPhase.Cancelling || !IsCurrentHandoff(flow))
            return;

        // Reconciliation may already own the SSE connection for this run.
        if (ActiveRunForChat(flow.ChatId)?.RunId == runId)
        {
            if (run.Status is not ("queued" or "running"))
                await CompleteHandoffRunAsync(flow.ChatId, runId, run.Status, run.Error ?? "");
            return;
        }

        var cancellation = new CancellationTokenSource();
        _activeRunsByChat[flow.ChatId] = new ActiveUiRun(runId, flow.ProjectId, flow.ChatId, cancellation);
        UpdateCommandButtonState();
        await TrackRecoveredRunAsync(run with { ProjectId = flow.ProjectId }, 0, cancellation.Token);
        if (flow.RunId == runId && IsCurrentHandoff(flow)
            && (flow.Phase is HandoffPhase.Preparing or HandoffPhase.Confirming)
            && ActiveRunForChat(flow.ChatId)?.RunId != runId)
        {
            FailHandoff(flow, "処理の完了を確認できませんでした。");
        }
    }

    private async Task CompleteHandoffRunAsync(string chatId, string runId, string status, string error)
    {
        if (!_handoffsByChat.TryGetValue(chatId, out var flow) || flow.RunId != runId
            || flow.Phase is not (HandoffPhase.Preparing or HandoffPhase.Confirming))
            return;

        if (status != "succeeded")
        {
            FailHandoff(flow, string.IsNullOrWhiteSpace(error) ? "引き継ぎの処理が完了しませんでした。" : error);
            return;
        }
        if (flow.Phase == HandoffPhase.Confirming)
        {
            FinishHandoff(flow, focusComposer: true);
            return;
        }

        try
        {
            var preview = await _client.GetHandoffPreviewAsync(flow.ProjectId, chatId);
            if (flow.Phase != HandoffPhase.Preparing || !IsCurrentHandoff(flow))
                return;
            if (preview?.RunId != runId)
                throw new InvalidOperationException("会話が更新されました。要約を作り直してください。");
            flow.Phase = HandoffPhase.Ready;
            UpdateCommandButtonState();
        }
        catch (Exception ex)
        {
            if (flow.Phase == HandoffPhase.Preparing)
                FailHandoff(flow, $"要約を取得できませんでした。{ShortError(ex)}");
        }
    }

    private bool IsCurrentHandoff(HandoffFlow flow) =>
        ReferenceEquals(_handoffsByChat.GetValueOrDefault(flow.ChatId), flow);

    private void FailHandoff(HandoffFlow flow, string error)
    {
        if (!IsCurrentHandoff(flow))
            return;

        flow.Phase = HandoffPhase.Failed;
        flow.Error = error;
        UpdateCommandButtonState();
    }

    private void FinishHandoff(HandoffFlow flow, bool focusComposer = false)
    {
        if (!IsCurrentHandoff(flow))
            return;

        var selected = ReferenceEquals(SelectedHandoff(), flow);
        _handoffsByChat.Remove(flow.ChatId);
        UpdateCommandButtonState();
        if (selected && focusComposer && ReferenceEquals(MainTabs.SelectedItem, ConversationTab))
            MessageBox.Focus();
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

    private async void OpenArchivedHistories_Click(object sender, RoutedEventArgs e)
    {
        if (_selectedProject is { } project)
        {
            var dialog = new ArchivedHistoriesDialog(_client, project) { Owner = this };
            dialog.ShowDialog();
            if (dialog.RestoredAny && FindProjectItem(project.Id) is { } item)
                await LoadProjectChatsAsync(item);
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
