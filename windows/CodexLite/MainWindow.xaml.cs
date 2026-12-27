using System.Collections.ObjectModel;
using System.ComponentModel;
using System.Diagnostics;
using System.Globalization;
using System.IO;
using System.Text;
using System.Text.Json;
using System.Text.Json.Nodes;
using System.Text.RegularExpressions;
using System.Threading;
using System.Windows;
using System.Windows.Controls;
using System.Windows.Data;
using System.Windows.Input;
using System.Windows.Interop;
using System.Windows.Media;
using System.Windows.Media.Imaging;
using System.Windows.Threading;
using CodexLite.Models;
using CodexLite.Services;
using CodexLite.ViewModels;
using Microsoft.Win32;
using Binding = System.Windows.Data.Binding;
using Button = System.Windows.Controls.Button;
using CheckBox = System.Windows.Controls.CheckBox;
using ComboBox = System.Windows.Controls.ComboBox;
using Color = System.Windows.Media.Color;
using DrawingIcon = System.Drawing.Icon;
using DragDropEffects = System.Windows.DragDropEffects;
using Key = System.Windows.Input.Key;
using ListBox = System.Windows.Controls.ListBox;
using Orientation = System.Windows.Controls.Orientation;
using Point = System.Windows.Point;
using RadioButton = System.Windows.Controls.RadioButton;
using TextBox = System.Windows.Controls.TextBox;

namespace CodexLite;

public partial class MainWindow : Window
{
    private const string StartingResponseText = "送信中...";
    private const string WaitingForResponseText = "応答待ち...";
    private const int InitialMessagePageSize = 20;
    private const int BackgroundMessagePageSize = 200;
    private const int OlderMessagePageSize = 30;
    private const double UnloadedHistoryIndicatorHeight = 64;
    private const string HistorySpacerMessageId = "local-history-spacer";
    private static readonly TimeSpan ExternalProcessingWindow = TimeSpan.FromMinutes(30);
    private static readonly TimeSpan StreamingTextInterval = TimeSpan.FromMilliseconds(120);
    private static readonly TimeSpan ReasoningProgressInterval = TimeSpan.FromMilliseconds(160);
    private const int ReasoningProgressDisplayLimit = 24000;
    private static readonly TimeSpan AutoScrollInterval = TimeSpan.FromMilliseconds(250);
    private static readonly TimeSpan ProjectListLoadTimeout = TimeSpan.FromSeconds(10);
    private static readonly TimeSpan ChatListLoadTimeout = TimeSpan.FromSeconds(10);
    private static readonly TimeSpan InitialMessageLoadTimeout = TimeSpan.FromSeconds(10);
    private static readonly TimeSpan InitialHistoryLayoutSettleDelay = TimeSpan.FromMilliseconds(180);
    private static readonly TimeSpan PreparedSendTransportLifetime = TimeSpan.FromMinutes(14);

    private sealed record ActiveUiRun(string RunId, string ProjectId, string ChatId, CancellationTokenSource Cancellation, string? Provider = null);
    private sealed class RunApprovalInbox
    {
        public long Sequence { get; set; }
        public string? Provider { get; set; }
        public Dictionary<string, PendingApprovalDto> Pending { get; } = new(StringComparer.Ordinal);
        public Dictionary<string, string> Errors { get; } = new(StringComparer.Ordinal);
    }
    private sealed class QueuedComposerSubmission : INotifyPropertyChanged
    {
        public QueuedComposerSubmission(
            string projectId,
            string? chatId,
            string model,
            string? reasoningEffort,
            string content,
            IReadOnlyList<MessageAttachmentDto> attachments)
        {
            ProjectId = projectId;
            ChatId = chatId;
            Model = model;
            ReasoningEffort = reasoningEffort;
            Content = content;
            Attachments = attachments;
        }

        public string ProjectId { get; }
        public string RequestId { get; } = Guid.NewGuid().ToString("N");
        public string? ChatId { get; private set; }
        public string Model { get; }
        public string? ReasoningEffort { get; }
        public string Content { get; }
        public IReadOnlyList<MessageAttachmentDto> Attachments { get; }
        public SubmissionReceiptTracker Receipt { get; } = new();
        public bool NeedsReceiptConfirmation => Receipt.NeedsConfirmation;
        public string State { get; private set; } = "queued";
        public string StateLabel => State switch
        {
            "sending" => "送信中",
            "confirming" => "受付確認中",
            "failed" => NeedsReceiptConfirmation ? "受付未確認" : "送信エラー",
            _ => "送信待ち",
        };
        public string AttachmentLabel => Attachments.Count > 0 ? $"添付 {Attachments.Count}件" : "";
        public string RetryLabel => NeedsReceiptConfirmation ? "受付確認" : "再送";

        public event PropertyChangedEventHandler? PropertyChanged;

        public void AssignChat(string chatId)
        {
            if (string.Equals(ChatId, chatId, StringComparison.Ordinal))
            {
                return;
            }
            ChatId = chatId;
            PropertyChanged?.Invoke(this, new PropertyChangedEventArgs(nameof(ChatId)));
        }

        public void SetState(string state)
        {
            if (string.Equals(State, state, StringComparison.Ordinal))
            {
                return;
            }
            State = state;
            PropertyChanged?.Invoke(this, new PropertyChangedEventArgs(nameof(State)));
            PropertyChanged?.Invoke(this, new PropertyChangedEventArgs(nameof(StateLabel)));
            PropertyChanged?.Invoke(this, new PropertyChangedEventArgs(nameof(RetryLabel)));
        }

    }
    private sealed record RemoteSyncProgress(
        string State,
        string? Phase = null,
        int ProjectsTotal = 0,
        int ProjectsCompleted = 0,
        int ChatsTotal = 0,
        int ChatsCompleted = 0,
        int RecordsTotal = 0,
        int RecordsWritten = 0,
        int RecordsSkipped = 0,
        string? Error = null);
    private bool _remoteTransientWarning;
    private bool _remoteSyncFailed;
    private bool _remoteListenerFailed;
    private sealed record ModelChoice(string Model, string ReasoningEffort, bool IsRecent);
    private const string OpenAiApiPrefix = "openai-api:";
    private const string OpenCodePrefix = "opencode:";
    private const string SelectOpenAiModel = "openai:select";
    private const string SelectDeepSeekModel = "deepseek-";
    private List<ModelChoice> _providerModelChoices = new();
    private bool _openAiApiConfigured;
    private bool _openCodeInstalled;
    private bool _deepSeekConfigured;
    private sealed class ChatHistoryCacheEntry
    {
        public required string ProjectId { get; init; }
        public required string ChatId { get; init; }
        public required ListBox View { get; init; }
        public ObservableCollection<MessageDto> Messages { get; } = new();
        public bool IsLoaded { get; set; }
        public bool HasMoreOlderMessages { get; set; }
        public int TotalCount { get; set; }
        public double VerticalOffset { get; set; }
        public bool WasNearEnd { get; set; } = true;
        public bool PendingScrollUpdate { get; set; }
        public bool ScrollUpdateScheduled { get; set; }
        public double PendingVerticalOffset { get; set; }
        public bool SuppressScrollUpdates { get; set; }
        public Task? LoadTask { get; set; }
        public long LoadSelectionGeneration { get; set; }
    }
    private static readonly TimeSpan BackgroundMessagePollTimeout = TimeSpan.FromSeconds(5);
    private static readonly TimeSpan TerminalMessageSyncTimeout = TimeSpan.FromSeconds(5);
    private static readonly TimeSpan UsageCapacityTimeout = TimeSpan.FromSeconds(25);
    private static readonly TimeSpan SlowUiPhaseThreshold = TimeSpan.FromMilliseconds(250);
    private static readonly TimeSpan UiStallThreshold = TimeSpan.FromSeconds(2);
    private static readonly TimeSpan DaemonHealthCheckInterval = TimeSpan.FromSeconds(10);
    private static readonly TimeSpan AttachmentRetention = TimeSpan.FromDays(7);
    private static readonly TimeSpan FilePreviewRefreshTimeout = TimeSpan.FromSeconds(5);
    private static readonly TimeSpan ComposerDraftSaveDelay = TimeSpan.FromMilliseconds(500);
    private const int ComposerHistoryLimit = 100;
    private const long PerformanceLogMaxBytes = 10L * 1024 * 1024;
    private const int PerformanceLogEventsPerSecond = 20;
    private static readonly TimeSpan PerformanceLogDuplicateWindow = TimeSpan.FromSeconds(2);
    private readonly DaemonClient _client = new();
    private readonly GoogleOAuthClient _googleOAuth = new();
    private readonly RemoteAgentClient _remoteAgent = new();
    private GoogleOAuthSession? _remoteAuthSession;
    private CancellationTokenSource? _remoteAuthRefreshCts;
    private bool _isRemoteAgentConnecting;
    private bool _remoteSyncEnabled;
    private readonly SemaphoreSlim _remoteOperationLock = new(1, 1);
    private CancellationTokenSource _remoteSyncCts = new();
    private bool RemoteSyncRequested => RemoteSyncFeature.IsEnabled && _remoteSyncEnabled && !_isClosing;
    private DateTimeOffset _nextRemoteReconnectAt = DateTimeOffset.MinValue;
    private readonly ObservableCollection<ProjectTreeItem> _projectTree = new();
    private ObservableCollection<MessageDto> _messages = new();
    private readonly ObservableCollection<AutomationDto> _automations = new();
    private readonly ObservableCollection<RunProgressEntry> _runProgress = new();
    private readonly ObservableCollection<FileTreeItem> _files = new();
    private readonly ObservableCollection<MessageAttachmentDto> _pendingAttachments = new();
    private readonly Dictionary<string, StreamingTextState> _streamingText = new();
    private readonly Dictionary<string, ReasoningProgressState> _reasoningProgressByRun = new(StringComparer.Ordinal);
    private readonly Dictionary<string, int> _chatLoadVersions = new();
    private readonly Dictionary<string, ChatHistoryCacheEntry> _chatHistoryCache = new(StringComparer.Ordinal);
    private readonly Dictionary<string, int> _runActivityDepthByChat = new(StringComparer.Ordinal);
    private readonly Dictionary<string, string> _runProgressTextByChat = new(StringComparer.Ordinal);
    private readonly Dictionary<string, IReadOnlyList<string>> _reasoningEffortsByModel = new(StringComparer.Ordinal);
    private readonly List<string> _discoveredModels = new();
    private readonly List<RecentModelReasoningChoiceDto> _recentModelReasoningChoices = new();
    private readonly DispatcherTimer _streamingTextTimer = new(DispatcherPriority.Render) { Interval = StreamingTextInterval };
    private readonly DispatcherTimer _reasoningProgressTimer = new(DispatcherPriority.Render) { Interval = ReasoningProgressInterval };
    private readonly DispatcherTimer _messageRefreshTimer = new() { Interval = TimeSpan.FromSeconds(3) };
    private readonly DispatcherTimer _filePreviewRefreshTimer = new() { Interval = TimeSpan.FromSeconds(2) };
    private readonly DispatcherTimer _uiHeartbeatTimer = new() { Interval = TimeSpan.FromMilliseconds(500) };
    private readonly DispatcherTimer _daemonHealthTimer = new() { Interval = DaemonHealthCheckInterval };
    private readonly DispatcherTimer _sendReadinessTimer = new() { Interval = TimeSpan.FromSeconds(5) };
    private readonly DispatcherTimer _composerDraftSaveTimer = new() { Interval = ComposerDraftSaveDelay };
    private readonly DispatcherTimer _remotePriorityTimer = new() { Interval = TimeSpan.FromMilliseconds(500) };
    private readonly JsonSerializerOptions _json = new(JsonSerializerDefaults.Web) { WriteIndented = true };
    private readonly Stopwatch _performanceClock = Stopwatch.StartNew();
    private readonly object _performanceLogLock = new();
    private readonly Dictionary<string, PerformanceLogRateState> _performanceLogRates = new(StringComparer.Ordinal);
    private long _performanceLogLength;
    private readonly string _uiStatePath = Path.Combine(
        InstallationProfile.WindowsStateDirectory,
        "ui-state.json");
    private readonly string _performanceLogPath = Path.Combine(
        InstallationProfile.WindowsStateDirectory,
        "ui-performance.log");
    private readonly CancellationTokenSource _uiWatchdogCts = new();
    private readonly CancellationTokenSource _remoteRunWatchCts = new();
    private readonly CancellationTokenSource _runStreamShutdownCts = new();
    private readonly HashSet<string> _persistedExpandedProjectIds = new();
    private readonly HashSet<string> _collapsedSubagentParentIds = new(StringComparer.Ordinal);
    private readonly HashSet<(string ProjectId, string ChatId)> _chatsWithUnloadedHistory = new();
    private readonly Dictionary<string, string> _latestMessageVersionsByChat = new(StringComparer.Ordinal);
    private readonly List<string> _persistedProjectOrderIds = new();
    private readonly Dictionary<string, List<string>> _persistedChatOrderIdsByProject = new(StringComparer.Ordinal);
    private readonly Dictionary<string, List<string>> _composerHistoryByChat = new(StringComparer.Ordinal);
    private readonly Dictionary<string, string> _composerDraftsByChat = new(StringComparer.Ordinal);
    private readonly Dictionary<string, string> _newChatComposerDraftsByProject = new(StringComparer.Ordinal);
    private readonly List<QueuedComposerSubmission> _queuedComposerSubmissions = new();
    private readonly ObservableCollection<QueuedComposerSubmission> _visibleComposerSubmissions = new();
    private string _textSizeSetting = "small";
    private string _composerSendKey = ComposerSendKey.CtrlEnter;
    private string _codexHomeMode = DefaultCodexHomeMode();
    private bool _wrapFileText;
    private readonly Dictionary<string, ActiveUiRun> _activeRunsByChat = new(StringComparer.Ordinal);
    private readonly Dictionary<string, RunApprovalInbox> _approvalsByRun = new(StringComparer.Ordinal);
    private readonly HashSet<(string RunId, string RequestId)> _sendingApprovalDecisions = [];
    private readonly Dictionary<string, long> _lastRunEventSequenceByRun = new(StringComparer.Ordinal);
    private readonly HashSet<string> _streamOwners = new(StringComparer.Ordinal);
    private readonly Dictionary<string, string> _eventTimesByRun = new(StringComparer.Ordinal);
    private readonly Dictionary<string, string> _eventTimesByMessage = new(StringComparer.Ordinal);
    private readonly HashSet<string> _cancellingRunChatIds = new(StringComparer.Ordinal);
    private CancellationTokenSource? _usageCapacityCts;
    private DateTimeOffset _nextBackgroundMessagePollAt = DateTimeOffset.MinValue;
    private DateTimeOffset _nextChatTreePollAt = DateTimeOffset.MinValue;
    private UsageWindowDto? _fiveHourUsageWindow;
    private DateTimeOffset? _usageObservedAt;
    private UsageWindowDto? _weeklyUsageWindow;
    private OpenCodeCostWindowsDto? _openCodeCostWindows;
    private CodexCreditsDto? _codexCredits;
    private DeepSeekBalanceDto? _deepSeekBalance;
    private System.Windows.Point? _projectDragStart;
    private ProjectTreeItem? _projectDragItem;
    private ChatTreeItem? _chatDragItem;
    private ProjectDto? _selectedProject;
    private ChatDto? _selectedChat;
    private string _currentFilePath = "";
    private string _currentFilePreviewRevision = "";
    private string _currentDirectoryPath = "";
    private string _fileTreeRootPath = "";
    private string? _fileTreeRootRevision;
    private string? _fileTreeProjectId;
    private int _fileTreeGeneration;
    private bool _isRefreshingFileTree;
    private string _wslDistroName = "";
    private string _wslHomePath = "";
    private DateTimeOffset _lastMessageAutoScrollAt = DateTimeOffset.MinValue;
    private double _savedMessageVerticalOffset;
    private long _lastUiHeartbeatMs;
    private long _lastUiStallLogMs;
    private string _currentUiPhase = "startup";
    private bool _isClosing;
    private bool _isShutdownInProgress;
    private bool _canCloseWindow;
    private bool _suppressTreeSelectionChanged;
    private bool _isRefreshingTree;
    private bool _isLoadingMessages => CurrentChatHistoryCache()?.LoadTask is { IsCompleted: false };
    private long? _chatHistoryLoadingGeneration;
    private bool _isLoadingOlderMessages;
    private bool _isPollingMessages;
    private bool _isPollingChatTree;
    private bool _isRefreshingFilePreview;
    private bool _isRestartingDaemon;
    private bool _isRefreshingUsageCapacity;
    private bool _usageRefreshPending;
    private bool _isRefreshingAutomations;
    private bool _isSavingAutomation;
    private bool _isRunningAutomationNow;
    private bool _isLoadingAutomationSelection;
    private bool _isEditingAutomation;
    private AutomationDto? _automationEditorTarget;
    private bool _isComposerTextCompositionActive;
    private bool _isPreparingSend;
    private bool _isCheckingDaemonHealth;
    private bool _isPushingRemotePriority;
    private bool _remotePriorityPending;
    private bool _isReconcilingRuns;
    private bool _isDaemonHttpReady;
    private bool _isSendTransportReady;
    private bool _isPreparingSendTransport;
    private TaskCompletionSource<bool>? _sendTransportPreparationCompletion;
    private string _preparedSendModel = "";
    private DateTimeOffset _sendTransportPreparedAt = DateTimeOffset.MinValue;
    private bool _isApplyingComposerHistory;
    private bool _isApplyingComposerDraft;
    private bool _isProcessingComposerQueue;
    private bool _isLoadingRuntimeSettings;
    private bool _isApplyingRuntimeSetting;
    private string _composerHistoryDraft = "";
    private int? _composerHistoryIndex;
    private string? _composerHistoryContextChatId;
    private string? _activeComposerDraftContext;
    private int _daemonHealthFailureCount;
    private int _busyDepth;
    private int _activityDepth;
    private int _treeLoadingDepth;
    private bool _isLoadingUiState = true;
    private bool _hasCompletedInitialProjectRestore;
    private bool _hasMoreOlderMessages;
    private int _messageTotalCount;
    private string? _persistedSelectedProjectId;
    private string? _persistedSelectedChatId;
    private string? _persistedSelectedTab;
    private readonly Dictionary<string, string> _persistedSelectedTabsByChat = new(StringComparer.Ordinal);
    private AppSettingsDto? _runtimeSettings;
    private long _selectionGeneration;
    private long _messageScrollInteractionVersion;
    private bool _isMessageScrollBarPointerDown;
    private ListBox? _activeMessagesList;

    private ListBox ActiveMessagesList => _activeMessagesList ?? MessagesList;

    public MainWindow()
    {
        InitializeComponent();
        if (InstallationProfile.IsWindowsOnly)
            Title = "Codex Lite — Windows";
        else if (InstallationProfile.IsIsolatedTrial)
            Title = "Codex Lite — Native Trial";
        PreparePerformanceLog();
        InitializeChatRuntimeSettings();
        InitializeAutomationScheduleInputs();
        InitializeCommandButtonIcons();
        UpdateCommandButtonState();
        LoadUiState();
        _client.CodexHomeMode = _codexHomeMode;
        _client.StatusChanged += Client_StatusChanged;
        if (RemoteSyncFeature.IsEnabled)
        {
            _remoteAgent.OutputLineReceived += RemoteAgent_OutputLineReceived;
            _remoteAgent.ErrorLineReceived += RemoteAgent_ErrorLineReceived;
            _remoteAgent.Exited += RemoteAgent_Exited;
        }
        else
        {
            RemoteSyncBorder.Visibility = Visibility.Collapsed;
        }
        UpdateRemoteSyncDisabledDisplay();
        ProjectTree.ItemsSource = _projectTree;
        RegisterComposerImeHandlers(MessageBox);
        RegisterComposerImeHandlers(NewChatMessageBox);
        _streamingTextTimer.Tick += StreamingTextTimer_Tick;
        _reasoningProgressTimer.Tick += ReasoningProgressTimer_Tick;
        _messageRefreshTimer.Tick += MessageRefreshTimer_Tick;
        _filePreviewRefreshTimer.Tick += FilePreviewRefreshTimer_Tick;
        _filePreviewRefreshTimer.Tick += FileTreeRefreshTimer_Tick;
        _daemonHealthTimer.Tick += DaemonHealthTimer_Tick;
        _sendReadinessTimer.Tick += SendReadinessTimer_Tick;
        _composerDraftSaveTimer.Tick += (_, _) =>
        {
            _composerDraftSaveTimer.Stop();
            SaveUiState();
        };
        if (RemoteSyncFeature.IsEnabled)
        {
            _remotePriorityTimer.Tick += RemotePriorityTimer_Tick;
        }
        StartUiWatchdog();
        ProjectTree.AddHandler(TreeViewItem.ExpandedEvent, new RoutedEventHandler(ProjectTreeItem_Expanded));
        ProjectTree.AddHandler(TreeViewItem.CollapsedEvent, new RoutedEventHandler(ProjectTreeItem_Collapsed));
        _activeMessagesList = MessagesList;
        MessagesList.ItemsSource = _messages;
        AutomationsGrid.ItemsSource = _automations;
        UpdateAutomationButtonState();
        FilesTree.ItemsSource = _files;
        FilesTree.AddHandler(TreeViewItem.ExpandedEvent, new RoutedEventHandler(FilesTreeItem_Expanded));
        PendingAttachmentsList.ItemsSource = _pendingAttachments;
        NewChatPendingAttachmentsList.ItemsSource = _pendingAttachments;
        ComposerQueueList.ItemsSource = _visibleComposerSubmissions;
        NewChatComposerQueueList.ItemsSource = _visibleComposerSubmissions;
        CleanupOldAttachmentFiles();
        LocationChanged += (_, _) => SaveUiState();
        SizeChanged += (_, _) => SaveUiState();
        StateChanged += (_, _) => SaveUiState();
        Activated += MainWindow_Activated;
        Closing += MainWindow_Closing;
        _ = InitializeAsync();
    }

    private void Client_StatusChanged(string message)
    {
        _ = Dispatcher.InvokeAsync(() =>
        {
            if (_isClosing)
            {
                return;
            }
            if (_activityDepth > 0)
            {
                SetBusyMessage(message);
            }
            else
            {
                StatusText.Text = message;
            }
        });
    }

    private async void MainWindow_Activated(object? sender, EventArgs e)
    {
        if (_isClosing || _treeLoadingDepth > 0 || _selectedProject is null || _selectedChat is not null)
        {
            return;
        }

        await RefreshUsageCapacityAsync();
    }

    private async void DaemonHealthTimer_Tick(object? sender, EventArgs e)
    {
        if (_isClosing || _isCheckingDaemonHealth)
        {
            return;
        }

        _isCheckingDaemonHealth = true;
        try
        {
            using var timeout = new CancellationTokenSource(TimeSpan.FromSeconds(2));
            if (await _client.ProbeHealthAsync(timeout.Token) is not null)
            {
                _daemonHealthFailureCount = 0;
                if (!_isDaemonHttpReady)
                {
                    _isDaemonHttpReady = true;
                    RefreshSendTransportReadiness();
                    ScheduleRemotePrioritySync();
                }
                _ = TryReconnectRemoteAsync();
                await ReconcileActiveRunsAsync();
                return;
            }

            _isDaemonHttpReady = false;
            InvalidateSendTransportReadiness();
            _daemonHealthFailureCount++;
            if (_daemonHealthFailureCount < 3)
            {
                return;
            }

            var restarted = await _client.EnsureHealthyOrRestartAsync(_wslDistroName);
            _isDaemonHttpReady = true;
            _daemonHealthFailureCount = 0;
            StatusText.Text = "daemon restarted";
            await RefreshProjectsAfterDaemonRestartAsync();
            await RefreshDiagnosticsAsync();
            await ReconcileActiveRunsAsync();
            RefreshSendTransportReadiness();
            ScheduleRemotePrioritySync();
            _ = TryReconnectRemoteAsync();
        }
        catch (Exception ex)
        {
            _daemonHealthFailureCount++;
            StatusText.Text = $"daemon health error | {ShortError(ex)}";
        }
        finally
        {
            _isCheckingDaemonHealth = false;
        }
    }

    private async Task ReconcileActiveRunsAsync()
    {
        if (_isClosing || _isReconcilingRuns || !_isDaemonHttpReady)
        {
            return;
        }

        _isReconcilingRuns = true;
        try
        {
            using var timeout = new CancellationTokenSource(TimeSpan.FromSeconds(8));
            var daemonRuns = (await _client.ListActiveRunsAsync(_selectedProject?.Id, _selectedChat?.Id, timeout.Token))
                .Where(run => run.Status.Equals("running", StringComparison.OrdinalIgnoreCase)
                    || run.Status.Equals("queued", StringComparison.OrdinalIgnoreCase))
                .ToArray();
            var daemonRunIds = daemonRuns.Select(run => run.Id).ToHashSet(StringComparer.Ordinal);

            foreach (var projectRuns in daemonRuns
                .Where(run => !string.IsNullOrWhiteSpace(run.ProjectId) && FindChatItem(run.ChatId) is null)
                .GroupBy(run => run.ProjectId!, StringComparer.Ordinal))
            {
                if (FindProjectItem(projectRuns.Key) is not ProjectTreeItem projectItem)
                {
                    continue;
                }
                var preferredChatId = _selectedProject?.Id == projectRuns.Key && _selectedChat is null
                    ? projectRuns.First().ChatId
                    : null;
                await LoadProjectChatsAsync(projectItem, preferredChatId);
            }

            foreach (var localRun in _activeRunsByChat.Values.ToArray())
            {
                if (daemonRunIds.Contains(localRun.RunId))
                {
                    continue;
                }
                try
                {
                    using var stateTimeout = new CancellationTokenSource(TimeSpan.FromSeconds(2));
                    var terminalRun = await _client.GetRunAsync(localRun.RunId, stateTimeout.Token);
                    if (terminalRun is not null)
                    {
                        WritePerformanceLog(
                            "run-state-terminal-event-pending",
                            $"chatId={LogText(localRun.ChatId)} runId={LogText(localRun.RunId)} status={LogText(terminalRun.Status)} action=keep-stream");
                        continue;
                    }
                }
                catch (Exception ex)
                {
                    WritePerformanceLog(
                        "run-state-lookup-missing",
                        $"chatId={LogText(localRun.ChatId)} runId={LogText(localRun.RunId)} type={LogText(ex.GetType().Name)} message={LogText(ex.Message)}");
                }
                WritePerformanceLog(
                    "run-state-mismatch-ui-only",
                    $"chatId={LogText(localRun.ChatId)} runId={LogText(localRun.RunId)} action=cancel-local-stream");
                _lastRunEventSequenceByRun.Remove(localRun.RunId);
                localRun.Cancellation.Cancel();
                ShowRunProgressForChat(localRun.ChatId, "実行状態を再同期中 | daemonに実行なし");
            }

            foreach (var daemonRun in daemonRuns)
            {
                if (_activeRunsByChat.Values.Any(run => run.RunId == daemonRun.Id))
                {
                    ApplyRunApprovalSnapshot(daemonRun);
                    continue;
                }
                if ((_isPreparingSend && _selectedChat?.Id == daemonRun.ChatId)
                    || _queuedComposerSubmissions.Any(submission =>
                        submission.ChatId == daemonRun.ChatId && submission.State == "sending"))
                {
                    // The sender owns this run until the HTTP response is handled,
                    // even when the user has selected a different chat.
                    continue;
                }
                var projectId = daemonRun.ProjectId;
                if (string.IsNullOrWhiteSpace(projectId))
                {
                    WritePerformanceLog(
                        "run-state-mismatch-daemon-only",
                        $"chatId={LogText(daemonRun.ChatId)} runId={LogText(daemonRun.Id)} action=defer-project-unknown");
                    continue;
                }

                WritePerformanceLog(
                    "run-state-mismatch-daemon-only",
                    $"chatId={LogText(daemonRun.ChatId)} runId={LogText(daemonRun.Id)} action=reconnect-stream");
                var runCts = new CancellationTokenSource();
                _activeRunsByChat[daemonRun.ChatId] = new ActiveUiRun(daemonRun.Id, projectId, daemonRun.ChatId, runCts, daemonRun.Provider);
                ShowRunProgressForChat(daemonRun.ChatId, "途中経過の配信へ再接続中");
                UpdateChatRunningIndicator(daemonRun.ChatId);
                UpdateCommandButtonState();
                var afterSequence = _lastRunEventSequenceByRun.TryGetValue(daemonRun.Id, out var lastSequence)
                    ? lastSequence
                    : 0;
                _ = TrackRecoveredRunAsync(daemonRun, afterSequence, runCts.Token);
            }
        }
        catch (OperationCanceledException)
        {
            WritePerformanceLog("run-state-reconcile-timeout", "timeoutSeconds=8");
        }
        catch (Exception ex)
        {
            WritePerformanceLog(
                "run-state-reconcile-error",
                $"type={LogText(ex.GetType().Name)} message={LogText(ex.Message)}");
        }
        finally
        {
            _isReconcilingRuns = false;
        }
    }

    private async Task TrackRecoveredRunAsync(RunDto run, long afterSequence, CancellationToken cancellationToken)
    {
        if (string.IsNullOrWhiteSpace(run.ProjectId)) return;
        try
        {
            ApplyRunApprovalSnapshot(run);
            await StreamRunAsync(run.Id, run.ProjectId, run.ChatId,
                $"local-assistant-{run.Id}", DateTimeOffset.Now, cancellationToken, afterSequence);
        }
        catch (OperationCanceledException) when (cancellationToken.IsCancellationRequested) { }
        catch (Exception ex)
        {
            WritePerformanceLog("recovered-stream-error", $"runId={LogText(run.Id)} message={LogText(ex.Message)}");
            ShowRunProgressForChat(run.ChatId, $"途中経過の復元エラー | {ShortError(ex)}");
        }
        finally
        {
            if (!_streamOwners.Contains(run.Id)
                && _activeRunsByChat.TryGetValue(run.ChatId, out var active)
                && active.Cancellation.Token == cancellationToken)
            {
                _activeRunsByChat.Remove(run.ChatId);
                _approvalsByRun.Remove(run.Id);
                active.Cancellation.Dispose();
                EndRunActivity(run.ChatId);
                UpdateCommandButtonState();
            }
        }
    }

    private RunApprovalInbox ApprovalInboxFor(string runId)
    {
        if (!_approvalsByRun.TryGetValue(runId, out var inbox))
            _approvalsByRun.Add(runId, inbox = new RunApprovalInbox());
        return inbox;
    }

    private void ApplyRunApprovalSnapshot(RunDto run)
    {
        if (ActiveRunForChat(run.ChatId)?.RunId != run.Id) return;
        var inbox = ApprovalInboxFor(run.Id);
        if (run.EventSequence < inbox.Sequence) return;
        inbox.Sequence = run.EventSequence;
        inbox.Provider = run.Provider ?? inbox.Provider;
        inbox.Pending.Clear();
        if (run.Status == "running")
            foreach (var item in run.PendingApprovals ?? []) inbox.Pending[item.RequestId] = item;
        foreach (var requestId in inbox.Errors.Keys.Where(key => !inbox.Pending.ContainsKey(key)).ToArray())
            inbox.Errors.Remove(requestId);
        if (_selectedChat?.Id == run.ChatId) RefreshRunApprovalPanel();
    }

    private void HandleApprovalEvent(string runId, string data, long sequence)
    {
        if (JsonSerializer.Deserialize<PendingApprovalDto>(data, _json) is not { } approval || string.IsNullOrEmpty(approval.RequestId)) return;
        var inbox = ApprovalInboxFor(runId);
        if (sequence > 0 && sequence <= inbox.Sequence) return;
        inbox.Sequence = Math.Max(sequence, inbox.Sequence);
        var provider = ExtractSseString(data, "provider");
        if (provider.Length != 0) inbox.Provider = provider;
        inbox.Pending[approval.RequestId] = approval;
        RefreshRunApprovalPanel();
    }

    private void RemoveRunApproval(string runId, string requestId, long sequence = 0)
    {
        if (requestId.Length == 0 || !_approvalsByRun.TryGetValue(runId, out var inbox)) return;
        if (sequence > 0 && sequence <= inbox.Sequence) return;
        inbox.Sequence = Math.Max(sequence, inbox.Sequence);
        inbox.Pending.Remove(requestId);
        inbox.Errors.Remove(requestId);
        RefreshRunApprovalPanel();
    }

    private void RefreshRunApprovalPanel()
    {
        var run = SelectedActiveRun();
        if (run is null || !_approvalsByRun.TryGetValue(run.RunId, out var inbox) || inbox.Pending.Values.FirstOrDefault() is not { } approval)
        {
            RunApprovalPanel.Visibility = Visibility.Collapsed;
            return;
        }
        RunApprovalPanel.Visibility = Visibility.Visible;
        var provider = inbox.Provider == "opencode" || approval.Reason?.StartsWith("OpenCode:", StringComparison.Ordinal) == true ? "OpenCode" : "Codex";
        RunApprovalTitle.Text = $"{provider}の承認待ち（{inbox.Pending.Count}件）";
        RunApprovalDetails.Text = ApprovalPromptText(approval);
        RunApprovalError.Text = inbox.Errors.GetValueOrDefault(approval.RequestId) ?? "";
        RunApprovalError.Visibility = RunApprovalError.Text.Length > 0 ? Visibility.Visible : Visibility.Collapsed;
        var busy = _sendingApprovalDecisions.Contains((run.RunId, approval.RequestId)) || _cancellingRunChatIds.Contains(run.ChatId);
        SetApprovalDecisionButton(RunApproveButton, approval, "accept", busy);
        SetApprovalDecisionButton(RunAlwaysApproveButton, approval, "acceptAlways", busy);
        SetApprovalDecisionButton(RunDeclineButton, approval, "decline", busy);
        SetApprovalDecisionButton(RunCancelApprovalButton, approval, "cancel", busy);
    }

    private static bool CanDecideApproval(PendingApprovalDto approval, string decision) =>
        decision == "acceptAlways"
            ? approval.SavePatterns is { Count: > 0 } && approval.AvailableDecisions?.Contains(decision) == true
            : approval.AvailableDecisions is not { Count: > 0 } allowed || allowed.Contains(decision);

    private static void SetApprovalDecisionButton(Button button, PendingApprovalDto approval, string decision, bool busy)
    {
        var supported = CanDecideApproval(approval, decision);
        button.Visibility = supported ? Visibility.Visible : Visibility.Collapsed;
        button.IsEnabled = supported && !busy;
    }

    private async void RunApprovalDecision_Click(object sender, RoutedEventArgs e)
    {
        if (sender is not Button { Tag: string decision } || SelectedActiveRun() is not { } run
            || _cancellingRunChatIds.Contains(run.ChatId) || !_approvalsByRun.TryGetValue(run.RunId, out var inbox)
            || inbox.Pending.Values.FirstOrDefault() is not { } approval || !CanDecideApproval(approval, decision)
            || !_sendingApprovalDecisions.Add((run.RunId, approval.RequestId))) return;
        inbox.Errors.Remove(approval.RequestId);
        RefreshRunApprovalPanel();
        try
        {
            using var timeout = new CancellationTokenSource(TimeSpan.FromSeconds(15));
            var result = await _client.ResolveRunApprovalAsync(run.RunId, approval.RequestId, decision, timeout.Token);
            if (result is not null) ApplyRunApprovalSnapshot(result);
            RemoveRunApproval(run.RunId, approval.RequestId);
        }
        catch (DaemonRequestException ex) when (ex.Code is "approval_not_found" or "approval_failed")
        {
            RemoveRunApproval(run.RunId, approval.RequestId);
        }
        catch (Exception ex)
        {
            if (inbox.Pending.ContainsKey(approval.RequestId)) inbox.Errors[approval.RequestId] = $"承認結果を確認できませんでした: {ShortError(ex)}";
            _ = ReconcileActiveRunsAsync(); // Verify state without automatically sending the decision again.
        }
        finally
        {
            _sendingApprovalDecisions.Remove((run.RunId, approval.RequestId));
            RefreshRunApprovalPanel();
        }
    }

    private async void MainWindow_Closing(object? sender, CancelEventArgs e)
    {
        if (_canCloseWindow)
            return;

        e.Cancel = true;
        if (_isShutdownInProgress)
            return;
        _isShutdownInProgress = true;
        _isClosing = true;
        WorkspaceLayout.IsEnabled = false;
        ShutdownText.Text = "終了処理中です。しばらくお待ちください。";
        ShutdownOverlay.Visibility = Visibility.Visible;
        // Leave the first Closing event and render the locked workspace before waiting.
        await Dispatcher.Yield(DispatcherPriority.Background);
        try
        {
            _remoteAuthRefreshCts?.Cancel();
            _remoteSyncCts.Cancel();
            _remoteRunWatchCts.Cancel();
            _uiWatchdogCts.Cancel();
            _uiHeartbeatTimer.Stop();
            _daemonHealthTimer.Stop();
            _messageRefreshTimer.Stop();
            _filePreviewRefreshTimer.Stop();
            _sendReadinessTimer.Stop();
            _composerDraftSaveTimer.Stop();
            _remotePriorityTimer.Stop();
            _reasoningProgressTimer.Stop();
            PersistExpandedStateFromTree();
            var hasActiveRuns = _activeRunsByChat.Count > 0;
            if (!hasActiveRuns && _isDaemonHttpReady)
            {
                try
                {
                    using var timeout = new CancellationTokenSource(TimeSpan.FromSeconds(2));
                    hasActiveRuns = (await _client.ListActiveRunsAsync(cancellationToken: timeout.Token))
                        .Any(run => run.Status.Equals("running", StringComparison.OrdinalIgnoreCase));
                }
                catch (Exception ex)
                {
                    WritePerformanceLog(
                        "shutdown-active-run-check-error",
                        $"type={LogText(ex.GetType().Name)} message={LogText(ex.Message)}");
                }
            }
            if (hasActiveRuns)
            {
                try
                {
                    using var timeout = new CancellationTokenSource(TimeSpan.FromSeconds(3));
                    var preparation = await _client.PrepareRunsForAppRestartAsync(timeout.Token);
                    WritePerformanceLog(
                        "shutdown-runs-marked-for-restart",
                        $"count={preparation?.MarkedCount ?? 0}");
                }
                catch (Exception ex)
                {
                    WritePerformanceLog(
                        "shutdown-runs-mark-for-restart-error",
                        $"type={LogText(ex.GetType().Name)} message={LogText(ex.Message)}");
                }
            }
            // Disconnect local SSE readers without interrupting their turns.
            // Open streams would otherwise hold the HTTP server open on shutdown.
            _runStreamShutdownCts.Cancel();
            await _remoteAgent.StopAsync();
            await _client.ShutdownDaemonAsync(closingWindow: true);
        }
        catch (Exception ex)
        {
            WritePerformanceLog("shutdown-error", $"type={LogText(ex.GetType().Name)} message={LogText(ex.Message)}");
            ShutdownText.Text = $"終了を確認できませんでした。閉じるボタンで再試行できます。\n{ShortError(ex)}";
            _isShutdownInProgress = false;
            return;
        }
        _canCloseWindow = true;
        Close();
    }

    private async Task InitializeAsync()
    {
        try
        {
            await RunBusyAsync("デーモンを起動中...", async () =>
            {
                SetBusyMessage("デーモンを起動中...");
                var wsl = InstallationProfile.IsWindowsOnly
                    ? new WslEnvironment("", Environment.GetFolderPath(Environment.SpecialFolder.UserProfile))
                    : await _client.ResolveDefaultWslEnvironmentAsync();
                if (_isClosing)
                    return;
                _wslDistroName = wsl.DistroName;
                _wslHomePath = wsl.HomePath;
                await _client.EnsureDaemonAsync(_wslDistroName);
                if (_isClosing)
                    return;
                _isDaemonHttpReady = true;
                // Observe runs even if a later startup request times out.
                _messageRefreshTimer.Start();
                _filePreviewRefreshTimer.Start();
                _daemonHealthTimer.Start();
                if (RemoteSyncFeature.IsEnabled)
                    _ = WatchRemoteRunChangesAsync(_remoteRunWatchCts.Token);
                UpdateCommandButtonState();
                SetBusyMessage("実行設定を復元中...");
                var startupOk = await RunStartupStepAsync("settings", async () =>
                {
                    var runtimeSettings = await _client.GetSettingsAsync();
                    if (runtimeSettings is not null)
                        ApplyRuntimeSettingsSelection(runtimeSettings);
                });
                SetBusyMessage("プロジェクトを読み込み中...");
                startupOk &= await RunStartupStepAsync("projects", () => RefreshProjectsAsync());
                if (_isClosing)
                    return;
                SetBusyMessage("中断した会話を再開中...");
                startupOk &= await RunStartupStepAsync("resume", async () =>
                {
                    var restartResume = await _client.ResumeRunsAfterAppRestartAsync();
                    WritePerformanceLog(
                        "startup-runs-resumed",
                        $"resumed={restartResume?.Resumed.Count ?? 0} pending={restartResume?.PendingCount ?? 0}");
                });
                await ReconcileActiveRunsAsync();
                SetBusyMessage("診断情報を読み込み中...");
                startupOk &= await RunStartupStepAsync("diagnostics", RefreshDiagnosticsAsync);
                await ReconcileActiveRunsAsync();
                StatusText.Text = startupOk ? "待機中 | daemon ok" : "起動処理の一部でエラー | 会話の更新は継続しています";
                RefreshSendTransportReadiness();
                ScheduleRemotePrioritySync();
            });
            if (RemoteSyncFeature.IsEnabled && !_isClosing)
            {
                _ = TryReconnectRemoteAsync();
            }
        }
        catch (Exception ex)
        {
            WritePerformanceLog("startup-error", $"type={LogText(ex.GetType().Name)} message={LogText(ex.Message)}");
            if (!_isDaemonHttpReady)
                InvalidateSendTransportReadiness();
            StatusText.Text = $"daemon error | {ex.Message}";
        }
    }

    private async Task<bool> RunStartupStepAsync(string stage, Func<Task> action)
    {
        WritePerformanceLog("startup-step-start", $"stage={stage}");
        try
        {
            await action();
            WritePerformanceLog("startup-step-complete", $"stage={stage}");
            return true;
        }
        catch (Exception ex)
        {
            WritePerformanceLog("startup-step-error", $"stage={stage} type={LogText(ex.GetType().Name)} message={LogText(ex.Message)}");
            return false;
        }
    }

    private async Task WatchRemoteRunChangesAsync(CancellationToken cancellationToken)
    {
        long revision = -1;
        while (!cancellationToken.IsCancellationRequested && !_isClosing)
        {
            try
            {
                if (revision < 0)
                {
                    revision = (await _client.GetRemoteCatalogRevisionAsync(cancellationToken))?.Revision ?? 0;
                }
                var update = await _client.WaitRemoteCatalogRevisionAsync(revision, cancellationToken);
                if (update is null || update.Revision == revision)
                {
                    continue;
                }
                revision = update.Revision;
                await ReconcileActiveRunsAsync();
            }
            catch (OperationCanceledException) when (cancellationToken.IsCancellationRequested)
            {
                return;
            }
            catch (Exception ex)
            {
                WritePerformanceLog(
                    "remote-run-watch-error",
                    $"type={LogText(ex.GetType().Name)} message={LogText(ex.Message)}");
                revision = -1;
                try
                {
                    await Task.Delay(TimeSpan.FromSeconds(2), cancellationToken);
                }
                catch (OperationCanceledException) when (cancellationToken.IsCancellationRequested)
                {
                    return;
                }
            }
        }
    }

    private async Task TryReconnectRemoteAsync()
    {
        if (!RemoteSyncRequested || _remoteAgent.IsRunning ||
            _isRemoteAgentConnecting || !_isDaemonHttpReady ||
            DateTimeOffset.UtcNow < _nextRemoteReconnectAt)
        {
            return;
        }

        if (!await _remoteOperationLock.WaitAsync(0)) return;
        var cancellationToken = _remoteSyncCts.Token;
        _isRemoteAgentConnecting = true;
        WritePerformanceLog("remote-auto-reconnect-start", "savedSession=checking");
        try
        {
            for (var attempt = 1; attempt <= 3 && RemoteSyncRequested; attempt++)
            {
                try
                {
                    var session = await _googleOAuth.TryRestoreSessionAsync(cancellationToken);
                    if (!RemoteSyncRequested || cancellationToken.IsCancellationRequested) return;
                    if (session is null)
                    {
                        _nextRemoteReconnectAt = DateTimeOffset.MaxValue;
                        WritePerformanceLog("remote-auto-reconnect-no-session", "savedSession=missing");
                        RemoteSyncDetailText.Text = "Google認証が必要です。設定画面の認証ボタンから認証してください。";
                        return;
                    }
                    _remoteAuthSession = session;
                    if (string.IsNullOrWhiteSpace(_wslDistroName))
                    {
                        var wsl = await _client.ResolveDefaultWslEnvironmentAsync();
                        _wslDistroName = wsl.DistroName;
                    }
                    cancellationToken.ThrowIfCancellationRequested();
                    await _remoteAgent.StartAsync(_wslDistroName, session.AccessToken, cancellationToken);
                    _nextRemoteReconnectAt = DateTimeOffset.MinValue;
                    WritePerformanceLog("remote-auto-reconnect-started", "agent=running");
                    StartRemoteAuthRefreshLoop();
                    if (!_isClosing)
                    {
                        StatusText.Text = "クラウド同期を開始しました";
                    }
                    return;
                }
                catch (OperationCanceledException) when (cancellationToken.IsCancellationRequested)
                {
                    return;
                }
                catch (Exception ex)
                {
                    WritePerformanceLog("remote-auto-reconnect-error", $"attempt={attempt} type={LogText(ex.GetType().Name)} message={LogText(ex.Message)}");
                    if (attempt < 3)
                    {
                        RemoteSyncDetailText.Text = $"クラウド同期を再試行しています（{attempt}/3）。";
                        await Task.Delay(TimeSpan.FromSeconds(3), cancellationToken);
                    }
                }
            }
            _nextRemoteReconnectAt = DateTimeOffset.UtcNow.AddMinutes(1);
        }
        catch (OperationCanceledException) when (cancellationToken.IsCancellationRequested) { }
        finally
        {
            _isRemoteAgentConnecting = false;
            _remoteOperationLock.Release();
        }
    }

    private void UpdateRemoteSyncDisabledDisplay()
    {
        if (RemoteSyncRequested) return;
        RemoteSyncStatusText.Text = "クラウド同期オフ";
        RemoteSyncStatusText.Foreground = System.Windows.Media.Brushes.Gray;
        RemoteSyncProgressBar.Visibility = Visibility.Collapsed;
        RemoteSyncDetailText.Text = RemoteSyncFeature.ConfigurationError ??
            (RemoteSyncFeature.IsEnabled ? "設定画面で同期をオンにできます。" : "cloud-sync.json で同期機能が構成されていません。");
    }

    private async Task SetRemoteSyncEnabledAsync(bool enabled)
    {
        _remoteSyncEnabled = enabled && RemoteSyncFeature.IsEnabled;
        SaveUiState();
        if (!_remoteSyncEnabled)
        {
            _remoteSyncCts.Cancel();
            _remoteAuthRefreshCts?.Cancel();
            _remotePriorityTimer.Stop();
            _remotePriorityPending = false;
            await _remoteOperationLock.WaitAsync();
            try
            {
                await _remoteAgent.StopAsync();
                _remoteAuthSession = null;
                _remoteSyncCts.Dispose();
                _remoteSyncCts = new CancellationTokenSource();
            }
            finally { _remoteOperationLock.Release(); }
            UpdateRemoteSyncDisabledDisplay();
            return;
        }
        _remoteSyncCts.Dispose();
        _remoteSyncCts = new CancellationTokenSource();
        _remoteTransientWarning = false;
        _remoteSyncFailed = false;
        _remoteListenerFailed = false;
        _nextRemoteReconnectAt = DateTimeOffset.MinValue;
        RemoteSyncStatusText.Text = "クラウド同期を準備中";
        RemoteSyncDetailText.Text = "保存済みの認証を確認しています。";
        ScheduleRemotePrioritySync();
        await TryReconnectRemoteAsync();
    }

    private void ScheduleRemotePrioritySync()
    {
        if (!RemoteSyncRequested || _isLoadingUiState)
        {
            return;
        }

        _remotePriorityPending = true;
        if (_isDaemonHttpReady)
        {
            _remotePriorityTimer.Start();
        }
    }

    private async void RemotePriorityTimer_Tick(object? sender, EventArgs e)
    {
        _remotePriorityTimer.Stop();
        if (!RemoteSyncRequested || !_remotePriorityPending || _isPushingRemotePriority || !_isDaemonHttpReady)
        {
            return;
        }

        _remotePriorityPending = false;
        _isPushingRemotePriority = true;
        try
        {
            using var timeout = new CancellationTokenSource(TimeSpan.FromSeconds(2));
            await _client.SetRemoteSyncPriorityAsync(
                _selectedProject?.Id,
                _selectedChat?.Id,
                _projectTree.Select(item => item.Project.Id).ToArray(),
                CaptureRemoteChatOrder(),
                timeout.Token);
        }
        catch (Exception ex)
        {
            WritePerformanceLog("remote-priority-sync-error", $"type={LogText(ex.GetType().Name)} message={LogText(ex.Message)}");
        }
        finally
        {
            _isPushingRemotePriority = false;
            if (_remotePriorityPending)
            {
                ScheduleRemotePrioritySync();
            }
        }
    }

    private IReadOnlyDictionary<string, IEnumerable<string>> CaptureRemoteChatOrder()
    {
        return _projectTree.ToDictionary(
            item => item.Project.Id,
            item => (IEnumerable<string>)(_persistedChatOrderIdsByProject.TryGetValue(item.Project.Id, out var persistedOrder)
                ? persistedOrder.ToArray()
                : item.Chats.Select(chat => chat.Chat.Id).ToArray()),
            StringComparer.Ordinal);
    }

    private async void SendReadinessTimer_Tick(object? sender, EventArgs e)
    {
        if (HasQueuedComposerSubmissionForCurrentContext())
        {
            await ProcessComposerQueueAsync();
            return;
        }
        await EnsureSendTransportReadyAsync();
    }

    private void RefreshSendTransportReadiness()
    {
        if (_queuedComposerSubmissions.Count > 0 && _client.HasEndpoint)
        {
            _ = ProcessComposerQueueAsync();
            return;
        }
        if (!HasSendPreparationContext())
        {
            _sendReadinessTimer.Stop();
            _isSendTransportReady = false;
            _preparedSendModel = "";
            _sendTransportPreparedAt = DateTimeOffset.MinValue;
            UpdateCommandButtonState();
            return;
        }

        var model = SelectedComposerModel();
        if (!string.Equals(_preparedSendModel, model, StringComparison.Ordinal))
        {
            _isSendTransportReady = false;
        }
        _sendReadinessTimer.Start();
        UpdateCommandButtonState();
        _ = EnsureSendTransportReadyAsync();
    }

    private void InvalidateSendTransportReadiness()
    {
        _isSendTransportReady = false;
        _preparedSendModel = "";
        _sendTransportPreparedAt = DateTimeOffset.MinValue;
        UpdateCommandButtonState();
    }

    private async Task EnsureSendTransportReadyAsync(string? requestedModel = null)
    {
        if (!_isDaemonHttpReady || !HasSendPreparationContext())
        {
            return;
        }
        if (_isPreparingSendTransport)
        {
            var pendingPreparation = _sendTransportPreparationCompletion;
            if (pendingPreparation is not null)
            {
                await pendingPreparation.Task;
            }
            return;
        }

        var model = requestedModel ?? SelectedComposerModel();
        if (IsWindowsModel(model) || IsSendTransportPrepared(model))
        {
            return;
        }

        _isPreparingSendTransport = true;
        var preparationCompletion = new TaskCompletionSource<bool>(TaskCreationOptions.RunContinuationsAsynchronously);
        _sendTransportPreparationCompletion = preparationCompletion;
        if (!string.Equals(_preparedSendModel, model, StringComparison.Ordinal))
        {
            _isSendTransportReady = false;
        }
        UpdateCommandButtonState();
        try
        {
            using var timeout = new CancellationTokenSource(TimeSpan.FromSeconds(30));
            var readiness = await _client.PrepareSendAsync(model, timeout.Token);
            if (readiness is { Ready: true }
                && HasSendPreparationContext()
                && (requestedModel is not null
                    || string.Equals(SelectedComposerModel(), model, StringComparison.Ordinal)))
            {
                _preparedSendModel = model;
                _isSendTransportReady = true;
                _sendTransportPreparedAt = DateTimeOffset.UtcNow;
                WritePerformanceLog("send-ready", $"model={LogText(model)} provider={LogText(readiness.Provider)}");
            }
        }
        catch (Exception ex)
        {
            _isSendTransportReady = false;
            _sendTransportPreparedAt = DateTimeOffset.MinValue;
            WritePerformanceLog("send-ready-error", $"model={LogText(model)} type={LogText(ex.GetType().Name)} message={LogText(ex.Message)}");
        }
        finally
        {
            _isPreparingSendTransport = false;
            preparationCompletion.TrySetResult(true);
            if (ReferenceEquals(_sendTransportPreparationCompletion, preparationCompletion))
            {
                _sendTransportPreparationCompletion = null;
            }
            UpdateCommandButtonState();
        }
    }

    private bool HasSendPreparationContext()
    {
        if (_selectedProject is null || _isPreparingSend || _isApplyingRuntimeSetting || !CanUseProviderModel(SelectedComposerModel()))
        {
            return false;
        }
        return _selectedChat is null
            ? HasNewChatComposerContent() || HasQueuedComposerSubmissionForCurrentContext()
            : _selectedChat.CanContinue && SelectedHandoff() is null
                && (HasChatComposerContent() || HasQueuedComposerSubmissionForCurrentContext());
    }

    private bool HasQueuedComposerSubmissionForCurrentContext()
    {
        var projectId = _selectedProject?.Id;
        var chatId = _selectedChat?.Id;
        return _queuedComposerSubmissions.Any(item =>
            string.Equals(item.ProjectId, projectId, StringComparison.Ordinal)
            && string.Equals(item.ChatId, chatId, StringComparison.Ordinal)
            && !string.Equals(item.State, "failed", StringComparison.Ordinal));
    }

    private bool IsSendTransportPrepared(string model) =>
        _isSendTransportReady
        && string.Equals(_preparedSendModel, model, StringComparison.Ordinal)
        && DateTimeOffset.UtcNow - _sendTransportPreparedAt < PreparedSendTransportLifetime;

    private const string WindowsNativeModel = "windows-openai:";
    private const string WindowsApiModel = "windows-openai-api:";
    private readonly Dictionary<(string ProjectId, string? ChatId), bool> _windowsExecutionChoices = new();
    private readonly Dictionary<(string ProjectId, string? ChatId), (string Model, string Effort)> _windowsModelChoices = new();
    private (string ProjectId, string? ChatId)? _windowsSelectorsContext;
    private readonly Dictionary<string, ModelListDto> _windowsModels = new();
    private bool _windowsApiConfigured;
    private bool _loadingWindowsModels;
    private bool _updatingExecutionEnvironment;
    private static bool IsWindowsApiModel(string model) => model.StartsWith(WindowsApiModel, StringComparison.Ordinal);
    private static bool IsWindowsModel(string model) => model.StartsWith(WindowsNativeModel, StringComparison.Ordinal) || IsWindowsApiModel(model);
    private static bool IsWindowsProvider(string provider) => provider is "windows-openai" or "windows-openai-api";
    private static string WindowsProviderForChoice(string model) => IsWindowsApiModel(model) ? "windows-openai-api" : "windows-openai";
    private static string WindowsModelId(string choice) => IsWindowsApiModel(choice) ? choice[WindowsApiModel.Length..] : choice;
    private static string WindowsChoiceFromRunModel(string model) => IsWindowsApiModel(model) ? model : model[WindowsNativeModel.Length..];

    private static bool DefaultsToWindowsExecution(ProjectDto project) =>
        File.Exists(Path.Combine(AppContext.BaseDirectory, "windows-runtime.json"))
        && System.Text.RegularExpressions.Regex.IsMatch(project.Path, @"^/mnt/[a-zA-Z](?:/|$)");

    private bool UsesWindowsExecution() => InstallationProfile.IsWindowsOnly || (_selectedProject is { } project
        && (SelectedActiveRun()?.Provider is { } provider
            ? IsWindowsProvider(provider)
            : _windowsExecutionChoices.GetValueOrDefault((project.Id, _selectedChat?.Id), DefaultsToWindowsExecution(project))));

    private (string Model, string Effort) WindowsModelChoice() => _selectedProject is { } project
        ? _windowsModelChoices.GetValueOrDefault((project.Id, _selectedChat?.Id), ("", ""))
        : ("", "");

    private string SelectedComposerModel()
    {
        if (!UsesWindowsExecution())
            return SelectedModel(_selectedChat is null ? NewChatModelBox : ChatModelBox);
        var choice = WindowsModelChoice().Model;
        return IsWindowsApiModel(choice) ? choice : WindowsNativeModel + choice;
    }

    private async void ExecutionEnvironment_Changed(object sender, SelectionChangedEventArgs e)
    {
        if (_updatingExecutionEnvironment || _selectedProject is not { } project
            || sender is not ComboBox { IsEnabled: true } box)
            return;
        var enabled = box.SelectedIndex == 1;
        var choice = WindowsModelChoice();
        await SaveWindowsExecutionSelectionAsync(project.Id, _selectedChat?.Id, enabled, choice.Model, choice.Effort);
        if (_selectedProject?.Id != project.Id)
            return;
        if (UsesWindowsExecution() && !_windowsModels.ContainsKey(WindowsProviderForChoice(WindowsModelChoice().Model)))
            _ = RefreshWindowsModelsAsync();
        if (_selectedChat is null)
            _ = RefreshUsageCapacityAsync();
    }

    private async void WindowsModelBox_DropDownOpened(object sender, EventArgs e) => await RefreshWindowsModelsAsync();

    private async void WindowsProviderBox_DropDownOpened(object sender, EventArgs e)
    {
        try
        {
            _windowsApiConfigured = (await _client.GetWindowsProvidersAsync())?.OpenAiApiConfigured == true;
            UpdateCommandButtonState();
        }
        catch (Exception ex)
        {
            StatusText.Text = $"Windowsプロバイダを確認できません | {ShortError(ex)}";
        }
    }

    private async void WindowsProviderSelection_Changed(object sender, SelectionChangedEventArgs e)
    {
        if (_updatingExecutionEnvironment || !UsesWindowsExecution() || _selectedProject is not { } project
            || sender is not ComboBox { IsEnabled: true, SelectedItem: ComboBoxItem { Tag: string provider } }
            || provider == WindowsProviderForChoice(WindowsModelChoice().Model))
            return;
        await SaveWindowsExecutionSelectionAsync(project.Id, _selectedChat?.Id, true,
            provider == "windows-openai-api" ? WindowsApiModel : "", "");
        if (_selectedProject?.Id == project.Id && UsesWindowsExecution())
            await RefreshWindowsModelsAsync();
    }

    private async Task RefreshWindowsModelsAsync()
    {
        if (_loadingWindowsModels || !_client.HasEndpoint)
            return;
        _loadingWindowsModels = true;
        var provider = WindowsProviderForChoice(WindowsModelChoice().Model);
        try
        {
            _windowsApiConfigured = (await _client.GetWindowsProvidersAsync())?.OpenAiApiConfigured == true;
            if (await _client.GetWindowsModelsAsync(provider) is { } models)
                _windowsModels[provider] = models;
            _windowsSelectorsContext = null;
            UpdateCommandButtonState();
        }
        catch (Exception ex)
        {
            if (UsesWindowsExecution())
                StatusText.Text = $"Windowsのモデル一覧を取得できません | {ShortError(ex)}";
        }
        finally { _loadingWindowsModels = false; UpdateCommandButtonState(); }
    }

    private IReadOnlyList<string> WindowsReasoningEfforts(string model) =>
        _windowsModels.GetValueOrDefault(WindowsProviderForChoice(model))?.ReasoningEffortsByModel.GetValueOrDefault(WindowsModelId(model)) ?? Array.Empty<string>();

    private void PopulateWindowsSelectors()
    {
        if (_selectedProject is not { } project)
            return;
        var context = (project.Id, _selectedChat?.Id);
        if (_windowsSelectorsContext == context)
            return;
        _windowsSelectorsContext = context;
        var (model, effort) = WindowsModelChoice();
        var models = new[] { "" }.Concat(_windowsModels.GetValueOrDefault(WindowsProviderForChoice(model))?.AvailableModels ?? Array.Empty<string>()).Append(WindowsModelId(model)).Distinct(StringComparer.Ordinal);
        var modelBox = _selectedChat is null ? NewChatWindowsModelBox : ChatWindowsModelBox;
        var effortBox = _selectedChat is null ? NewChatWindowsEffortBox : ChatWindowsEffortBox;
        PopulateModelChoices(modelBox, models.Select(value => new ModelChoice(value, "", false)));
        SelectModel(modelBox, WindowsModelId(model));
        PopulateReasoningEffortChoices(effortBox, new[] { "" }.Concat(WindowsReasoningEfforts(model)).Append(effort));
        SelectReasoningEffort(effortBox, effort);
    }

    private async void WindowsModelSelection_Changed(object sender, SelectionChangedEventArgs e)
    {
        if (_updatingExecutionEnvironment || !UsesWindowsExecution() || _selectedProject is not { } project
            || sender is not ComboBox { IsEnabled: true })
            return;
        var modelBox = _selectedChat is null ? NewChatWindowsModelBox : ChatWindowsModelBox;
        var effortBox = _selectedChat is null ? NewChatWindowsEffortBox : ChatWindowsEffortBox;
        var model = (IsWindowsApiModel(WindowsModelChoice().Model) ? WindowsApiModel : "") + SelectedModel(modelBox);
        var effort = SelectedReasoningEffort(effortBox);
        if (ReferenceEquals(sender, modelBox))
        {
            var choices = WindowsReasoningEfforts(model);
            if (!choices.Contains(effort, StringComparer.Ordinal))
                effort = "";
            _updatingExecutionEnvironment = true;
            try
            {
                PopulateReasoningEffortChoices(effortBox, new[] { "" }.Concat(choices));
                SelectReasoningEffort(effortBox, effort);
            }
            finally { _updatingExecutionEnvironment = false; }
        }
        await SaveWindowsExecutionSelectionAsync(project.Id, _selectedChat?.Id, true, model, effort);
    }

    private async Task SaveWindowsExecutionSelectionAsync(string projectId, string? chatId, bool enabled, string model, string effort)
    {
        var key = (projectId, chatId);
        if (chatId is null)
        {
            _windowsExecutionChoices[key] = enabled;
            _windowsModelChoices[key] = (model, effort);
            _windowsSelectorsContext = null;
            RefreshSendTransportReadiness();
            return;
        }
        if (_isApplyingRuntimeSetting)
            return;
        _isApplyingRuntimeSetting = true;
        UpdateCommandButtonState();
        try
        {
            var saved = await _client.UpdateWindowsExecutionAsync(projectId, chatId, enabled, model, effort)
                ?? throw new InvalidOperationException("実行環境の設定が返されませんでした。");
            _windowsExecutionChoices[key] = saved.Enabled;
            _windowsModelChoices[key] = (saved.Model, saved.ReasoningEffort);
        }
        catch (Exception ex)
        {
            if (_selectedChat?.Id == chatId)
                StatusText.Text = $"実行環境を保存できませんでした | {ShortError(ex)}";
        }
        finally
        {
            _windowsSelectorsContext = null;
            _isApplyingRuntimeSetting = false;
            RefreshSendTransportReadiness();
        }
    }

    private void StartUiWatchdog()
    {
        _lastUiHeartbeatMs = _performanceClock.ElapsedMilliseconds;
        _uiHeartbeatTimer.Tick += (_, _) =>
        {
            Interlocked.Exchange(ref _lastUiHeartbeatMs, _performanceClock.ElapsedMilliseconds);
        };
        _uiHeartbeatTimer.Start();
        _ = Task.Run(async () =>
        {
            while (!_uiWatchdogCts.IsCancellationRequested)
            {
                try
                {
                    await Task.Delay(1000, _uiWatchdogCts.Token);
                    var now = _performanceClock.ElapsedMilliseconds;
                    var lastHeartbeat = Interlocked.Read(ref _lastUiHeartbeatMs);
                    var gap = TimeSpan.FromMilliseconds(now - lastHeartbeat);
                    if (gap < UiStallThreshold)
                    {
                        continue;
                    }

                    var lastLog = Interlocked.Read(ref _lastUiStallLogMs);
                    if (now - lastLog < 1000)
                    {
                        continue;
                    }

                    Interlocked.Exchange(ref _lastUiStallLogMs, now);
                    WritePerformanceLog("ui-stall", $"gapMs={gap.TotalMilliseconds:F0}");
                }
                catch (OperationCanceledException)
                {
                    return;
                }
                catch
                {
                }
            }
        });
    }

    private IDisposable EnterUiPhase(string phase)
    {
        var previous = _currentUiPhase;
        _currentUiPhase = phase;
        return new UiPhaseScope(this, phase, previous);
    }

    private void LeaveUiPhase(string phase, string previous, TimeSpan elapsed)
    {
        _currentUiPhase = previous;
        if (elapsed >= SlowUiPhaseThreshold)
        {
            WritePerformanceLog("phase-duration", $"name={LogText(phase)} elapsedMs={elapsed.TotalMilliseconds:F0}");
        }
    }

    private void WritePerformanceLog(string eventName, string details)
    {
        try
        {
            var now = _performanceClock.ElapsedMilliseconds;
            var phase = LogText(_currentUiPhase);
            var normalizedDetails = LogText(details, 12000);
            lock (_performanceLogLock)
            {
                if (!_performanceLogRates.TryGetValue(eventName, out var rate))
                {
                    rate = new PerformanceLogRateState(now);
                    _performanceLogRates[eventName] = rate;
                }

                if (now - rate.WindowStartedAtMs >= 1000)
                {
                    if (rate.SuppressedCount > 0)
                    {
                        AppendPerformanceLogLine(
                            "log-suppressed",
                            phase,
                            $"event={LogText(eventName)} count={rate.SuppressedCount}");
                    }
                    rate.WindowStartedAtMs = now;
                    rate.WrittenCount = 0;
                    rate.SuppressedCount = 0;
                }

                if (rate.LastDetailsAtMs >= 0 &&
                    rate.LastDetails == normalizedDetails &&
                    now - rate.LastDetailsAtMs < PerformanceLogDuplicateWindow.TotalMilliseconds)
                {
                    rate.SuppressedCount++;
                    return;
                }
                rate.LastDetails = normalizedDetails;
                rate.LastDetailsAtMs = now;

                if (rate.WrittenCount >= PerformanceLogEventsPerSecond)
                {
                    rate.SuppressedCount++;
                    return;
                }

                rate.WrittenCount++;
                AppendPerformanceLogLine(eventName, phase, normalizedDetails);
            }
        }
        catch
        {
        }
    }

    private void PreparePerformanceLog()
    {
        try
        {
            lock (_performanceLogLock)
            {
                Directory.CreateDirectory(Path.GetDirectoryName(_performanceLogPath)!);
                if (File.Exists(_performanceLogPath) && new FileInfo(_performanceLogPath).Length >= PerformanceLogMaxBytes)
                {
                    RotatePerformanceLog();
                }
                _performanceLogLength = File.Exists(_performanceLogPath) ? new FileInfo(_performanceLogPath).Length : 0;
            }
        }
        catch
        {
        }
    }

    private void AppendPerformanceLogLine(string eventName, string phase, string details)
    {
        Directory.CreateDirectory(Path.GetDirectoryName(_performanceLogPath)!);
        var line = $"{DateTimeOffset.Now:O}\t{_performanceClock.ElapsedMilliseconds}\t{eventName}\tphase={phase}\t{details}{Environment.NewLine}";
        var lineLength = Encoding.UTF8.GetByteCount(line);
        if (_performanceLogLength + lineLength > PerformanceLogMaxBytes)
        {
            RotatePerformanceLog();
        }
        File.AppendAllText(_performanceLogPath, line, Encoding.UTF8);
        _performanceLogLength += lineLength;
    }

    private void RotatePerformanceLog()
    {
        var previousPath = Path.Combine(Path.GetDirectoryName(_performanceLogPath)!, "ui-performance.previous.log");
        var temporaryPath = previousPath + ".tmp";
        if (File.Exists(temporaryPath))
        {
            File.Delete(temporaryPath);
        }
        if (File.Exists(previousPath))
        {
            File.Delete(previousPath);
        }
        if (!File.Exists(_performanceLogPath))
        {
            _performanceLogLength = 0;
            return;
        }

        var currentLength = new FileInfo(_performanceLogPath).Length;
        if (currentLength <= PerformanceLogMaxBytes)
        {
            File.Move(_performanceLogPath, previousPath);
            _performanceLogLength = 0;
            return;
        }

        using (var source = new FileStream(_performanceLogPath, FileMode.Open, FileAccess.Read, FileShare.ReadWrite))
        using (var target = new FileStream(temporaryPath, FileMode.CreateNew, FileAccess.Write, FileShare.None))
        {
            source.Seek(Math.Max(0, source.Length - PerformanceLogMaxBytes), SeekOrigin.Begin);
            if (source.Position > 0)
            {
                while (source.Position < source.Length && source.ReadByte() != (byte)'\n')
                {
                }
            }
            source.CopyTo(target);
        }
        File.Delete(_performanceLogPath);
        File.Move(temporaryPath, previousPath);
        _performanceLogLength = 0;
    }

    private static string LogText(string? value, int maxLength = 4000)
    {
        if (string.IsNullOrEmpty(value))
        {
            return "";
        }

        var sanitized = RedactSensitiveText(value)
            .Replace("\r", "\\r", StringComparison.Ordinal)
            .Replace("\n", "\\n", StringComparison.Ordinal)
            .Replace("\t", "\\t", StringComparison.Ordinal);
        return sanitized.Length <= maxLength
            ? sanitized
            : sanitized[..maxLength] + $"...(truncated {sanitized.Length - maxLength} chars)";
    }

    private static string RedactSensitiveText(string value)
    {
        var redacted = Regex.Replace(
            value,
            @"(?i)\b(authorization|api[_-]?key|access[_-]?token|refresh[_-]?token|id[_-]?token|cookie|password|secret)\b\s*[:=]\s*([^\s,;]+)",
            "$1=<redacted>");
        return Regex.Replace(
            redacted,
            @"(?i)(bearer|token)\s+[A-Za-z0-9._~+/=-]{16,}",
            "$1 <redacted>");
    }

    private static string AttachmentLogText(IEnumerable<MessageAttachmentDto> attachments)
    {
        return string.Join(
            " | ",
            attachments.Select(attachment =>
                $"name={LogText(attachment.Name)} kind={LogText(attachment.Kind)} path={LogText(attachment.Path)} uri={LogText(attachment.Uri)}"));
    }

    private void CleanupOldAttachmentFiles()
    {
        var directory = AttachmentDirectory();
        if (!Directory.Exists(directory))
        {
            return;
        }

        var cutoff = DateTimeOffset.Now - AttachmentRetention;
        var deleted = 0;
        var failed = 0;
        try
        {
            foreach (var file in Directory.EnumerateFiles(directory))
            {
                try
                {
                    var lastWrite = File.GetLastWriteTime(file);
                    if (lastWrite > cutoff.LocalDateTime)
                    {
                        continue;
                    }
                    File.Delete(file);
                    deleted++;
                }
                catch
                {
                    failed++;
                }
            }
            if (deleted > 0 || failed > 0)
            {
                WritePerformanceLog("attachment-cleanup", $"deleted={deleted} failed={failed} retentionDays={AttachmentRetention.TotalDays:F0}");
            }
        }
        catch (Exception ex)
        {
            WritePerformanceLog("attachment-cleanup-error", $"type={LogText(ex.GetType().Name)} message={LogText(ex.Message)}");
        }
    }

    private static string AttachmentDirectory()
    {
        return Path.Combine(InstallationProfile.WindowsStateDirectory, "attachments");
    }

    private async Task ConnectRemoteAsync(Action<string> setStatus)
    {
        if (!RemoteSyncFeature.IsEnabled)
        {
            setStatus(RemoteSyncFeature.ConfigurationError ?? "cloud-sync.json でクラウド同期が構成されていません。");
            return;
        }
        if (!await _remoteOperationLock.WaitAsync(0))
        {
            setStatus("認証・同期の操作中です。完了を待ってください。");
            return;
        }
        var cancellationToken = _remoteSyncCts.Token;
        try
        {
            _remoteAuthRefreshCts?.Cancel();
            setStatus("Google認証を開始中...");
            _remoteAuthSession = await _googleOAuth.SignInAsync(cancellationToken);
            cancellationToken.ThrowIfCancellationRequested();
            if (!RemoteSyncRequested)
            {
                setStatus("Google認証済み（クラウド同期はオフ）");
                return;
            }
            await _remoteAgent.StopAsync();
            if (string.IsNullOrWhiteSpace(_wslDistroName))
            {
                var wsl = await _client.ResolveDefaultWslEnvironmentAsync();
                _wslDistroName = wsl.DistroName;
            }
            setStatus("Remote Agentを起動中...");
            cancellationToken.ThrowIfCancellationRequested();
            await _remoteAgent.StartAsync(_wslDistroName, _remoteAuthSession.AccessToken, cancellationToken);
            _nextRemoteReconnectAt = DateTimeOffset.MinValue;
            StartRemoteAuthRefreshLoop();
            setStatus("クラウド同期を有効にしました");
        }
        catch (OperationCanceledException)
        {
            setStatus("Google認証をキャンセルしました");
        }
        catch (Exception ex)
        {
            setStatus($"Google認証エラー | {ShortError(ex)}");
        }
        finally { _remoteOperationLock.Release(); }
    }

    private void RemoteAgent_OutputLineReceived(string line)
    {
        if (!RemoteSyncRequested) return;
        const string prefix = "REMOTE_SYNC ";
        if (!line.StartsWith(prefix, StringComparison.Ordinal))
        {
            return;
        }

        try
        {
            var progress = JsonSerializer.Deserialize<RemoteSyncProgress>(line[prefix.Length..], _json);
            if (progress is null)
            {
                return;
            }
            _ = Dispatcher.BeginInvoke(() => ApplyRemoteSyncProgress(progress));
        }
        catch (JsonException)
        {
            // Agentの通常ログや壊れた進捗行はUIへ出さない。
        }
    }

    private void RemoteAgent_ErrorLineReceived(string line)
    {
        if (!RemoteSyncRequested) return;
        const string backgroundPrefix = "REMOTE_BACKGROUND_ERROR ";
        if (line.StartsWith(backgroundPrefix, StringComparison.Ordinal))
        {
            WritePerformanceLog("remote-agent-background-error", $"message={LogText(line[backgroundPrefix.Length..])}");
            return;
        }
        var detail = SafeRemoteError(line);
        if (string.IsNullOrWhiteSpace(detail)) return;
        WritePerformanceLog("remote-agent-error", $"message={LogText(detail)}");
        if (_isClosing) return;
        _ = Dispatcher.BeginInvoke(() =>
        {
            var transient = IsTransientFirestoreWarning(line);
            if (!RemoteSyncRequested) return;
            if (transient && (_remoteSyncFailed || _remoteListenerFailed)) return;
            _remoteTransientWarning = transient;
            if (!transient) _remoteSyncFailed = true;
            RemoteSyncStatusText.Text = transient ? "クラウド通信の復旧待ち" : "クラウド同期エラー";
            RemoteSyncStatusText.Foreground = transient
                ? System.Windows.Media.Brushes.DarkOrange : System.Windows.Media.Brushes.Firebrick;
            RemoteSyncProgressBar.Visibility = Visibility.Collapsed;
            RemoteSyncDetailText.Text = detail;
        });
    }

    private void RemoteAgent_Exited()
    {
        if (!RemoteSyncRequested) return;
        _nextRemoteReconnectAt = DateTimeOffset.MinValue;
        _ = Dispatcher.BeginInvoke(() =>
        {
            if (!RemoteSyncRequested) return;
            _remoteTransientWarning = false;
            _remoteSyncFailed = false;
            _remoteListenerFailed = false;
            RemoteSyncStatusText.Text = "クラウド同期を再開しています...";
            RemoteSyncStatusText.Foreground = System.Windows.Media.Brushes.DarkOrange;
            _ = TryReconnectRemoteAsync();
        });
    }

    private static string SafeRemoteError(string value)
    {
        if (value.Contains("maximum allowed queued writes", StringComparison.OrdinalIgnoreCase) ||
            value.Contains("maximum backoff delay", StringComparison.OrdinalIgnoreCase))
        {
            return "Firestoreへの書き込みが混雑しています。同期量を抑えて再開を待っています。";
        }
        if (value.Contains("RESOURCE_EXHAUSTED", StringComparison.OrdinalIgnoreCase) ||
            value.Contains("Quota exceeded", StringComparison.OrdinalIgnoreCase))
        {
            return "Firestoreの書き込みクォータまたは処理容量が不足しています。";
        }
        var sanitized = value.Trim()
            .Replace("CODEX_LITE_REMOTE_GOOGLE_ACCESS_TOKEN", "[credential-env]")
            .Replace("Authorization", "[authorization]")
            .Replace("authorization", "[authorization]")
            .Replace("Cookie", "[cookie]")
            .Replace("cookie", "[cookie]");
        return sanitized.Substring(0, Math.Min(240, sanitized.Length));
    }

    private static bool IsTransientFirestoreWarning(string line) =>
        line.Contains("@firebase/firestore", StringComparison.Ordinal)
        && line.Contains("GrpcConnection RPC", StringComparison.Ordinal)
        && (line.Contains("Code: 13 ", StringComparison.Ordinal)
            || line.Contains("Code: 14 ", StringComparison.Ordinal));

    private void ApplyRemoteSyncProgress(RemoteSyncProgress progress)
    {
        if (!RemoteSyncRequested) return;
        switch (progress.State)
        {
            case "transport_ready":
                var listenerRecovered = progress.Phase == "listen" && _remoteListenerFailed;
                if (progress.Phase == "listen") _remoteListenerFailed = false;
                if ((!_remoteTransientWarning && !listenerRecovered) || _remoteSyncFailed || _remoteListenerFailed) break;
                _remoteTransientWarning = false;
                RemoteSyncStatusText.Text = "クラウド通信正常";
                RemoteSyncStatusText.Foreground = System.Windows.Media.Brushes.ForestGreen;
                RemoteSyncProgressBar.Visibility = Visibility.Collapsed;
                RemoteSyncDetailText.Text = "クラウドとの通信が復旧しました。";
                break;
            case "syncing" when progress.Phase == "reading":
                if (_remoteListenerFailed) break;
                RemoteSyncStatusText.Text = "同期中...";
                RemoteSyncStatusText.Foreground = System.Windows.Media.Brushes.DarkOrange;
                RemoteSyncProgressBar.IsIndeterminate = true;
                RemoteSyncProgressBar.Visibility = Visibility.Visible;
                RemoteSyncDetailText.Text = "ローカルの会話を読み込んでいます。";
                break;
            case "syncing":
                if (_remoteListenerFailed) break;
                RemoteSyncStatusText.Text = progress.RecordsTotal > 0
                    ? $"同期中... {progress.RecordsWritten}/{progress.RecordsTotal}"
                    : "同期中...";
                RemoteSyncStatusText.Foreground = System.Windows.Media.Brushes.DarkOrange;
                RemoteSyncProgressBar.IsIndeterminate = false;
                RemoteSyncProgressBar.Value = progress.RecordsTotal > 0
                    ? Math.Min(100, progress.RecordsWritten * 100d / progress.RecordsTotal)
                    : 0;
                RemoteSyncProgressBar.Visibility = Visibility.Visible;
                RemoteSyncDetailText.Text = $"{progress.ProjectsCompleted}/{progress.ProjectsTotal} プロジェクト・{progress.ChatsCompleted}/{progress.ChatsTotal} チャット（変更分のみ）";
                break;
            case "completed":
                _remoteSyncFailed = false;
                _remoteTransientWarning = false;
                if (_remoteListenerFailed) break;
                RemoteSyncStatusText.Text = "同期完了";
                RemoteSyncStatusText.Foreground = System.Windows.Media.Brushes.ForestGreen;
                RemoteSyncProgressBar.IsIndeterminate = false;
                RemoteSyncProgressBar.Value = 100;
                RemoteSyncProgressBar.Visibility = Visibility.Visible;
                RemoteSyncDetailText.Text = progress.RecordsWritten > 0 ? "変更分をWebへ反映しました。" : "";
                break;
            case "listener_failed":
            case "failed":
                if (progress.State == "listener_failed") _remoteListenerFailed = true;
                else _remoteSyncFailed = true;
                _remoteTransientWarning = false;
                RemoteSyncStatusText.Text = "同期失敗";
                RemoteSyncStatusText.Foreground = System.Windows.Media.Brushes.Firebrick;
                RemoteSyncProgressBar.IsIndeterminate = false;
                RemoteSyncProgressBar.Visibility = Visibility.Collapsed;
                RemoteSyncDetailText.Text = string.IsNullOrWhiteSpace(progress.Error)
                    ? "Remote Agentの接続とログを確認してください。"
                    : $"{progress.Phase ?? "同期"}: {progress.Error}";
                break;
        }
    }

    private void StartRemoteAuthRefreshLoop()
    {
        _remoteAuthRefreshCts?.Cancel();
        _remoteAuthRefreshCts = new CancellationTokenSource();
        _ = RefreshRemoteAuthLoopAsync(_remoteAuthRefreshCts.Token);
    }

    private async Task RefreshRemoteAuthLoopAsync(CancellationToken cancellationToken)
    {
        while (!cancellationToken.IsCancellationRequested && RemoteSyncRequested)
        {
            var session = _remoteAuthSession;
            if (session is null || string.IsNullOrWhiteSpace(session.RefreshToken)) return;
            var delay = session.ExpiresAt - DateTimeOffset.UtcNow - TimeSpan.FromMinutes(5);
            if (delay < TimeSpan.FromMinutes(1)) delay = TimeSpan.FromMinutes(1);
            try
            {
                await Task.Delay(delay, cancellationToken);
                var refreshed = await _googleOAuth.RefreshAsync(session.RefreshToken, cancellationToken);
                _remoteAuthSession = refreshed;
                await Dispatcher.InvokeAsync(() =>
                {
                    if (!_isClosing) StatusText.Text = "クラウド同期の認証を更新しました";
                });
            }
            catch (OperationCanceledException) when (cancellationToken.IsCancellationRequested)
            {
                return;
            }
            catch (Exception ex)
            {
                await Dispatcher.InvokeAsync(() =>
                {
                    if (!_isClosing) StatusText.Text = $"Google認証の更新に失敗 | {ShortError(ex)}";
                });
                return;
            }
        }
    }

    private async Task RunBusyAsync(string message, Func<Task> action)
    {
        BeginBusy(message);
        try
        {
            await action();
        }
        finally
        {
            EndBusy();
        }
    }

    private async Task RunActivityAsync(string message, Func<Task> action)
    {
        BeginActivity(message);
        try
        {
            await action();
        }
        finally
        {
            EndActivity();
        }
    }

    private async Task<T?> RunActivityAsync<T>(string message, Func<Task<T?>> action)
    {
        BeginActivity(message);
        try
        {
            return await action();
        }
        finally
        {
            EndActivity();
        }
    }

    private void BeginBusy(string message)
    {
        _busyDepth++;
        BeginActivity(message);
    }

    private void BeginActivity(string message)
    {
        _activityDepth++;
        SetBusyMessage(message);
        UpdateActivityProgressVisibility();
    }

    private void SetBusyMessage(string message)
    {
        BusyText.Text = message;
        StatusText.Text = message;
    }

    private void EndBusy()
    {
        _busyDepth = Math.Max(0, _busyDepth - 1);
        if (_busyDepth == 0)
        {
            BusyOverlay.Visibility = Visibility.Collapsed;
        }
        EndActivity();
    }

    private void EndActivity()
    {
        _activityDepth = Math.Max(0, _activityDepth - 1);
        UpdateActivityProgressVisibility();
    }

    private void BeginRunActivity(string chatId, string message)
    {
        _runActivityDepthByChat[chatId] = _runActivityDepthByChat.TryGetValue(chatId, out var depth) ? depth + 1 : 1;
        UpdateChatRunningIndicator(chatId);
        if (_selectedChat?.Id == chatId)
        {
            SetBusyMessage(message);
        }
        UpdateActivityProgressVisibility();
    }

    private void EndRunActivity(string chatId)
    {
        if (_runActivityDepthByChat.TryGetValue(chatId, out var depth) && depth > 1)
        {
            _runActivityDepthByChat[chatId] = depth - 1;
        }
        else
        {
            _runActivityDepthByChat.Remove(chatId);
        }
        UpdateChatRunningIndicator(chatId);
        UpdateActivityProgressVisibility();
    }

    private void UpdateActivityProgressVisibility()
    {
        var hasSelectedRunActivity = _selectedChat is not null
            && (_runActivityDepthByChat.ContainsKey(_selectedChat.Id) || ActiveRunForChat(_selectedChat.Id) is not null);
        ActivityProgress.Visibility = _activityDepth > 0 || hasSelectedRunActivity
            ? Visibility.Visible
            : Visibility.Collapsed;
    }

    private async Task RefreshProjectsAsync()
    {
        await RefreshProjectsAsync(null);
    }

    private async Task RefreshProjectsAsync(string? preferredChatId)
    {
        var refreshGeneration = ++_selectionGeneration;
        SetChatRuntimeSettingsControlsEnabled(false);
        BeginProjectTreeLoading("プロジェクトを読み込み中...");
        var projectTreeLoadingEnded = false;
        var selectedProjectId = _selectedProject?.Id ?? _persistedSelectedProjectId;
        var selectedChatId = preferredChatId ?? _selectedChat?.Id ?? (selectedProjectId == _persistedSelectedProjectId ? _persistedSelectedChatId : null);
        var expandedProjectIds = GetExpandedProjectIds();
        expandedProjectIds.UnionWith(_persistedExpandedProjectIds);
        if (selectedProjectId is not null && selectedChatId is not null)
        {
            expandedProjectIds.Add(selectedProjectId);
        }
        _isRefreshingTree = true;
        try
        {
            using var projectListTimeout = new CancellationTokenSource(ProjectListLoadTimeout);
            var projects = OrderProjects(await _client.ListProjectsAsync(projectListTimeout.Token) ?? []);
            RememberSelectedChatHistory();
            _projectTree.Clear();
            _selectedProject = null;
            _selectedChat = null;
            ShowEmptyMessageCollection();
            UpdateCommandButtonState();
            foreach (var project in projects)
            {
                var projectItem = new ProjectTreeItem(project, expandedProjectIds.Contains(project.Id));
                _projectTree.Add(projectItem);
                if (project.Id == selectedProjectId)
                {
                    _selectedProject ??= project;
                }
            }
            if (_selectedProject is null && _projectTree.Count > 0)
            {
                selectedProjectId = null;
                selectedChatId = null;
                _selectedProject = _projectTree[0].Project;
            }
            UpdateCommandButtonState();
            UpdateRightPaneVisibility();
            await Dispatcher.Yield(DispatcherPriority.Background);
            EndProjectTreeLoading();
            projectTreeLoadingEnded = true;

            var selectedProjectItem = selectedProjectId is null
                ? null
                : _projectTree.FirstOrDefault(item => item.Project.Id == selectedProjectId);
            if (selectedProjectItem is not null && selectedChatId is not null)
            {
                await LoadProjectChatsAsync(selectedProjectItem, selectedChatId);
            }
            if (selectedProjectId is not null && selectedChatId is not null)
            {
                var selectedChatItem = _projectTree
                    .FirstOrDefault(item => item.Project.Id == selectedProjectId)?
                    .Chats
                    .FirstOrDefault(item => item.Chat.Id == selectedChatId);
                if (selectedChatItem is not null)
                {
                    _selectedProject = selectedChatItem.Project;
                    _selectedChat = selectedChatItem.Chat;
                }
            }
            await RestoreProjectTreeStateAsync(expandedProjectIds, selectedProjectId, selectedChatId);
            if (_selectedProject is ProjectDto restoredProject && _selectedChat is ChatDto restoredChat)
            {
                await LoadChatRuntimeSettingsAsync(restoredProject.Id, restoredChat.Id, refreshGeneration);
            }
            UpdateCommandButtonState();
            UpdateAutomationButtonState();
            UpdateRightPaneVisibility();
            if (selectedProjectId is null && selectedChatId is null && _projectTree.FirstOrDefault() is ProjectTreeItem firstProject)
            {
                await FocusProjectItemInTreeAsync(firstProject);
                SelectProjectWithoutLoading(firstProject.Project);
            }
            ApplySavedTabSelection();
            _hasCompletedInitialProjectRestore = true;
            SaveUiState();
            ScheduleRemotePrioritySync();
            _ = RefreshSelectedPaneContentAsync(_selectedProject?.Id, _selectedChat?.Id);
            _ = LoadProjectChatsForTreeInBackgroundAsync(selectedChatId, selectedProjectItem?.Project.Id);
        }
        finally
        {
            _isRefreshingTree = false;
            if (!projectTreeLoadingEnded)
            {
                EndProjectTreeLoading();
            }
        }
    }

    private async Task RefreshSelectedPaneContentAsync(string? projectId, string? chatId)
    {
        try
        {
            if (projectId is null || _selectedProject?.Id != projectId || _selectedChat?.Id != chatId)
            {
                return;
            }

            if (chatId is null)
            {
                _ = RefreshUsageCapacityAsync();
                await RefreshFilesAsync("");
                return;
            }

            await RefreshMessagesAsync();
            if (_selectedProject?.Id != projectId || _selectedChat?.Id != chatId)
            {
                return;
            }
            await RefreshFilesAsync("");
            if (_selectedProject?.Id != projectId || _selectedChat?.Id != chatId)
            {
                return;
            }
            await RefreshAutomationsAsync();
        }
        catch (Exception ex)
        {
            WritePerformanceLog("selected-pane-refresh-error", $"type={LogText(ex.GetType().Name)} message={LogText(ex.Message)}");
        }
    }

    private async Task RefreshProjectsAfterDaemonRestartAsync()
    {
        if (_projectTree.Count == 0)
        {
            await RefreshProjectsAsync();
            return;
        }

        var selectedProjectId = _selectedProject?.Id;
        var selectedChatId = _selectedChat?.Id;
        var expandedProjectIds = GetExpandedProjectIds();
        expandedProjectIds.UnionWith(_persistedExpandedProjectIds);
        using var projectListTimeout = new CancellationTokenSource(ProjectListLoadTimeout);
        var projects = OrderProjects(await _client.ListProjectsAsync(projectListTimeout.Token) ?? []);
        _isRefreshingTree = true;
        try
        {
            ApplyProjectsToTree(projects, expandedProjectIds);
            if (selectedProjectId is not null && FindProjectItem(selectedProjectId) is ProjectTreeItem selectedProjectItem)
            {
                _selectedProject = selectedProjectItem.Project;
                if (selectedChatId is not null)
                {
                    _selectedChat = selectedProjectItem.Chats
                        .FirstOrDefault(item => item.Chat.Id == selectedChatId)?
                        .Chat;
                }
            }
            else if (_selectedProject is not null)
            {
                RememberSelectedChatHistory();
                _selectedProject = null;
                _selectedChat = null;
                ShowEmptyMessageCollection();
                ClearAutomationContext();
            }
            UpdateCommandButtonState();
            UpdateAutomationButtonState();
            UpdateRightPaneVisibility();
            SaveUiState();
            _ = LoadProjectChatsForTreeInBackgroundAsync(null, null);
        }
        finally
        {
            _isRefreshingTree = false;
        }
    }

    private void ApplyProjectsToTree(IEnumerable<ProjectDto> projects, HashSet<string> expandedProjectIds)
    {
        var existingById = _projectTree
            .GroupBy(item => item.Project.Id)
            .ToDictionary(group => group.Key, group => group.First());
        var targetItems = new HashSet<ProjectTreeItem>();
        var targetIndex = 0;

        foreach (var project in projects)
        {
            if (!existingById.TryGetValue(project.Id, out var projectItem))
            {
                projectItem = new ProjectTreeItem(project, expandedProjectIds.Contains(project.Id));
                _projectTree.Insert(targetIndex, projectItem);
            }
            else
            {
                projectItem.SetProject(project);
                projectItem.IsExpanded = projectItem.IsExpanded || expandedProjectIds.Contains(project.Id);
                var currentIndex = _projectTree.IndexOf(projectItem);
                if (currentIndex < 0)
                {
                    _projectTree.Insert(targetIndex, projectItem);
                }
                else if (currentIndex != targetIndex)
                {
                    _projectTree.Move(currentIndex, targetIndex);
                }
            }
            targetItems.Add(projectItem);
            targetIndex++;
        }

        for (var index = _projectTree.Count - 1; index >= 0; index--)
        {
            if (!targetItems.Contains(_projectTree[index]))
            {
                _projectTree.RemoveAt(index);
            }
        }
    }

    private void BeginProjectTreeLoading(string message)
    {
        _treeLoadingDepth++;
        ProjectTreeLoadingText.Text = message;
        ProjectTreeLoadingOverlay.Visibility = Visibility.Visible;
        ProjectTree.IsEnabled = false;
        ProjectTree.Opacity = 0.55;
        UpdateRightPaneVisibility();
    }

    private void EndProjectTreeLoading()
    {
        _treeLoadingDepth = Math.Max(0, _treeLoadingDepth - 1);
        if (_treeLoadingDepth > 0)
        {
            return;
        }
        ProjectTreeLoadingOverlay.Visibility = Visibility.Collapsed;
        ProjectTree.IsEnabled = true;
        ProjectTree.Opacity = 1;
        UpdateRightPaneVisibility();
        if (_selectedProject is not null && _selectedChat is null)
        {
            _ = RefreshUsageCapacityAsync();
        }
    }

    private async Task<List<ChatDto>?> GetProjectChatsAsync(ProjectTreeItem projectItem, Task<List<ChatDto>?> task)
    {
        try
        {
            return await task;
        }
        catch (OperationCanceledException)
        {
            StatusText.Text = $"chat list timeout | {projectItem.Name}";
            return null;
        }
        catch (Exception ex)
        {
            StatusText.Text = $"chat list error | {projectItem.Name} | {ex.Message}";
            return null;
        }
    }

    private async Task LoadProjectChatsAsync(ProjectTreeItem projectItem, string? preferredChatId = null, bool sync = false, bool markUpdatedChats = false)
    {
        var projectId = projectItem.Project.Id;
        var version = _chatLoadVersions.TryGetValue(projectId, out var previousVersion) ? previousVersion + 1 : 1;
        _chatLoadVersions[projectId] = version;
        using var chatListTimeout = new CancellationTokenSource(ChatListLoadTimeout);
        var chats = await GetProjectChatsAsync(projectItem, _client.ListChatsAsync(projectId, sync, chatListTimeout.Token));
        if (chats is null)
        {
            return;
        }
        if (!_chatLoadVersions.TryGetValue(projectId, out var currentVersion) || currentVersion != version)
        {
            return;
        }

        ApplyProjectChats(projectItem, chats, preferredChatId, markUpdatedChats);
    }

    private void InvalidateProjectChatLoads(string projectId)
    {
        _chatLoadVersions[projectId] = _chatLoadVersions.TryGetValue(projectId, out var version)
            ? version + 1
            : 1;
    }

    private List<ChatDto> OrderChats(ProjectTreeItem projectItem, IEnumerable<ChatDto> chats)
    {
        var chatList = chats.ToList();
        if (!_persistedChatOrderIdsByProject.TryGetValue(projectItem.Project.Id, out var savedOrder) || savedOrder.Count == 0)
        {
            return chatList;
        }

        var order = savedOrder
            .Select((id, index) => new { id, index })
            .GroupBy(item => item.id, StringComparer.Ordinal)
            .ToDictionary(group => group.Key, group => group.First().index, StringComparer.Ordinal);
        return chatList
            .Select((chat, index) => new { chat, index })
            .OrderBy(item => order.ContainsKey(item.chat.Id) ? 1 : 0)
            .ThenBy(item => order.TryGetValue(item.chat.Id, out var savedIndex) ? savedIndex : item.index)
            .Select(item => item.chat)
            .ToList();
    }

    private void RememberChatOrder(ProjectTreeItem projectItem, IEnumerable<ChatDto> chats)
    {
        _persistedChatOrderIdsByProject[projectItem.Project.Id] = chats
            .Select(chat => chat.Id)
            .Distinct(StringComparer.Ordinal)
            .ToList();
    }

    private void RememberVisibleChatOrder(ProjectTreeItem projectItem, IEnumerable<ChatDto> visibleChats)
    {
        var visibleIds = visibleChats
            .Select(chat => chat.Id)
            .Distinct(StringComparer.Ordinal)
            .ToList();
        if (visibleIds.Count == 0)
        {
            return;
        }

        if (!_persistedChatOrderIdsByProject.TryGetValue(projectItem.Project.Id, out var savedOrder) || savedOrder.Count == 0)
        {
            _persistedChatOrderIdsByProject[projectItem.Project.Id] = visibleIds;
            return;
        }

        var visibleIdSet = visibleIds.ToHashSet(StringComparer.Ordinal);
        var remainingIds = savedOrder.Where(chatId => !visibleIdSet.Contains(chatId)).ToList();
        var nextVisibleIndex = 0;
        var nextRemainingIndex = 0;
        var mergedOrder = new List<string>(Math.Max(savedOrder.Count, visibleIds.Count));
        foreach (var chatId in savedOrder)
        {
            if (visibleIdSet.Contains(chatId))
            {
                if (nextVisibleIndex < visibleIds.Count)
                {
                    mergedOrder.Add(visibleIds[nextVisibleIndex++]);
                }
            }
            else
            {
                mergedOrder.Add(remainingIds[nextRemainingIndex++]);
            }
        }
        while (nextVisibleIndex < visibleIds.Count)
        {
            mergedOrder.Add(visibleIds[nextVisibleIndex++]);
        }

        _persistedChatOrderIdsByProject[projectItem.Project.Id] = mergedOrder;
    }

    private void ApplyProjectChats(ProjectTreeItem projectItem, IEnumerable<ChatDto> chats, string? preferredChatId, bool markUpdatedChats = false)
    {
        var previousChatIds = projectItem.Chats.Select(item => item.Chat.Id).ToArray();
        var orderedChats = OrderChats(projectItem, chats).ToList();
        RememberChatOrder(projectItem, orderedChats);
        var visibleChats = orderedChats.Where(ChatMatchesFilter).ToList();
        var parentByThread = visibleChats.GroupBy(chat => chat.CodexSessionId ?? chat.Id, StringComparer.Ordinal)
            .ToDictionary(group => group.Key, group => group.First().Id, StringComparer.Ordinal);
        var children = visibleChats.Where(chat => chat.ParentThreadId is not null && parentByThread.TryGetValue(chat.ParentThreadId, out var parentId) && parentId != chat.Id)
            .GroupBy(chat => parentByThread[chat.ParentThreadId!])
            .ToDictionary(group => group.Key, group => group.ToList(), StringComparer.Ordinal);
        var nestedIds = children.SelectMany(group => group.Value).Select(chat => chat.Id).ToHashSet(StringComparer.Ordinal);
        var groupedChats = new List<(ChatDto Chat, string? ParentId, int Depth)>();
        var visited = new HashSet<string>(StringComparer.Ordinal);
        void AddWithChildren(ChatDto chat, string? parentId, int depth)
        {
            if (!visited.Add(chat.Id)) return;
            groupedChats.Add((chat, parentId, depth));
            if (children.TryGetValue(chat.Id, out var nested))
                foreach (var child in nested) AddWithChildren(child, chat.Id, depth + 1);
        }
        foreach (var chat in visibleChats.Where(chat => !nestedIds.Contains(chat.Id))) AddWithChildren(chat, null, 0);
        foreach (var chat in visibleChats) AddWithChildren(chat, null, 0);
        var existingById = projectItem.Chats
            .GroupBy(item => item.Chat.Id)
            .ToDictionary(group => group.Key, group => group.First());
        var targetItems = new HashSet<ChatTreeItem>();
        var targetIndex = 0;

        foreach (var (chat, parentId, depth) in groupedChats)
        {
            if (!ChatMatchesFilter(chat))
            {
                continue;
            }
            existingById.TryGetValue(chat.Id, out var existingChatItem);
            _latestMessageVersionsByChat.TryGetValue(chat.Id, out var previousMessageVersion);
            if (previousMessageVersion is null || string.CompareOrdinal(chat.LatestMessageVersion, previousMessageVersion) > 0)
            {
                _latestMessageVersionsByChat[chat.Id] = chat.LatestMessageVersion;
            }
            ChatTreeItem chatItem;
            if (existingChatItem is null)
            {
                chatItem = new ChatTreeItem(projectItem.Project, chat);
                projectItem.Chats.Insert(targetIndex, chatItem);
            }
            else
            {
                chatItem = existingChatItem;
                var oldThreadId = chatItem.Chat.CodexSessionId;
                if (oldThreadId is not null && chat.CodexSessionId is not null
                    && !string.Equals(oldThreadId, chat.CodexSessionId, StringComparison.Ordinal))
                {
                    RemoveChatHistoryCache(ChatHistoryCacheKey(projectItem.Project.Id, chat.Id));
                    _chatsWithUnloadedHistory.Remove((projectItem.Project.Id, chat.Id));
                    if (_selectedProject?.Id == projectItem.Project.Id && _selectedChat?.Id == chat.Id)
                    {
                        _selectedChat = chat;
                        ShowEmptyMessageCollection();
                        _ = RefreshMessagesAsync();
                        _ = RefreshChatHistorySizeAsync();
                    }
                }
                chatItem.SetChat(chat);
                var currentIndex = projectItem.Chats.IndexOf(chatItem);
                if (currentIndex < 0)
                {
                    projectItem.Chats.Insert(targetIndex, chatItem);
                }
                else if (currentIndex != targetIndex)
                {
                    projectItem.Chats.Move(currentIndex, targetIndex);
                }
            }
            chatItem.HasUnloadedHistory = _chatsWithUnloadedHistory.Contains((projectItem.Project.Id, chat.Id));
            chatItem.SubagentParentChatId = parentId;
            chatItem.SubagentDepth = depth;
            chatItem.IsRunning = IsChatRunning(chat.Id);
            if (markUpdatedChats
                && previousMessageVersion is not null
                && string.CompareOrdinal(chat.LatestMessageVersion, previousMessageVersion) > 0
                && !string.Equals(chat.LatestMessageVersion.Split('\n').Last(), previousMessageVersion.Split('\n').Last(), StringComparison.Ordinal))
            {
                MarkChatUnreadIfConversationNotVisible(projectItem.Project.Id, chat.Id);
            }
            targetItems.Add(chatItem);
            if (_selectedProject?.Id == projectItem.Project.Id && _selectedChat?.Id == chat.Id)
            {
                _selectedProject = projectItem.Project;
                _selectedChat = chat;
            }
            else if (_selectedChat is null && chat.Id == preferredChatId)
            {
                _selectedProject = projectItem.Project;
                _selectedChat = chat;
            }
            targetIndex++;
        }

        for (var index = projectItem.Chats.Count - 1; index >= 0; index--)
        {
            var existingItem = projectItem.Chats[index];
            if (!targetItems.Contains(existingItem) && !IsChatRunning(existingItem.Chat.Id))
            {
                projectItem.Chats.RemoveAt(index);
            }
        }
        UpdateSubagentVisibility(projectItem);
        projectItem.IsRunning = IsProjectRunning(projectItem.Project.Id);
        if (!previousChatIds.SequenceEqual(projectItem.Chats.Select(item => item.Chat.Id), StringComparer.Ordinal))
        {
            ScheduleRemotePrioritySync();
        }
    }

    private void UpdateSubagentVisibility(ProjectTreeItem project)
    {
        var ids = project.Chats.Select(item => item.Chat.Id).ToHashSet(StringComparer.Ordinal);
        var parents = project.Chats.Select(item => item.SubagentParentChatId).OfType<string>().ToHashSet(StringComparer.Ordinal);
        var hidden = new Dictionary<string, bool>(StringComparer.Ordinal);
        // The display graph is acyclic; depth order also works just after drag/drop.
        foreach (var item in project.Chats.OrderBy(item => item.SubagentDepth))
        {
            item.HasSubagents = parents.Contains(item.Chat.Id);
            item.AreSubagentsExpanded = !_collapsedSubagentParentIds.Contains(item.Chat.Id);
            item.IsHiddenBySubagentCollapse = item.SubagentParentChatId is { } parentId
                && ids.Contains(parentId)
                && (_collapsedSubagentParentIds.Contains(parentId) || hidden.GetValueOrDefault(parentId));
            hidden[item.Chat.Id] = item.IsHiddenBySubagentCollapse;
        }
    }

    private void ToggleSubagents_Click(object sender, RoutedEventArgs e)
    {
        if (sender is not System.Windows.Controls.Primitives.ToggleButton { Tag: ChatTreeItem item }
            || !item.HasSubagents || FindProjectItem(item.Project.Id) is not { } project)
            return;
        if (!_collapsedSubagentParentIds.Add(item.Chat.Id))
            _collapsedSubagentParentIds.Remove(item.Chat.Id);
        UpdateSubagentVisibility(project);
        SaveUiState();
        e.Handled = true;
    }

    private async Task LoadProjectChatsForTreeAsync(string? preferredChatId, string? skipProjectId = null, bool sync = false, bool markUpdatedChats = false)
    {
        using var gate = new SemaphoreSlim(6);
        var tasks = _projectTree
            .Where(projectItem => projectItem.Project.Id != skipProjectId)
            .Select(async projectItem =>
            {
                await gate.WaitAsync();
                try
                {
                    await LoadProjectChatsAsync(projectItem, preferredChatId, sync, markUpdatedChats);
                }
                finally
                {
                    gate.Release();
                }
            })
            .ToArray();
        await Task.WhenAll(tasks);
    }

    private async Task LoadProjectChatsForTreeInBackgroundAsync(string? preferredChatId, string? skipProjectId = null)
    {
        try
        {
            await LoadProjectChatsForTreeAsync(null, skipProjectId);
            await LoadProjectChatsForTreeAsync(null, null, sync: true);
        }
        catch (Exception ex)
        {
            WritePerformanceLog("background-chat-list-error", $"type={LogText(ex.GetType().Name)} message={LogText(ex.Message)}");
        }
    }

    private bool ChatMatchesFilter(ChatDto chat)
    {
        var filter = ChatFilterBox.Text.Trim();
        return filter.Length == 0 || chat.Title.Contains(filter, StringComparison.CurrentCultureIgnoreCase);
    }

    private async Task RefreshCurrentProjectAsync()
    {
        await RefreshCurrentProjectAsync(null);
    }

    private async Task RefreshCurrentProjectAsync(string? preferredChatId)
    {
        if (_selectedProject is null)
        {
            return;
        }
        var selectedProjectId = _selectedProject.Id;
        await RefreshProjectsAsync(preferredChatId);
        _selectedProject ??= _projectTree.FirstOrDefault(item => item.Project.Id == selectedProjectId)?.Project;
    }

    private ProjectTreeItem AddProjectToTree(ProjectDto project, bool isExpanded)
    {
        var existing = FindProjectItem(project.Id);
        if (existing is not null)
        {
            existing.IsExpanded = isExpanded || existing.IsExpanded;
            return existing;
        }

        var item = new ProjectTreeItem(project, isExpanded);
        _projectTree.Insert(0, item);
        _persistedProjectOrderIds.Remove(project.Id);
        _persistedProjectOrderIds.Insert(0, project.Id);
        if (isExpanded)
        {
            _persistedExpandedProjectIds.Add(project.Id);
        }
        SaveUiState();
        ScheduleRemotePrioritySync();
        return item;
    }

    private ProjectTreeItem AddPendingProjectToTree(ProjectDto project)
    {
        var item = new ProjectTreeItem(project, isExpanded: true) { IsPending = true };
        _projectTree.Insert(0, item);
        return item;
    }

    private ProjectTreeItem ReplacePendingProject(ProjectTreeItem pendingItem, ProjectDto project)
    {
        pendingItem.SetProject(project);
        pendingItem.IsExpanded = true;
        _persistedProjectOrderIds.Remove(project.Id);
        _persistedProjectOrderIds.Insert(0, project.Id);
        _persistedExpandedProjectIds.Add(project.Id);
        SaveUiState();
        ScheduleRemotePrioritySync();
        return pendingItem;
    }

    private static string ProjectNameFromPath(string path)
    {
        var normalized = path.TrimEnd('/', '\\');
        if (normalized.Length == 0)
        {
            return path;
        }
        var name = Path.GetFileName(normalized);
        return string.IsNullOrWhiteSpace(name) ? normalized : name;
    }

    private async Task RemoveProjectFromTreeAsync(string projectId)
    {
        var removedIndex = _projectTree.ToList().FindIndex(item => item.Project.Id == projectId);
        if (removedIndex < 0)
        {
            return;
        }

        var removedWasSelected = _selectedProject?.Id == projectId;
        if (removedWasSelected)
        {
            RememberSelectedChatHistory();
        }
        foreach (var chatId in _projectTree[removedIndex].Chats.Select(item => item.Chat.Id))
        {
            _composerDraftsByChat.Remove(chatId);
        }
        _newChatComposerDraftsByProject.Remove(projectId);
        _projectTree.RemoveAt(removedIndex);
        foreach (var key in _chatHistoryCache
                     .Where(pair => pair.Value.ProjectId == projectId)
                     .Select(pair => pair.Key)
                     .ToList())
        {
            RemoveChatHistoryCache(key);
        }
        _persistedExpandedProjectIds.Remove(projectId);
        _persistedProjectOrderIds.Remove(projectId);
        _persistedChatOrderIdsByProject.Remove(projectId);
        if (!removedWasSelected)
        {
            SaveUiState();
            ScheduleRemotePrioritySync();
            return;
        }

        _selectedProject = null;
        _selectedChat = null;
        ShowEmptyMessageCollection();
        _files.Clear();
        var nextItem = _projectTree.Count == 0
            ? null
            : _projectTree[Math.Min(removedIndex, _projectTree.Count - 1)];
        if (nextItem is not null)
        {
            await SelectProjectInTreeAsync(nextItem.Project.Id);
        }
        else
        {
            UpdateCommandButtonState();
            UpdateRightPaneVisibility();
        }
        SaveUiState();
        ScheduleRemotePrioritySync();
    }

    private HashSet<string> GetExpandedProjectIds()
    {
        return _projectTree.Where(item => item.IsExpanded).Select(item => item.Project.Id).ToHashSet();
    }

    private List<ProjectDto> OrderProjects(List<ProjectDto> projects)
    {
        if (_persistedProjectOrderIds.Count == 0)
        {
            return projects;
        }

        var order = _persistedProjectOrderIds
            .Select((id, index) => new { id, index })
            .ToDictionary(item => item.id, item => item.index);
        return projects
            .Select((project, index) => new { project, index })
            .OrderBy(item => order.TryGetValue(item.project.Id, out var savedIndex) ? savedIndex : int.MaxValue)
            .ThenBy(item => item.index)
            .Select(item => item.project)
            .ToList();
    }

    private async Task RestoreProjectTreeStateAsync(HashSet<string> expandedProjectIds, string? selectedProjectId, string? selectedChatId)
    {
        for (var attempt = 0; attempt < 3; attempt++)
        {
            await Dispatcher.InvokeAsync(() =>
            {
                _suppressTreeSelectionChanged = true;
                try
                {
                    ProjectTree.UpdateLayout();
                    foreach (var projectItem in _projectTree)
                    {
                        if (ProjectTree.ItemContainerGenerator.ContainerFromItem(projectItem) is not TreeViewItem container)
                        {
                            continue;
                        }

                        container.IsExpanded = projectItem.IsExpanded;
                        if (projectItem.Project.Id == selectedProjectId && selectedChatId is null)
                        {
                            container.IsSelected = true;
                            container.Focus();
                        }

                        if (projectItem.Project.Id != selectedProjectId || selectedChatId is null)
                        {
                            continue;
                        }

                        projectItem.IsExpanded = true;
                        container.IsExpanded = true;
                        container.UpdateLayout();
                        foreach (var chatItem in projectItem.Chats)
                        {
                            if (chatItem.Chat.Id == selectedChatId && container.ItemContainerGenerator.ContainerFromItem(chatItem) is TreeViewItem chatContainer)
                            {
                                chatContainer.IsSelected = true;
                                chatContainer.Focus();
                                break;
                            }
                        }
                    }
                }
                finally
                {
                    _suppressTreeSelectionChanged = false;
                }
            }, DispatcherPriority.Loaded);
        }

        if (selectedProjectId is null)
        {
            return;
        }
        if (selectedChatId is not null)
        {
            var selectedProject = _projectTree.FirstOrDefault(item => item.Project.Id == selectedProjectId);
            var selectedChat = selectedProject?.Chats.FirstOrDefault(item => item.Chat.Id == selectedChatId);
            if (selectedChat is not null)
            {
                await SelectTreeItemAsync(selectedChat);
                return;
            }
        }
        if (_projectTree.FirstOrDefault(item => item.Project.Id == selectedProjectId) is ProjectTreeItem projectItem)
        {
            await SelectTreeItemAsync(projectItem);
        }
    }

    private async void ProjectTreeItem_Expanded(object sender, RoutedEventArgs e)
    {
        if (_isRefreshingTree)
        {
            return;
        }

        if (e.OriginalSource is TreeViewItem { DataContext: ProjectTreeItem item })
        {
            item.IsExpanded = true;
            _persistedExpandedProjectIds.Add(item.Project.Id);
            SaveUiState();
            await LoadProjectChatsAsync(item);
        }
    }

    private void ProjectTreeItem_Collapsed(object sender, RoutedEventArgs e)
    {
        if (_isRefreshingTree)
        {
            return;
        }

        if (e.OriginalSource is TreeViewItem { DataContext: ProjectTreeItem item })
        {
            item.IsExpanded = false;
            _persistedExpandedProjectIds.Remove(item.Project.Id);
            SaveUiState();
        }
    }

    private void LoadUiState()
    {
        _isLoadingUiState = true;
        try
        {
            if (!File.Exists(_uiStatePath))
            {
                return;
            }

            var state = JsonSerializer.Deserialize<UiState>(File.ReadAllText(_uiStatePath), _json);
            _remoteSyncEnabled = state is not null &&
                RemoteSyncFeature.Configuration?.RestoreEnabled(state.CloudSyncEnabled, state.CloudSyncIdentity) == true;
            _persistedExpandedProjectIds.Clear();
            foreach (var projectId in state?.ExpandedProjectIds ?? [])
            {
                _persistedExpandedProjectIds.Add(projectId);
            }
            _collapsedSubagentParentIds.Clear();
            _collapsedSubagentParentIds.UnionWith(state?.CollapsedSubagentParentIds ?? []);
            _persistedProjectOrderIds.Clear();
            foreach (var projectId in state?.ProjectOrderIds ?? [])
            {
                _persistedProjectOrderIds.Add(projectId);
            }
            _persistedChatOrderIdsByProject.Clear();
            foreach (var pair in state?.ChatOrderIdsByProject ?? [])
            {
                _persistedChatOrderIdsByProject[pair.Key] = (pair.Value ?? [])
                    .Where(chatId => !string.IsNullOrWhiteSpace(chatId))
                    .Distinct(StringComparer.Ordinal)
                    .ToList();
            }
            _textSizeSetting = NormalizeTextSize(state?.TextSize);
            ApplyTextSizeSetting(_textSizeSetting);
            _composerSendKey = ComposerSendKey.Normalize(state?.ComposerSendKey);
            UpdateComposerSendKeyHints();
            _codexHomeMode = NormalizeCodexHomeMode(state?.CodexHomeMode) ?? DefaultCodexHomeMode();
            _wrapFileText = state?.WrapFileText ?? false;
            _persistedSelectedProjectId = string.IsNullOrWhiteSpace(state?.SelectedProjectId) ? null : state.SelectedProjectId;
            _persistedSelectedChatId = string.IsNullOrWhiteSpace(state?.SelectedChatId) ? null : state.SelectedChatId;
            _persistedSelectedTab = NormalizeMainTabName(state?.SelectedTab);
            _persistedSelectedTabsByChat.Clear();
            foreach (var pair in state?.SelectedTabsByChat ?? [])
            {
                if (!string.IsNullOrWhiteSpace(pair.Key) && NormalizeMainTabName(pair.Value) is { } tab)
                {
                    _persistedSelectedTabsByChat[pair.Key] = tab;
                }
            }
            if (_persistedSelectedChatId is { } legacySelectedChatId
                && !_persistedSelectedTabsByChat.ContainsKey(legacySelectedChatId)
                && _persistedSelectedTab is { } legacySelectedTab)
            {
                _persistedSelectedTabsByChat[legacySelectedChatId] = legacySelectedTab;
            }
            _composerDraftsByChat.Clear();
            foreach (var pair in state?.ComposerDraftsByChat ?? [])
            {
                if (!string.IsNullOrWhiteSpace(pair.Key) && !string.IsNullOrEmpty(pair.Value))
                {
                    _composerDraftsByChat[pair.Key] = pair.Value;
                }
            }
            _newChatComposerDraftsByProject.Clear();
            foreach (var pair in state?.NewChatComposerDraftsByProject ?? [])
            {
                if (!string.IsNullOrWhiteSpace(pair.Key) && !string.IsNullOrEmpty(pair.Value))
                {
                    _newChatComposerDraftsByProject[pair.Key] = pair.Value;
                }
            }
            ApplyFileTextWrapping();
            ApplyWindowPlacement(state?.Window);
            ApplyTreePaneWidth(state?.TreePaneWidth);
        }
        catch (Exception ex)
        {
            WritePerformanceLog("ui-state-load-error", $"type={LogText(ex.GetType().Name)} message={LogText(ex.Message)}");
            _persistedExpandedProjectIds.Clear();
            _collapsedSubagentParentIds.Clear();
            _persistedProjectOrderIds.Clear();
            _persistedChatOrderIdsByProject.Clear();
            _textSizeSetting = "small";
            ApplyTextSizeSetting(_textSizeSetting);
            _composerSendKey = "unavailable";
            UpdateComposerSendKeyHints();
            _codexHomeMode = DefaultCodexHomeMode();
            _wrapFileText = false;
            _persistedSelectedProjectId = null;
            _persistedSelectedChatId = null;
            _persistedSelectedTab = null;
            _persistedSelectedTabsByChat.Clear();
            _composerDraftsByChat.Clear();
            _newChatComposerDraftsByProject.Clear();
            ApplyFileTextWrapping();
        }
        finally
        {
            _isLoadingUiState = false;
        }
    }

    private void SaveUiState()
    {
        if (_isLoadingUiState)
        {
            return;
        }
        var selectedProjectId = _selectedProject?.Id ?? (!_hasCompletedInitialProjectRestore ? _persistedSelectedProjectId : null);
        var selectedChatId = _selectedChat?.Id ?? (!_hasCompletedInitialProjectRestore ? _persistedSelectedChatId : null);
        var selectedTab = CurrentMainTabName();
        if (!_hasCompletedInitialProjectRestore && _selectedProject is null && _persistedSelectedTab is not null)
        {
            selectedTab = _persistedSelectedTab;
        }
        else if (_selectedChat is { } selectedChat)
        {
            _persistedSelectedTabsByChat[selectedChat.Id] = selectedTab;
        }
        else if (_selectedProject is not null)
        {
            _persistedSelectedTab = selectedTab;
        }
        _persistedSelectedProjectId = selectedProjectId;
        _persistedSelectedChatId = selectedChatId;
        Directory.CreateDirectory(Path.GetDirectoryName(_uiStatePath)!);
        if (_projectTree.Count > 0)
        {
            _persistedProjectOrderIds.Clear();
            _persistedProjectOrderIds.AddRange(_projectTree.Select(item => item.Project.Id));
        }
        var chatOrderIdsByProject = _persistedChatOrderIdsByProject
            .ToDictionary(pair => pair.Key, pair => pair.Value.ToList(), StringComparer.Ordinal);
        var state = new UiState(
            _persistedExpandedProjectIds.OrderBy(id => id).ToList(),
            _persistedProjectOrderIds.ToList(),
            CaptureWindowPlacement(),
            _textSizeSetting,
            _wrapFileText,
            CaptureTreePaneWidth(),
            _codexHomeMode,
            selectedProjectId,
            selectedChatId,
            _persistedSelectedTab,
            chatOrderIdsByProject,
            _persistedSelectedTabsByChat.ToDictionary(pair => pair.Key, pair => pair.Value, StringComparer.Ordinal),
            _composerDraftsByChat.ToDictionary(pair => pair.Key, pair => pair.Value, StringComparer.Ordinal),
            _newChatComposerDraftsByProject.ToDictionary(pair => pair.Key, pair => pair.Value, StringComparer.Ordinal),
            _remoteSyncEnabled,
            RemoteSyncFeature.IsEnabled ? RemoteSyncFeature.Configuration!.Identity : null,
            _composerSendKey,
            _collapsedSubagentParentIds.OrderBy(id => id, StringComparer.Ordinal).ToList());
        File.WriteAllText(_uiStatePath, JsonSerializer.Serialize(state, _json));
    }

    private WindowPlacementState CaptureWindowPlacement()
    {
        var bounds = WindowState == WindowState.Normal ? new Rect(Left, Top, Width, Height) : RestoreBounds;
        return new WindowPlacementState(
            bounds.Left,
            bounds.Top,
            bounds.Width,
            bounds.Height,
            WindowState == WindowState.Maximized);
    }

    private void ApplyWindowPlacement(WindowPlacementState? state)
    {
        if (state is null)
        {
            return;
        }
        if (state.Width >= MinWidth)
        {
            Width = state.Width;
        }
        if (state.Height >= MinHeight)
        {
            Height = state.Height;
        }
        if (IsReasonableScreenCoordinate(state.Left, state.Top))
        {
            Left = state.Left;
            Top = state.Top;
            WindowStartupLocation = WindowStartupLocation.Manual;
        }
        WindowState = state.IsMaximized ? WindowState.Maximized : WindowState.Normal;
    }

    private double CaptureTreePaneWidth()
    {
        var width = TreePaneColumn.ActualWidth > 0 ? TreePaneColumn.ActualWidth : TreePaneColumn.Width.Value;
        return Math.Clamp(width, TreePaneColumn.MinWidth, Math.Max(TreePaneColumn.MinWidth, ActualWidth - 260));
    }

    private void ApplyTreePaneWidth(double? width)
    {
        if (width is not { } value || double.IsNaN(value) || double.IsInfinity(value))
        {
            return;
        }

        var maxWidth = Math.Max(TreePaneColumn.MinWidth, SystemParameters.WorkArea.Width - 260);
        TreePaneColumn.Width = new GridLength(Math.Clamp(value, TreePaneColumn.MinWidth, maxWidth), GridUnitType.Pixel);
    }

    private void MainGridSplitter_DragCompleted(object sender, System.Windows.Controls.Primitives.DragCompletedEventArgs e)
    {
        SaveUiState();
    }

    private string CurrentMainTabName()
    {
        if (ReferenceEquals(MainTabs.SelectedItem, FilesTab))
        {
            return "files";
        }
        if (ReferenceEquals(MainTabs.SelectedItem, AutomationTab))
        {
            return "automation";
        }
        if (ReferenceEquals(MainTabs.SelectedItem, DiagnosticsTab))
        {
            return "diagnostics";
        }
        return "conversation";
    }

    private static string? NormalizeMainTabName(string? value)
    {
        return value is "conversation" or "files" or "automation" or "diagnostics" ? value : null;
    }

    private void ApplySavedTabSelection()
    {
        var tab = _selectedChat is { } selectedChat
            ? _persistedSelectedTabsByChat.TryGetValue(selectedChat.Id, out var selectedChatTab)
                ? NormalizeMainTabName(selectedChatTab) ?? "conversation"
                : "conversation"
            : NormalizeMainTabName(_persistedSelectedTab) ?? "conversation";
        if (tab == "automation" && _selectedChat is null)
        {
            tab = "conversation";
        }
        MainTabs.SelectedItem = tab switch
        {
            "files" => FilesTab,
            "automation" => AutomationTab,
            "diagnostics" => DiagnosticsTab,
            _ => ConversationTab
        };
    }

    private void RememberCurrentTabSelection()
    {
        var tab = CurrentMainTabName();
        if (_selectedChat is { } selectedChat)
        {
            _persistedSelectedTabsByChat[selectedChat.Id] = tab;
        }
        else if (_selectedProject is not null)
        {
            _persistedSelectedTab = tab;
        }
    }

    private static bool IsReasonableScreenCoordinate(double left, double top)
    {
        return left > -10000
            && top > -10000
            && left < SystemParameters.VirtualScreenLeft + SystemParameters.VirtualScreenWidth
            && top < SystemParameters.VirtualScreenTop + SystemParameters.VirtualScreenHeight;
    }

    private void PersistExpandedStateFromTree()
    {
        SaveUiState();
    }

    private void Settings_Click(object sender, RoutedEventArgs e)
    {
        ShowSettingsWindow();
    }

    private void TextSizeRadio_Checked(object sender, RoutedEventArgs e)
    {
        if (sender is not RadioButton { Tag: string size })
        {
            return;
        }
        _textSizeSetting = NormalizeTextSize(size);
        ApplyTextSizeSetting(_textSizeSetting);
        SaveUiState();
    }

    private void ApplyTextSizeSetting(string size)
    {
        FontSize = size switch
        {
            "large" => 16,
            "medium" => 14,
            _ => 12
        };
    }

    private void FileWrapCheckBox_Changed(object sender, RoutedEventArgs e)
    {
        if (_isLoadingUiState || !FileWrapCheckBox.IsEnabled)
        {
            return;
        }

        _wrapFileText = FileWrapCheckBox.IsChecked == true;
        ApplyFileTextWrapping();
        SaveUiState();
    }

    private void ApplyFileTextWrapping()
    {
        if (FileContentBox is null || FileWrapCheckBox is null)
        {
            return;
        }

        FileWrapCheckBox.IsChecked = _wrapFileText;
        FileContentBox.TextWrapping = _wrapFileText ? TextWrapping.Wrap : TextWrapping.NoWrap;
        FileContentBox.HorizontalScrollBarVisibility = _wrapFileText ? ScrollBarVisibility.Disabled : ScrollBarVisibility.Auto;
    }

    private static string NormalizeTextSize(string? value)
    {
        return value is "medium" or "large" ? value : "small";
    }

    private static string? NormalizeCodexHomeMode(string? value)
    {
        return value is "windows" or "wsl" ? value : null;
    }

    private static string DefaultCodexHomeMode()
    {
        var path = WindowsCodexHomePath();
        return !string.IsNullOrWhiteSpace(path) && Directory.Exists(path)
            ? "windows"
            : "wsl";
    }

    private static string WindowsCodexHomePath()
    {
        if (InstallationProfile.IsIsolatedTrial)
            return Path.Combine(InstallationProfile.WindowsStateDirectory, "codex-home");
        var windowsHome = Environment.GetFolderPath(Environment.SpecialFolder.UserProfile);
        return string.IsNullOrWhiteSpace(windowsHome) ? "" : Path.Combine(windowsHome, ".codex");
    }

    private void ShowSettingsWindow()
    {
        var dialog = new Window
        {
            Owner = this,
            Title = "設定",
            Width = 440,
            Height = 470,
            MinWidth = 320,
            MinHeight = 220,
            WindowStartupLocation = WindowStartupLocation.CenterOwner,
            ResizeMode = ResizeMode.NoResize,
            FontSize = FontSize
        };
        var panel = new DockPanel { Margin = new Thickness(14) };
        var close = new Button { Content = "閉じる", IsDefault = true, MinWidth = 80 };
        close.Click += (_, _) => dialog.Close();
        var buttons = new StackPanel { Orientation = Orientation.Horizontal, HorizontalAlignment = System.Windows.HorizontalAlignment.Right };
        buttons.Children.Add(close);
        DockPanel.SetDock(buttons, Dock.Bottom);
        panel.Children.Add(buttons);

        var content = new StackPanel();
        content.Children.Add(new TextBlock { Text = "文字サイズ", FontWeight = FontWeights.SemiBold, Margin = new Thickness(0, 0, 0, 8) });
        var choices = new StackPanel { Orientation = Orientation.Horizontal };
        foreach (var (label, value) in new[] { ("小", "small"), ("中", "medium"), ("大", "large") })
        {
            var radio = new RadioButton
            {
                Content = label,
                Tag = value,
                GroupName = "AppTextSize",
                IsChecked = _textSizeSetting == value,
                Margin = new Thickness(0, 0, 16, 0)
            };
            radio.Checked += TextSizeRadio_Checked;
            choices.Children.Add(radio);
        }
        content.Children.Add(choices);
        content.Children.Add(new TextBlock { Text = "メッセージの送信キー", FontWeight = FontWeights.SemiBold, Margin = new Thickness(0, 18, 0, 8) });
        var sendKeyChoices = new StackPanel();
        TextBlock? sendKeyError = null;
        foreach (var (label, value) in new[]
        {
            ("Ctrl+Enterで送信（Enterで改行）", ComposerSendKey.CtrlEnter),
            ("Enterで送信（Shift+Enterで改行）", ComposerSendKey.Enter)
        })
        {
            var radio = new RadioButton { Content = label, Tag = value, GroupName = "ComposerSendKey", IsChecked = _composerSendKey == value, Margin = new Thickness(0, 0, 0, 6) };
            radio.Checked += (_, _) =>
            {
                _composerSendKey = value;
                UpdateComposerSendKeyHints();
                SaveUiState();
                if (sendKeyError is not null) sendKeyError.Visibility = Visibility.Collapsed;
            };
            sendKeyChoices.Children.Add(radio);
        }
        content.Children.Add(sendKeyChoices);
        if (_composerSendKey is not (ComposerSendKey.CtrlEnter or ComposerSendKey.Enter))
        {
            sendKeyError = new TextBlock { Text = "送信キー設定が不正です。上のいずれかを選んでください。", TextWrapping = TextWrapping.Wrap };
            content.Children.Add(sendKeyError);
        }
        content.Children.Add(new TextBlock { Text = "CODEX_HOME", FontWeight = FontWeights.SemiBold, Margin = new Thickness(0, 18, 0, 8) });
        var codexChoices = new StackPanel();
        foreach (var (label, value, description) in new[]
        {
            ("Windows側 .codex", "windows", WindowsCodexHomePath()),
            ("WSL側 .codex", "wsl", "$HOME/.codex")
        })
        {
            var radio = new RadioButton
            {
                Content = $"{label}  {description}",
                Tag = value,
                GroupName = "CodexHomeMode",
                IsChecked = _codexHomeMode == value,
                Margin = new Thickness(0, 0, 0, 6)
            };
            radio.Checked += CodexHomeModeRadio_Checked;
            codexChoices.Children.Add(radio);
        }
        content.Children.Add(codexChoices);
        if (InstallationProfile.IsWindowsOnly)
        {
            codexChoices.Children.Clear();
            codexChoices.Children.Add(new TextBlock { Text = "Windows単体構成: windows-only-runtime.json で設定", TextWrapping = TextWrapping.Wrap });
        }
        {
            content.Children.Add(new TextBlock { Text = "クラウド同期設定", FontWeight = FontWeights.SemiBold, Margin = new Thickness(0, 18, 0, 8) });
            content.Children.Add(new TextBlock
            {
                Text = RemoteSyncFeature.ConfigurationError ?? (RemoteSyncFeature.IsEnabled
                    ? "同期先は cloud-sync.json で設定されています。オンにすると、このPCの会話をクラウドへ同期します。"
                    : "同期機能を使うには、実行用フォルダーに cloud-sync.json を設定してアプリを再起動してください。"),
                TextWrapping = TextWrapping.Wrap,
                Margin = new Thickness(0, 0, 0, 8)
            });
            var remoteStatus = new TextBlock
            {
                Text = _remoteAgent.IsRunning ? "同期中" : (_remoteSyncEnabled ? "認証・同期の準備待ち" : "同期オフ"),
                TextWrapping = TextWrapping.Wrap,
                Margin = new Thickness(0, 0, 0, 8)
            };
            content.Children.Add(remoteStatus);
            var remoteToggle = new CheckBox
            {
                Content = "クラウド同期をオンにする",
                IsChecked = _remoteSyncEnabled,
                IsEnabled = RemoteSyncFeature.IsEnabled,
                Margin = new Thickness(0, 0, 0, 8)
            };
            content.Children.Add(remoteToggle);
            var remoteButton = new Button { Content = "Google認証", IsEnabled = RemoteSyncFeature.IsEnabled, MinWidth = 140, HorizontalAlignment = System.Windows.HorizontalAlignment.Left };
            remoteToggle.Click += async (_, _) =>
            {
                remoteToggle.IsEnabled = false;
                remoteButton.IsEnabled = false;
                try
                {
                    await SetRemoteSyncEnabledAsync(remoteToggle.IsChecked == true);
                    remoteStatus.Text = !_remoteSyncEnabled ? "同期オフ" :
                        (_remoteAgent.IsRunning ? "同期中" : "Google認証が必要です。認証ボタンを押してください。");
                }
                catch (Exception ex) { remoteStatus.Text = $"同期設定エラー | {ShortError(ex)}"; }
                finally { remoteToggle.IsEnabled = remoteButton.IsEnabled = RemoteSyncFeature.IsEnabled; }
            };
            remoteButton.Click += async (_, _) =>
            {
                remoteButton.IsEnabled = false;
                try { await ConnectRemoteAsync(message => remoteStatus.Text = message); }
                finally { remoteButton.IsEnabled = RemoteSyncFeature.IsEnabled; }
            };
            content.Children.Add(remoteButton);
        }
        panel.Children.Add(new ScrollViewer { Content = content, VerticalScrollBarVisibility = ScrollBarVisibility.Auto });
        dialog.Content = panel;
        dialog.ShowDialog();
    }

    private async void CodexHomeModeRadio_Checked(object sender, RoutedEventArgs e)
    {
        if (_isLoadingUiState || sender is not RadioButton { Tag: string mode })
        {
            return;
        }

        var normalized = NormalizeCodexHomeMode(mode);
        if (normalized is null || normalized == _codexHomeMode)
        {
            return;
        }

        _codexHomeMode = normalized;
        _client.CodexHomeMode = _codexHomeMode;
        SaveUiState();
        await RestartDaemonAndReloadAsync();
    }

    private async Task RestartDaemonAndReloadAsync()
    {
        try
        {
            _isRestartingDaemon = true;
            _isDaemonHttpReady = false;
            InvalidateSendTransportReadiness();
            _messageRefreshTimer.Stop();
            _filePreviewRefreshTimer.Stop();
            await RunBusyAsync("CODEX_HOMEを切り替え中...", async () =>
            {
                await _client.ShutdownDaemonAsync();
                _projectTree.Clear();
                _selectedProject = null;
                _selectedChat = null;
                ClearChatHistoryCache();
                ShowEmptyMessageCollection();
                _files.Clear();
                ClearAutomationContext();
                UpdateCommandButtonState();
                UpdateAutomationButtonState();
                UpdateRightPaneVisibility();
                await InitializeAsync();
            });
        }
        catch (Exception ex)
        {
            StatusText.Text = $"codex home error | {ShortError(ex)}";
        }
        finally
        {
            _isRestartingDaemon = false;
            if (!_isClosing)
            {
                _messageRefreshTimer.Start();
                _filePreviewRefreshTimer.Start();
            }
        }
    }

    private async Task SelectProjectAsync(ProjectDto project, long? requestedGeneration = null)
    {
        var generation = requestedGeneration ?? ++_selectionGeneration;
        RememberSelectedChatHistory();
        RememberCurrentTabSelection();
        _selectedProject = project;
        _selectedChat = null;
        ScheduleRemotePrioritySync();
        ShowEmptyMessageCollection();
        ClearAutomationContext();
        UpdateRightPaneVisibility();
        ApplySavedTabSelection();
        _ = RefreshChatHistorySizeAsync();
        if (FindProjectItem(project.Id) is ProjectTreeItem projectItem)
        {
            await LoadProjectChatsAsync(projectItem);
        }
        if (!IsSelectionCurrent(generation, project.Id, null))
        {
            return;
        }
        RefreshSendTransportReadiness();
        UpdateRightPaneVisibility();
        _ = RefreshUsageCapacityAsync();
        await RefreshFilesAsync("");
        if (!IsSelectionCurrent(generation, project.Id, null))
        {
            return;
        }
        StatusText.Text = $"project | {project.Name} | {project.Path}";
        NewChatMessageBox.Focus();
        SaveUiState();
        ScheduleRemotePrioritySync();
    }

    private void SelectProjectWithoutLoading(ProjectDto project)
    {
        _selectionGeneration++;
        RememberSelectedChatHistory();
        RememberCurrentTabSelection();
        _selectedProject = project;
        _selectedChat = null;
        ScheduleRemotePrioritySync();
        ShowEmptyMessageCollection();
        ClearAutomationContext();
        RefreshSendTransportReadiness();
        UpdateRightPaneVisibility();
        ApplySavedTabSelection();
        _ = RefreshChatHistorySizeAsync();
        StatusText.Text = $"project | {project.Name} | {project.Path}";
        NewChatMessageBox.Focus();
        SaveUiState();
        ScheduleRemotePrioritySync();
    }

    private async Task SelectChatAsync(ChatTreeItem item, long? requestedGeneration = null)
    {
        var generation = requestedGeneration ?? ++_selectionGeneration;
        RememberSelectedChatHistory();
        RememberCurrentTabSelection();
        SetChatRuntimeSettingsControlsEnabled(false);
        if (FindProjectItem(item.Project.Id) is ProjectTreeItem projectItem)
        {
            var currentItem = projectItem.Chats.FirstOrDefault(chatItem => chatItem.Chat.Id == item.Chat.Id);
            if (currentItem is null)
            {
                _selectedProject = projectItem.Project;
                _selectedChat = null;
                ScheduleRemotePrioritySync();
                ShowEmptyMessageCollection();
                ClearAutomationContext();
                RefreshSendTransportReadiness();
                UpdateRightPaneVisibility();
                StatusText.Text = $"chat is no longer active | {item.Chat.Title}";
                return;
            }
            item = currentItem;
        }
        _selectedProject = item.Project;
        _selectedChat = item.Chat;
        ScheduleRemotePrioritySync();
        ActivateChatHistory(item.Project.Id, item.Chat.Id);
        ClearAutomationContext();
        UpdateRightPaneVisibility();
        ApplySavedTabSelection();
        _ = RefreshChatHistorySizeAsync();
        BeginChatHistoryLoading(generation, item.Chat.Title);
        try
        {
            await Dispatcher.Yield(DispatcherPriority.Background);
            await LoadChatRuntimeSettingsAsync(item.Project.Id, item.Chat.Id, generation);
            if (!IsSelectionCurrent(generation, item.Project.Id, item.Chat.Id))
            {
                return;
            }
            UpdateCommandButtonState();
            UpdateRightPaneVisibility();
            MarkSelectedConversationSeen();
            await RefreshMessagesAsync();
        }
        finally
        {
            EndChatHistoryLoading(generation);
        }
        if (!IsSelectionCurrent(generation, item.Project.Id, item.Chat.Id))
        {
            return;
        }
        await RefreshFilesAsync("");
        if (!IsSelectionCurrent(generation, item.Project.Id, item.Chat.Id))
        {
            return;
        }
        await RefreshAutomationsAsync();
        if (!IsSelectionCurrent(generation, item.Project.Id, item.Chat.Id))
        {
            return;
        }
        StatusText.Text = item.Chat.CanContinue
            ? $"chat | {item.Project.Name} | {item.Chat.Title}"
            : $"chat | {item.Project.Name} | {item.Chat.Title} | read-only | {item.Chat.ContinueDisabledReason}";
        SaveUiState();
        ScheduleRemotePrioritySync();
    }

    private void BeginChatHistoryLoading(long generation, string chatTitle)
    {
        _chatHistoryLoadingGeneration = generation;
        ChatHistoryLoadingText.Text = $"チャット履歴を読み込み中...\n{chatTitle}";
        ChatHistoryLoadingOverlay.Visibility = Visibility.Visible;
    }

    private void EndChatHistoryLoading(long generation)
    {
        if (_chatHistoryLoadingGeneration != generation)
        {
            return;
        }

        _chatHistoryLoadingGeneration = null;
        ChatHistoryLoadingOverlay.Visibility = Visibility.Collapsed;
    }

    private async Task LoadChatRuntimeSettingsAsync(string projectId, string chatId, long? requestedGeneration = null)
    {
        try
        {
            var settings = await _client.GetChatSettingsAsync(projectId, chatId);
            if (settings is null)
            {
                WritePerformanceLog("chat-settings-load-empty", $"projectId={LogText(projectId)} chatId={LogText(chatId)}");
                return;
            }
            if (requestedGeneration is null || IsSelectionCurrent(requestedGeneration.Value, projectId, chatId))
            {
                ApplyChatRuntimeSettingsSelection(settings);
                SetChatRuntimeSettingsControlsEnabled(true);
                WritePerformanceLog(
                    "chat-settings-loaded",
                    $"projectId={LogText(projectId)} chatId={LogText(chatId)} permission={LogText(settings.PermissionProfile)} approval={LogText(settings.ApprovalPolicy)} reviewer={LogText(settings.ApprovalsReviewer)} model={LogText(settings.Model)} effort={LogText(settings.ReasoningEffort)}");
            }
        }
        catch (Exception ex)
        {
            WritePerformanceLog(
                "chat-settings-load-error",
                $"projectId={LogText(projectId)} chatId={LogText(chatId)} type={LogText(ex.GetType().Name)} message={LogText(ex.Message)}");
            StatusText.Text = $"chat settings load error | {ShortError(ex)}";
        }
    }

    private bool IsSelectionCurrent(long generation, string projectId, string? chatId)
    {
        return generation == _selectionGeneration
            && _selectedProject?.Id == projectId
            && _selectedChat?.Id == chatId;
    }

    private void UpdateRightPaneVisibility()
    {
        RefreshVisibleComposerQueue();
        RestoreCurrentComposerDraft();
        UpdateHandoffControls();
        if (_treeLoadingDepth > 0)
        {
            MainTabs.Visibility = Visibility.Collapsed;
            ProjectComposerPanel.Visibility = Visibility.Collapsed;
            ChatConversationPanel.Visibility = Visibility.Collapsed;
            NoChatPlaceholder.Visibility = Visibility.Collapsed;
            UpdateUsageRefreshButtonState();
            return;
        }

        var hasProject = _selectedProject is not null;
        var hasChat = _selectedChat is not null;
        MainTabs.Visibility = hasProject ? Visibility.Visible : Visibility.Collapsed;
        ProjectComposerPanel.Visibility = hasProject && !hasChat ? Visibility.Visible : Visibility.Collapsed;
        ChatConversationPanel.Visibility = hasChat ? Visibility.Visible : Visibility.Collapsed;
        AutomationTab.IsEnabled = hasChat;
        if (!hasChat && ReferenceEquals(MainTabs.SelectedItem, AutomationTab))
        {
            ConversationTab.IsSelected = true;
        }
        NoChatPlaceholder.Visibility = hasProject ? Visibility.Collapsed : Visibility.Visible;
        if (!hasProject || hasChat)
        {
            ResetUsageDisplay();
        }
        else
        {
            SetUsageProviderText(CurrentUsageProvider());
        }
        UpdateUsageRefreshButtonState();
    }

    private async Task RefreshUsageCapacityAsync()
    {
        if (_isRefreshingUsageCapacity)
        {
            _usageRefreshPending = true;
            _usageCapacityCts?.Cancel();
            return;
        }
        if (_treeLoadingDepth > 0 || _selectedProject is null || _selectedChat is not null)
        {
            return;
        }
        _isRefreshingUsageCapacity = true;
        UpdateUsageRefreshButtonState();
        _usageCapacityCts?.Cancel();
        _usageCapacityCts?.Dispose();
        var cts = new CancellationTokenSource(UsageCapacityTimeout);
        _usageCapacityCts = cts;
        var projectId = _selectedProject.Id;
        var modelRefreshTask = RefreshModelListAsync(cts.Token);
        var provider = CurrentUsageProvider();
        var isSubscription = IsSubscriptionUsageProvider(provider);
        WritePerformanceLog("usage-refresh-start", $"projectId={LogText(projectId)} provider={LogText(provider)}");
        SetUsageProviderText(provider);
        var openCodeRefreshTask = provider == "opencode" ? RefreshOpenCodeUsageAsync(projectId, cts.Token) : Task.CompletedTask;
        _fiveHourUsageWindow = null;
        _weeklyUsageWindow = null;
        SetUsageCapacityText(
            isSubscription ? "取得中..." : "サブスク選択時に表示",
            isSubscription ? "取得中..." : "サブスク選択時に表示");
        SetUsageBalanceText(
            isSubscription ? "取得中..." : "OpenAI選択時に表示",
            provider == "deepseek" ? "取得中..." : "DeepSeek選択時に表示",
            "");
        try
        {
            var usage = await _client.GetUsageCapacityAsync(provider, cts.Token);
            if (cts.IsCancellationRequested
                || _selectedProject?.Id != projectId
                || _selectedChat is not null
                || CurrentUsageProvider() != provider)
            {
                return;
            }
            _fiveHourUsageWindow = usage?.FiveHour;
            _weeklyUsageWindow = usage?.Weekly;
            _usageObservedAt = ParseUsageTime(usage?.FetchedAt);
            _codexCredits = usage?.CodexCredits;
            _deepSeekBalance = usage?.DeepSeekBalance;
            ApplyUsageBreakdown(usage?.Breakdown);
            if (isSubscription)
            {
                SetUsageCapacityText(FormatUsageWindow(_fiveHourUsageWindow), FormatUsageWindow(_weeklyUsageWindow));
                SetUsageBalanceText(FormatCodexCredits(_codexCredits), "DeepSeek選択時に表示", "");
            }
            else if (provider == "deepseek")
            {
                SetUsageCapacityText("DeepSeekでは対象外", "DeepSeekでは対象外");
                SetUsageBalanceText("OpenAI選択時に表示", FormatDeepSeekBalance(_deepSeekBalance), FormatDeepSeekBalanceDetail(_deepSeekBalance));
            }
            RedrawUsageGraphs();
            WritePerformanceLog(
                "usage-refresh-complete",
                $"projectId={LogText(projectId)} provider={LogText(provider)} fiveHour={_fiveHourUsageWindow is not null} weekly={_weeklyUsageWindow is not null}");
        }
        catch (OperationCanceledException)
        {
            var replacedByNewRefresh = _usageRefreshPending;
            var selectionChanged = _selectedProject?.Id != projectId
                || _selectedChat is not null
                || CurrentUsageProvider() != provider;
            if (!replacedByNewRefresh && !selectionChanged && !_isClosing)
            {
                SetUsageCapacityText("取得タイムアウト", "取得タイムアウト");
                _codexCredits = null;
                _deepSeekBalance = null;
                ApplyUsageBreakdown(null);
                SetUsageBalanceText("取得タイムアウト", "取得タイムアウト", "");
                RedrawUsageGraphs();
                StatusText.Text = "usage error | 取得がタイムアウトしました。再読み込みしてください。";
                WritePerformanceLog(
                    "usage-refresh-timeout",
                    $"projectId={LogText(projectId)} provider={LogText(provider)} timeoutSeconds={UsageCapacityTimeout.TotalSeconds:F0}");
            }
            else
            {
                WritePerformanceLog(
                    "usage-refresh-cancelled",
                    $"projectId={LogText(projectId)} provider={LogText(provider)} replaced={replacedByNewRefresh} selectionChanged={selectionChanged} closing={_isClosing}");
            }
        }
        catch (Exception ex)
        {
            if (!cts.IsCancellationRequested)
            {
                SetUsageCapacityText("取得不可", "取得不可");
                _fiveHourUsageWindow = null;
                _weeklyUsageWindow = null;
                _codexCredits = null;
                _deepSeekBalance = null;
                ApplyUsageBreakdown(null);
                SetUsageBalanceText("取得不可", "取得不可", "");
                RedrawUsageGraphs();
                StatusText.Text = $"usage error | {ShortError(ex)}";
                WritePerformanceLog(
                    "usage-refresh-error",
                    $"projectId={LogText(projectId)} provider={LogText(provider)} type={LogText(ex.GetType().Name)} message={LogText(ex.Message)}");
            }
        }
        finally
        {
            await modelRefreshTask;
            await openCodeRefreshTask;
            if (ReferenceEquals(_usageCapacityCts, cts))
            {
                _usageCapacityCts = null;
            }
            _isRefreshingUsageCapacity = false;
            UpdateUsageRefreshButtonState();
            cts.Dispose();
            if (_usageRefreshPending && !_isClosing && _selectedProject is not null && _selectedChat is null)
            {
                _usageRefreshPending = false;
                _ = RefreshUsageCapacityAsync();
            }
        }
    }

    private async Task RefreshOpenCodeUsageAsync(string projectId, CancellationToken cancellationToken)
    {
        SetOpenCodeUsage(null, "取得中…");
        try
        {
            var usage = await _client.GetOpenCodeUsageAsync(projectId, cancellationToken);
            if (!cancellationToken.IsCancellationRequested && IsCurrentOpenCodeUsageProject(projectId))
                SetOpenCodeUsage(usage, "取得不可");
        }
        catch (Exception ex) when (ex is OperationCanceledException or System.Net.Http.HttpRequestException or JsonException or IOException)
        {
            if (IsCurrentOpenCodeUsageProject(projectId) && !_usageRefreshPending && !_isClosing)
                SetOpenCodeUsage(null, "取得不可");
        }
    }

    private bool IsCurrentOpenCodeUsageProject(string projectId) =>
        _selectedProject?.Id == projectId && _selectedChat is null && CurrentUsageProvider() == "opencode";

    private void SetOpenCodeUsage(OpenCodeUsageDto? usage, string emptyStatus)
    {
        OpenCodeUsageStatus.Text = usage switch
        {
            null => emptyStatus,
            { Installed: false } => "OpenCode：未導入",
            { ApiKeyConfigured: true } => "OpenAI APIキー認証：設定済み",
            { ApiKeyConfigured: false } => "OpenAI APIキー認証：未設定",
            _ => "OpenAI APIキー認証：確認不可",
        };
        if (!string.IsNullOrEmpty(usage?.SelectedModel))
            OpenCodeUsageStatus.Text += $"  ｜  選択中：{usage.SelectedModel}";
        OpenCodeUsageLastRun.Text = usage?.LastRun is { } run
            ? $"最終実行：{OpenCodeRunStatus(run.Status)}  {run.Model?.Replace("opencode:", "")}  {ParseUsageTime(run.ObservedAt)?.ToLocalTime():MM/dd HH:mm}"
            : "";
        OpenCodeUsageLastRun.Visibility = usage?.LastRun is null ? Visibility.Collapsed : Visibility.Visible;

        _openCodeCostWindows = usage?.CostWindows;
        OpenCodeFiveHourCostText.Text = FormatOpenCodeCostWindow(_openCodeCostWindows?.FiveHour, emptyStatus);
        OpenCodeWeeklyCostText.Text = FormatOpenCodeCostWindow(_openCodeCostWindows?.Weekly, emptyStatus);
        DrawOpenCodeCostGraph(OpenCodeFiveHourCostGraph, _openCodeCostWindows?.FiveHour);
        DrawOpenCodeCostGraph(OpenCodeWeeklyCostGraph, _openCodeCostWindows?.Weekly);
    }

    private static string FormatOpenCodeCostWindow(OpenCodeCostWindowDto? window, string emptyStatus)
    {
        if (window is null) return emptyStatus;
        if (window.TotalTokens is not long tokens) return "記録なし";
        return $"{FormatOpenCodeCost(window.EstimatedUsd)}  ｜  {tokens:N0} tokens" +
            (window.EstimatedUsd.HasValue && !window.CostComplete ? "（費用未取得分あり）" : "");
    }

    private static string FormatOpenCodeCost(double? value) => value is double cost
        ? (cost is > 0 and < 0.0001 ? "< $0.0001" : $"${cost:0.00##}") : "未取得";

    private static string OpenCodeRunStatus(string status) => status switch
    {
        "succeeded" => "成功", "failed" => "失敗", "running" => "実行中", "cancelled" => "停止", _ => "不明",
    };

    private void OpenApiCredits_Click(object sender, RoutedEventArgs e)
    {
        try { StartShell("https://platform.openai.com/settings/organization/billing/credit-grants", ""); }
        catch (Win32Exception ex) { StatusText.Text = $"ブラウザーを開けませんでした: {ShortError(ex)}"; }
    }

    private async void RefreshUsage_Click(object sender, RoutedEventArgs e)
    {
        await RefreshUsageCapacityAsync();
    }

    private void UpdateUsageRefreshButtonState()
    {
        RefreshUsageButton.IsEnabled = !_isRefreshingUsageCapacity
            && _treeLoadingDepth == 0
            && _selectedProject is not null
            && _selectedChat is null;
    }

    private void SetUsageCapacityText(string fiveHour, string weekly)
    {
        FiveHourUsageText.Text = fiveHour;
        WeeklyUsageText.Text = weekly;
        if (fiveHour is "未取得" or "取得中..." or "取得不可")
        {
            _fiveHourUsageWindow = null;
        }
        if (weekly is "未取得" or "取得中..." or "取得不可")
        {
            _weeklyUsageWindow = null;
        }
        RedrawUsageGraphs();
    }

    private void ResetUsageDisplay()
    {
        _fiveHourUsageWindow = null;
        _weeklyUsageWindow = null;
        _codexCredits = null;
        _deepSeekBalance = null;
        UsageProviderText.Text = "提供元: 未取得";
        UsageBalanceBorder.Visibility = Visibility.Collapsed;
        OpenAiUsagePanel.Visibility = Visibility.Visible;
        OpenCodeUsagePanel.Visibility = Visibility.Collapsed;
        SetUsageCapacityText("未取得", "未取得");
        SetUsageBalanceText("未取得", "未取得", "");
        ApplyUsageBreakdown(null);
        SetOpenCodeUsage(null, "未取得");
    }

    private void ApplyUsageBreakdown(UsageBreakdownDto? breakdown)
    {
        ApplyUsageBreakdownWindow(FiveHourTokenTotalText, FiveHourTokenRankingPanel, breakdown?.FiveHour);
        ApplyUsageBreakdownWindow(WeeklyTokenTotalText, WeeklyTokenRankingPanel, breakdown?.Weekly);
    }

    private static void ApplyUsageBreakdownWindow(TextBlock totalText, StackPanel rankingPanel, UsageBreakdownWindowDto? window)
    {
        rankingPanel.Children.Clear();
        if (window is null)
        {
            totalText.Text = "未取得";
            return;
        }
        totalText.Text = $"合計 {FormatTokenCount(window.TotalTokens)} tokens";
        AddUsageRankingHeading(rankingPanel, "プロジェクト別");
        foreach (var item in window.Projects.Take(5))
        {
            AddUsageRankingRow(rankingPanel, item.Name, item.TotalTokens);
        }
        if (window.Projects.Count == 0)
        {
            AddUsageRankingEmptyRow(rankingPanel);
        }
    }

    private static void AddUsageRankingHeading(StackPanel panel, string text)
    {
        panel.Children.Add(new TextBlock
        {
            Text = text,
            Foreground = new SolidColorBrush(Color.FromRgb(102, 112, 133)),
            FontSize = 11,
            Margin = new Thickness(0, 5, 0, 1),
        });
    }

    private static void AddUsageRankingRow(StackPanel panel, string label, long tokens)
    {
        var row = new Grid
        {
            ToolTip = $"{label}: {tokens:N0} tokens",
        };
        row.ColumnDefinitions.Add(new ColumnDefinition { Width = new GridLength(1, GridUnitType.Star) });
        row.ColumnDefinitions.Add(new ColumnDefinition { Width = GridLength.Auto });
        var labelText = new TextBlock
        {
            Text = label,
            TextTrimming = TextTrimming.CharacterEllipsis,
            FontSize = 11,
            Foreground = new SolidColorBrush(Color.FromRgb(52, 64, 84)),
        };
        var tokenText = new TextBlock
        {
            Text = FormatTokenCount(tokens),
            Margin = new Thickness(8, 0, 0, 0),
            HorizontalAlignment = System.Windows.HorizontalAlignment.Right,
            FontSize = 11,
            Foreground = new SolidColorBrush(Color.FromRgb(52, 64, 84)),
        };
        Grid.SetColumn(tokenText, 1);
        row.Children.Add(labelText);
        row.Children.Add(tokenText);
        panel.Children.Add(row);
    }

    private static void AddUsageRankingEmptyRow(StackPanel panel)
    {
        panel.Children.Add(new TextBlock
        {
            Text = "この期間の取得分なし",
            FontSize = 11,
            Foreground = new SolidColorBrush(Color.FromRgb(152, 162, 179)),
        });
    }

    private static string FormatTokenCount(long value)
    {
        return value >= 1_000_000
            ? $"{value / 1_000_000d:0.0}M"
            : value >= 1_000
                ? $"{value / 1_000d:0.0}k"
                : value.ToString("N0");
    }

    private void SetUsageProviderText(string provider)
    {
        var isDeepSeek = string.Equals(provider, "deepseek", StringComparison.OrdinalIgnoreCase);
        UsageProviderText.Text = isDeepSeek ? "提供元: DeepSeek" : provider == "opencode" ? "提供元: OpenCode / OpenAI API" : provider == "openai-api" ? "提供元: OpenAI API" : provider == "windows-openai-api" ? "提供元: OpenAI API (Windows)" : provider == "windows-openai" ? "提供元: OpenAI / Codex (Windows)" : "提供元: OpenAI / Codex";
        UsageBalanceBorder.Visibility = provider is "openai-api" or "windows-openai-api" or "opencode" ? Visibility.Collapsed : Visibility.Visible;
        CodexCreditsPanel.Visibility = IsSubscriptionUsageProvider(provider) ? Visibility.Visible : Visibility.Collapsed;
        DeepSeekBalancePanel.Visibility = isDeepSeek ? Visibility.Visible : Visibility.Collapsed;
        Grid.SetColumn(isDeepSeek ? DeepSeekBalancePanel : CodexCreditsPanel, 0);
        Grid.SetColumnSpan(isDeepSeek ? DeepSeekBalancePanel : CodexCreditsPanel, 2);
        OpenAiUsagePanel.Visibility = IsSubscriptionUsageProvider(provider) ? Visibility.Visible : Visibility.Collapsed;
        OpenCodeUsagePanel.Visibility = provider == "opencode" ? Visibility.Visible : Visibility.Collapsed;
    }

    private void SetUsageBalanceText(string codex, string deepSeek, string detail)
    {
        CodexCreditsText.Text = codex;
        DeepSeekBalanceText.Text = deepSeek;
        DeepSeekBalanceDetailText.Text = detail;
    }

    private string CurrentUsageProvider()
    {
        if (UsesWindowsExecution())
            return WindowsProviderForChoice(WindowsModelChoice().Model);
        return NewChatProviderBox.SelectedValue as string ?? ProviderForModel(_runtimeSettings?.Model ?? "");
    }

    private static bool IsSubscriptionUsageProvider(string provider) => provider is "openai" or "windows-openai";

    private static string FormatCodexCredits(CodexCreditsDto? credits)
    {
        if (credits is null)
        {
            return "未取得";
        }
        if (credits.Unlimited)
        {
            return "無制限";
        }
        if (!string.IsNullOrWhiteSpace(credits.Balance))
        {
            return $"残り {credits.Balance}";
        }
        return credits.HasCredits ? "利用可能" : "なし";
    }

    private static string FormatDeepSeekBalance(DeepSeekBalanceDto? balance)
    {
        if (balance is null)
        {
            return "未設定";
        }
        if (!string.Equals(balance.Status, "ok", StringComparison.OrdinalIgnoreCase))
        {
            return "取得不可";
        }
        if (balance.BalanceInfos.Count == 0)
        {
            return balance.IsAvailable ? "残高情報なし" : "利用不可";
        }
        return string.Join(" / ", balance.BalanceInfos.Select(info => $"{info.Currency} {info.TotalBalance}"));
    }

    private static string FormatDeepSeekBalanceDetail(DeepSeekBalanceDto? balance)
    {
        if (balance is null || !string.Equals(balance.Status, "ok", StringComparison.OrdinalIgnoreCase))
        {
            return "";
        }
        return string.Join(" / ", balance.BalanceInfos.Select(info =>
            $"付与 {info.GrantedBalance}・チャージ {info.ToppedUpBalance}"));
    }

    private void UsageGraph_SizeChanged(object sender, SizeChangedEventArgs e)
    {
        RedrawUsageGraphs();
    }

    private void RedrawUsageGraphs()
    {
        DrawUsageGraph(FiveHourUsageGraph, _fiveHourUsageWindow, _usageObservedAt);
        DrawUsageGraph(WeeklyUsageGraph, _weeklyUsageWindow, _usageObservedAt);
    }

    private void OpenCodeCostGraph_SizeChanged(object sender, SizeChangedEventArgs e)
    {
        if (sender is Canvas canvas)
            DrawOpenCodeCostGraph(canvas, ReferenceEquals(canvas, OpenCodeFiveHourCostGraph)
                ? _openCodeCostWindows?.FiveHour : _openCodeCostWindows?.Weekly);
    }

    private static void DrawOpenCodeCostGraph(Canvas canvas, OpenCodeCostWindowDto? window)
    {
        var total = window?.EstimatedUsd;
        var ceiling = total is > 0 ? Math.Ceiling(total.Value * 10_000) / 10_000 : 1;
        if (DrawUsageAxes(canvas, total.HasValue ? $"${ceiling:0.00##}" : "USD", "$0") is not { } plot)
            return;
        var (x0, y0, x1, y1) = plot;
        if (ParseUsageTime(window?.StartAt) is { } start && ParseUsageTime(window?.EndAt) is { } end)
        {
            AddText(canvas, FormatUsageAxisTime(start), x0, y0 + 5, "#667085", 10);
            AddText(canvas, FormatUsageAxisTime(end), Math.Max(x0, x1 - 54), y0 + 5, "#667085", 10);
        }
        if (window?.HourlyCumulativeUsd is not { Count: > 1 } points)
        {
            var label = window is { TotalTokens: null } ? "記録なし" : "未取得";
            AddText(canvas, label, (x0 + x1) / 2 - 18, (y0 + y1) / 2 - 8, "#667085", 12);
            return;
        }
        var line = new System.Windows.Shapes.Polyline { Stroke = System.Windows.Media.Brushes.SeaGreen, StrokeThickness = 1.5 };
        for (var i = 0; i < points.Count; i++)
        {
            var x = x0 + (x1 - x0) * i / (points.Count - 1);
            var y = y0 - (y0 - y1) * Math.Clamp(points[i] / ceiling, 0, 1);
            line.Points.Add(new System.Windows.Point(x, y));
        }
        canvas.Children.Add(line);
        var latest = line.Points[^1];
        AddPoint(canvas, latest.X, latest.Y, System.Windows.Media.Brushes.SeaGreen, 9);
    }

    private static void DrawUsageGraph(Canvas canvas, UsageWindowDto? window, DateTimeOffset? observedAt)
    {
        if (DrawUsageAxes(canvas, "100%", "0%") is not { } plot) return;
        var (x0, y0, x1, y1) = plot;
        var plotWidth = x1 - x0;
        var plotHeight = y0 - y1;

        if (window is null)
        {
            AddText(canvas, "未取得", x0 + plotWidth / 2 - 18, y1 + plotHeight / 2 - 8, "#667085", 12);
            return;
        }

        AddLine(canvas, x0, y1, x1, y0, "#AAB4C3", 1.2);

        var resetsAt = ParseUsageTime(window.ResetsAt);
        var startAt = resetsAt?.AddMinutes(-window.WindowMinutes);
        if (resetsAt is null || startAt is null)
        {
            AddText(canvas, "時刻なし", x0 + plotWidth / 2 - 24, y1 + plotHeight / 2 - 8, "#667085", 12);
            return;
        }

        var totalSeconds = Math.Max(1, (resetsAt.Value - startAt.Value).TotalSeconds);
        double TimeRatio(DateTimeOffset time) =>
            Math.Clamp((time - startAt.Value).TotalSeconds / totalSeconds, 0, 1);
        var elapsedRatio = TimeRatio(observedAt ?? DateTimeOffset.Now);
        var remainingRatio = Math.Clamp(window.RemainingPercent / 100.0, 0, 1);
        var currentX = x0 + plotWidth * elapsedRatio;
        var currentY = y0 - plotHeight * remainingRatio;

        AddLine(canvas, currentX, y1, currentX, y0, "#D0D5DD", 1, dash: true);
        AddLine(canvas, x0, currentY, currentX, currentY, "#D0D5DD", 1, dash: true);
        var history = new System.Windows.Shapes.Polyline
        {
            Stroke = System.Windows.Media.Brushes.SteelBlue,
            StrokeThickness = 1.5,
        };
        history.Points.Add(new System.Windows.Point(x0, y1));
        foreach (var (sample, time) in (window.History ?? [])
            .Select(sample => (sample, ParseUsageTime(sample.ObservedAt)))
            .OrderBy(entry => entry.Item2))
        {
            if (time is not { } sampleTime || sampleTime < startAt.Value || sampleTime >= resetsAt.Value)
                continue;
            history.Points.Add(new System.Windows.Point(x0 + plotWidth * TimeRatio(sampleTime),
                y0 - plotHeight * Math.Clamp(sample.RemainingPercent / 100, 0, 1)));
        }
        if (history.Points.Count > 1)
        {
            canvas.Children.Add(history);
            foreach (var point in history.Points.Skip(1))
                AddPoint(canvas, point.X, point.Y, System.Windows.Media.Brushes.SteelBlue, 3);
        }
        else
        {
            AddText(canvas, "残量履歴を記録中（0件）", Math.Max(x0, x1 - 132), y1, "#667085", 10);
        }

        var pace = remainingRatio - (1 - elapsedRatio);
        var marker = pace > 1e-9 ? System.Windows.Media.Brushes.ForestGreen
            : pace < -1e-9 ? System.Windows.Media.Brushes.Firebrick : System.Windows.Media.Brushes.DodgerBlue;
        AddPoint(canvas, currentX, currentY, marker, 9);

        AddText(canvas, FormatUsageAxisTime(startAt.Value), x0, y0 + 5, "#667085", 10);
        AddText(canvas, FormatUsageAxisTime(resetsAt.Value), Math.Max(x0, x1 - 54), y0 + 5, "#667085", 10);
    }

    private static (double X0, double Y0, double X1, double Y1)? DrawUsageAxes(Canvas canvas, string topLabel, string bottomLabel)
    {
        canvas.Children.Clear();
        if (canvas.ActualWidth <= 0 || canvas.ActualHeight <= 0) return null;
        const double x0 = 58;
        const double y1 = 8;
        var x1 = Math.Max(x0 + 1, canvas.ActualWidth - 12);
        var y0 = Math.Max(y1 + 1, canvas.ActualHeight - 22);
        AddLine(canvas, x0, y0, x1, y0, "#C6CEDA", 1);
        AddLine(canvas, x0, y0, x0, y1, "#C6CEDA", 1);
        AddText(canvas, topLabel, 0, y1 - 7, "#667085", 10);
        AddText(canvas, bottomLabel, 0, y0 - 7, "#667085", 10);
        return (x0, y0, x1, y1);
    }

    private static DateTimeOffset? ParseUsageTime(string? value)
    {
        if (string.IsNullOrWhiteSpace(value))
        {
            return null;
        }
        return DateTimeOffset.TryParse(
            value,
            CultureInfo.InvariantCulture,
            DateTimeStyles.AssumeUniversal | DateTimeStyles.AdjustToUniversal,
            out var timestamp)
            ? timestamp.ToLocalTime()
            : null;
    }

    private static string FormatUsageAxisTime(DateTimeOffset value) =>
        value.ToString("MM/dd HH:mm", CultureInfo.CurrentCulture);

    private static void AddLine(Canvas canvas, double x1, double y1, double x2, double y2, string color, double thickness, bool dash = false)
    {
        var line = new System.Windows.Shapes.Line
        {
            X1 = x1,
            Y1 = y1,
            X2 = x2,
            Y2 = y2,
            Stroke = (System.Windows.Media.Brush)new BrushConverter().ConvertFromString(color)!,
            StrokeThickness = thickness,
            SnapsToDevicePixels = true
        };
        if (dash)
        {
            line.StrokeDashArray = new DoubleCollection { 3, 3 };
        }
        canvas.Children.Add(line);
    }

    private static void AddPoint(Canvas canvas, double x, double y, System.Windows.Media.Brush color, double size)
    {
        var ellipse = new System.Windows.Shapes.Ellipse
        {
            Width = size,
            Height = size,
            Fill = color,
        };
        Canvas.SetLeft(ellipse, x - ellipse.Width / 2);
        Canvas.SetTop(ellipse, y - ellipse.Height / 2);
        canvas.Children.Add(ellipse);
    }

    private static void AddText(Canvas canvas, string text, double x, double y, string color, double fontSize)
    {
        var block = new TextBlock
        {
            Text = text,
            Foreground = (System.Windows.Media.Brush)new BrushConverter().ConvertFromString(color)!,
            FontSize = fontSize
        };
        Canvas.SetLeft(block, x);
        Canvas.SetTop(block, y);
        canvas.Children.Add(block);
    }

    private static string FormatUsageWindow(UsageWindowDto? window)
    {
        if (window is null)
        {
            return "未取得";
        }
        var remaining = Math.Round(window.RemainingPercent);
        var used = Math.Round(window.UsedPercent);
        var reset = FormatResetTime(window.ResetsAt);
        return reset.Length > 0
            ? $"残り {remaining:0}%（使用 {used:0}%） リセット {reset}"
            : $"残り {remaining:0}%（使用 {used:0}%）";
    }

    private static string FormatResetTime(string? value)
    {
        if (string.IsNullOrWhiteSpace(value))
        {
            return "";
        }
        return DateTimeOffset.TryParse(
            value,
            CultureInfo.InvariantCulture,
            DateTimeStyles.AssumeUniversal | DateTimeStyles.AdjustToUniversal,
            out var timestamp)
            ? timestamp.ToLocalTime().ToString("MM/dd HH:mm", CultureInfo.CurrentCulture)
            : "";
    }

    private void UpdateCommandButtonState()
    {
        RefreshVisibleComposerQueue();
        foreach (var projectItem in _projectTree)
        {
            foreach (var chatItem in projectItem.Chats)
                chatItem.IsRunning = IsChatRunning(chatItem.Chat.Id);
        }
        UpdateProjectRunningIndicators();
        var hasProjectContext = _selectedProject is not null;
        var canContinueChat = _selectedChat is { CanContinue: true } chat
            && FindChatItem(chat.Id)?.IsArchiving != true && SelectedHandoff() is null;
        var canStartNewChat = _selectedProject is not null && _selectedChat is null;
        var selectedRun = SelectedActiveRun();
        var isCancellingSelectedRun = _selectedChat is not null && _cancellingRunChatIds.Contains(_selectedChat.Id);
        var hasLiteRun = _activeRunsByChat.Count > 0;
        var isViewingActiveRunChat = selectedRun is not null;
        var hasChatComposerContent = HasChatComposerContent();
        var hasNewChatComposerContent = HasNewChatComposerContent();
        var externalProcessing = IsLikelyExternalProcessing();
        RefreshRuntimeSettingsControlState(externalProcessing);
        var canAttach = CanAttachToComposer();
        var canSendOrSteer = canContinueChat
            && hasChatComposerContent
            && !isCancellingSelectedRun
            && !externalProcessing
            && (isViewingActiveRunChat || (!_isApplyingRuntimeSetting && CanUseProviderModel(SelectedComposerModel())));
        var canCreateAndSend = canStartNewChat
            && hasNewChatComposerContent && !_isApplyingRuntimeSetting && CanUseProviderModel(SelectedComposerModel());
        OpenProjectExplorerButton.IsEnabled = hasProjectContext;
        OpenProjectCodeButton.IsEnabled = hasProjectContext;
        OpenFileInCodeButton.IsEnabled = hasProjectContext && _currentFilePath.Length > 0;
        OpenFileExternalButton.IsEnabled = hasProjectContext && _currentFilePath.Length > 0;
        OpenFileInExplorerButton.IsEnabled = hasProjectContext &&
            FilesTree.SelectedItem is FileTreeItem { IsPlaceholder: false };
        MessageBox.IsEnabled = canContinueChat;
        AttachButton.IsEnabled = canAttach && _selectedChat is not null;
        PasteImageButton.IsEnabled = canAttach && _selectedChat is not null;
        SendButton.Content = isViewingActiveRunChat ? "追加指示" : "送信";
        SendButton.IsEnabled = canSendOrSteer;
        SendButton.ToolTip = !canContinueChat
            ? "このチャットはCodex Liteから継続できません。"
            : !isViewingActiveRunChat && !CanUseProviderModel(SelectedComposerModel())
            ? "利用できるプロバイダとモデルを選択してください。"
            : !_isDaemonHttpReady
            ? "送信キューへ追加し、デーモン起動後に送信します。"
            : !_isSendTransportReady && hasChatComposerContent
            ? "送信キューへ追加し、Codexの準備完了後に送信します。"
            : externalProcessing
            ? "他のアプリで開始された処理中のため、Codex Liteからは送信できません。"
            : !hasChatComposerContent
            ? "メッセージを入力するか、ファイルを添付してください。"
            : isViewingActiveRunChat
            ? "Codex Liteで開始した応答へ追加指示を送ります。"
            : "新しいメッセージを送信します。Codexアプリ側で開始した処理への追加指示にはなりません。";
        NewChatMessageBox.IsEnabled = canStartNewChat;
        NewChatAttachButton.IsEnabled = canAttach && _selectedChat is null;
        NewChatPasteImageButton.IsEnabled = canAttach && _selectedChat is null;
        NewChatSendButton.IsEnabled = canCreateAndSend;
        NewChatSendButton.ToolTip = !canStartNewChat
            ? "プロジェクトを選択してください。"
            : !CanUseProviderModel(SelectedComposerModel())
            ? "利用できるプロバイダとモデルを選択してください。"
            : !_isDaemonHttpReady
            ? "送信キューへ追加し、デーモン起動後に送信します。"
            : !_isSendTransportReady && hasNewChatComposerContent
            ? "送信キューへ追加し、Codexの準備完了後に送信します。"
            : !hasNewChatComposerContent
            ? "メッセージを入力するか、ファイルを添付してください。"
            : "最初のメッセージで新しいチャットを作成して送信します。";
        CancelButton.IsEnabled = isViewingActiveRunChat && !isCancellingSelectedRun;
        CancelButton.ToolTip = isViewingActiveRunChat
            ? "Codex Liteで開始した応答を停止します。"
            : hasLiteRun
            ? "別チャットでCodex Liteの応答が実行中です。停止するにはそのチャットを選択してください。"
            : "Codex Liteで開始した応答中のみ停止できます。Codexアプリ側で開始した処理はここから停止できません。";
        UpdateComposerHint(canContinueChat, canStartNewChat, hasChatComposerContent, hasNewChatComposerContent, externalProcessing, hasLiteRun, isViewingActiveRunChat);
        SyncSelectedRunProgress(selectedRun);
        RefreshRunApprovalPanel();
        UpdateHandoffControls();
    }

    private ActiveUiRun? SelectedActiveRun()
    {
        return _selectedChat is null ? null : ActiveRunForChat(_selectedChat.Id);
    }

    private ActiveUiRun? ActiveRunForChat(string chatId)
    {
        return _activeRunsByChat.TryGetValue(chatId, out var run) ? run : null;
    }

    private void SyncSelectedRunProgress(ActiveUiRun? activeRun)
    {
        var selectedChatId = _selectedChat?.Id;
        if (selectedChatId is not null
            && (activeRun is not null || _runActivityDepthByChat.ContainsKey(selectedChatId))
            && _runProgressTextByChat.TryGetValue(selectedChatId, out var progressText))
        {
            ShowRunProgress(progressText);
        }
        else
        {
            HideRunProgress();
        }
        UpdateActivityProgressVisibility();
    }

    private bool HasComposerContent()
    {
        return _selectedChat is null ? HasNewChatComposerContent() : HasChatComposerContent();
    }

    private bool HasChatComposerContent()
    {
        return !string.IsNullOrWhiteSpace(MessageBox.Text) || _pendingAttachments.Count > 0;
    }

    private bool HasNewChatComposerContent()
    {
        return !string.IsNullOrWhiteSpace(NewChatMessageBox.Text) || _pendingAttachments.Count > 0;
    }

    private bool IsLikelyExternalProcessing()
    {
        // Do not infer external processing from transcript shape. A recent user
        // message without a visible assistant reply can also mean a failed,
        // interrupted, or delayed sync, and disabling input makes recovery hard.
        return false;
    }

    private void UpdateComposerHint(bool canContinueChat, bool canStartNewChat, bool hasChatComposerContent, bool hasNewChatComposerContent, bool externalProcessing, bool hasLiteRun, bool isViewingActiveRunChat)
    {
        if (_selectedProject is null)
        {
            RemoveComposerHint();
            RemoveNewChatComposerHint();
            return;
        }
        if (canStartNewChat)
        {
            RemoveComposerHint();
            if (!hasNewChatComposerContent)
            {
                SetNewChatComposerHint("何か入力してください");
            }
            else
            {
                RemoveNewChatComposerHint();
            }
            return;
        }
        RemoveNewChatComposerHint();
        if (!canContinueChat)
        {
            RemoveComposerHint();
            return;
        }
        if (externalProcessing)
        {
            SetComposerHint("他のアプリで処理中です");
            return;
        }
        if (!hasChatComposerContent)
        {
            SetComposerHint("何か入力してください");
            return;
        }
        RemoveComposerHint();
    }

    private void SetComposerHint(string content)
    {
        ComposerHintText.Text = content;
        ComposerHintText.Visibility = Visibility.Visible;
    }

    private void RemoveComposerHint()
    {
        ComposerHintText.Text = "";
        ComposerHintText.Visibility = Visibility.Hidden;
    }

    private void SetNewChatComposerHint(string content)
    {
        NewChatComposerHintText.Text = content;
        NewChatComposerHintText.Visibility = Visibility.Visible;
    }

    private void RemoveNewChatComposerHint()
    {
        NewChatComposerHintText.Text = "";
        NewChatComposerHintText.Visibility = Visibility.Hidden;
    }

    private void ShowRunProgress(string message)
    {
        RunProgressPanel.Visibility = Visibility.Visible;
        RunProgressText.Text = message;
    }

    private void ShowRunProgressForChat(string chatId, string message)
    {
        _runProgressTextByChat[chatId] = message;
        if (_selectedChat?.Id != chatId || ActiveRunForChat(chatId) is null)
        {
            return;
        }
        ShowRunProgress(message);
    }

    private void ShowPendingRunProgressForChat(string chatId, string message)
    {
        _runProgressTextByChat[chatId] = message;
        if (_selectedChat?.Id == chatId)
        {
            ShowRunProgress(message);
        }
    }

    private void HideRunProgress()
    {
        RunProgressPanel.Visibility = Visibility.Collapsed;
        RunProgressText.Text = "";
        _runProgress.Clear();
    }

    private void HideRunProgressForChat(string chatId)
    {
        _runProgressTextByChat.Remove(chatId);
        if (_selectedChat?.Id == chatId)
        {
            HideRunProgress();
        }
    }

    private async void ProjectTree_SelectedItemChanged(object sender, RoutedPropertyChangedEventArgs<object> e)
    {
        if (_suppressTreeSelectionChanged)
        {
            return;
        }

        try
        {
            var generation = ++_selectionGeneration;
            if (e.NewValue is ProjectTreeItem projectItem)
            {
                await SelectProjectAsync(projectItem.Project, generation);
            }
            else if (e.NewValue is ChatTreeItem chatItem)
            {
                await SelectChatAsync(chatItem, generation);
            }
        }
        catch (Exception ex)
        {
            StatusText.Text = $"selection error | {ShortError(ex)}";
        }
    }

    private void ProjectTree_PreviewMouseDown(object sender, MouseButtonEventArgs e)
    {
        if (e.ChangedButton == MouseButton.Left && e.OriginalSource is DependencyObject toggleSource
            && FindVisualAncestor<System.Windows.Controls.Primitives.ToggleButton>(toggleSource) is { Tag: ChatTreeItem })
        {
            _projectDragStart = null;
            _projectDragItem = null;
            _chatDragItem = null;
            return;
        }
        _projectDragStart = e.GetPosition(ProjectTree);
        _projectDragItem = ProjectItemFromOriginalSource(e.OriginalSource);
        _chatDragItem = ChatItemFromOriginalSource(e.OriginalSource);
        if (e.ChangedButton == MouseButton.Right
            && e.OriginalSource is DependencyObject source
            && FindVisualAncestor<TreeViewItem>(source) is TreeViewItem treeItem)
        {
            treeItem.IsSelected = true;
            treeItem.Focus();
            return;
        }
        ProjectTree.Focus();
    }

    private void ProjectTree_PreviewMouseMove(object sender, System.Windows.Input.MouseEventArgs e)
    {
        if (e.LeftButton != MouseButtonState.Pressed
            || _projectDragStart is not Point start
            || (_projectDragItem is null && _chatDragItem is null))
        {
            return;
        }

        var current = e.GetPosition(ProjectTree);
        if (Math.Abs(current.X - start.X) < SystemParameters.MinimumHorizontalDragDistance &&
            Math.Abs(current.Y - start.Y) < SystemParameters.MinimumVerticalDragDistance)
        {
            return;
        }

        if (_chatDragItem is not null)
        {
            DragDrop.DoDragDrop(ProjectTree, _chatDragItem, DragDropEffects.Move);
        }
        else if (_projectDragItem is not null)
        {
            DragDrop.DoDragDrop(ProjectTree, _projectDragItem.Project.Id, DragDropEffects.Move);
        }
        ClearProjectDropIndicators();
        _projectDragStart = null;
        _projectDragItem = null;
        _chatDragItem = null;
    }

    private void ProjectTree_DragOver(object sender, System.Windows.DragEventArgs e)
    {
        var sourceProjectId = e.Data.GetData(typeof(string)) as string;
        var sourceChat = e.Data.GetData(typeof(ChatTreeItem)) as ChatTreeItem;
        var targetChat = ChatItemFromOriginalSource(e.OriginalSource);
        var targetProject = ProjectDropTargetFromOriginalSource(e.OriginalSource);
        var isProjectHeaderTarget = ProjectItemFromOriginalSource(e.OriginalSource) is not null;
        ClearProjectDropIndicators();

        if (sourceChat is not null)
        {
            var canMoveChat = targetChat is not null
                && targetChat.Chat.Id != sourceChat.Chat.Id
                && targetChat.Project.Id == sourceChat.Project.Id;
            var chatPlacement = canMoveChat ? ChatDropPlacement(e, targetChat) : null;
            if (canMoveChat && targetChat is not null && chatPlacement is not null)
            {
                targetChat.ShowDropBefore = chatPlacement == ProjectDropPlacementKind.Before;
                targetChat.ShowDropAfter = chatPlacement == ProjectDropPlacementKind.After;
            }

            e.Effects = canMoveChat ? DragDropEffects.Move : DragDropEffects.None;
            e.Handled = true;
            return;
        }

        var placement = ProjectDropPlacement(e, targetProject, isProjectHeaderTarget);
        if (targetProject is not null && placement is not null)
        {
            if (isProjectHeaderTarget)
            {
                targetProject.ShowDropBefore = placement == ProjectDropPlacementKind.Before;
                targetProject.ShowDropAfter = placement == ProjectDropPlacementKind.After;
            }
            else if (targetProject.Chats.LastOrDefault() is ChatTreeItem lastChat)
            {
                lastChat.ShowDropAfter = true;
            }
        }
        e.Effects = sourceProjectId is not null && targetProject is not null && targetProject.Project.Id != sourceProjectId
            ? DragDropEffects.Move
            : DragDropEffects.None;
        e.Handled = true;
    }

    private void ProjectTree_Drop(object sender, System.Windows.DragEventArgs e)
    {
        var sourceProjectId = e.Data.GetData(typeof(string)) as string;
        var sourceChat = e.Data.GetData(typeof(ChatTreeItem)) as ChatTreeItem;
        if (sourceChat is not null)
        {
            var targetChat = ChatItemFromOriginalSource(e.OriginalSource);
            var projectItem = FindProjectItem(sourceChat.Project.Id);
            var chatPlacement = targetChat is not null && targetChat.Project.Id == sourceChat.Project.Id
                ? ChatDropPlacement(e, targetChat)
                : null;
            ClearProjectDropIndicators();
            if (projectItem is null
                || targetChat is null
                || targetChat.Chat.Id == sourceChat.Chat.Id
                || targetChat.Project.Id != sourceChat.Project.Id
                || chatPlacement is null)
            {
                e.Handled = true;
                return;
            }

            var chatSourceIndex = projectItem.Chats.IndexOf(sourceChat);
            var chatTargetIndex = projectItem.Chats.IndexOf(targetChat);
            if (chatSourceIndex < 0 || chatTargetIndex < 0)
            {
                e.Handled = true;
                return;
            }

            var chatInsertIndex = chatPlacement == ProjectDropPlacementKind.Before ? chatTargetIndex : chatTargetIndex + 1;
            if (chatSourceIndex < chatInsertIndex)
            {
                chatInsertIndex--;
            }
            if (chatSourceIndex == chatInsertIndex)
            {
                e.Handled = true;
                return;
            }

            projectItem.Chats.Move(chatSourceIndex, Math.Clamp(chatInsertIndex, 0, projectItem.Chats.Count - 1));
            RememberVisibleChatOrder(projectItem, projectItem.Chats.Select(item => item.Chat));
            SaveUiState();
            ScheduleRemotePrioritySync();
            StatusText.Text = "chat order updated";
            e.Handled = true;
            return;
        }

        var targetProject = ProjectDropTargetFromOriginalSource(e.OriginalSource);
        var isProjectHeaderTarget = ProjectItemFromOriginalSource(e.OriginalSource) is not null;
        if (sourceProjectId is null || targetProject is null || targetProject.Project.Id == sourceProjectId)
        {
            return;
        }

        var sourceIndex = _projectTree.ToList().FindIndex(item => item.Project.Id == sourceProjectId);
        var targetIndex = _projectTree.ToList().FindIndex(item => item.Project.Id == targetProject.Project.Id);
        var placement = ProjectDropPlacement(e, targetProject, isProjectHeaderTarget);
        ClearProjectDropIndicators();
        if (sourceIndex < 0 || targetIndex < 0 || placement is null)
        {
            return;
        }

        var insertIndex = placement == ProjectDropPlacementKind.Before ? targetIndex : targetIndex + 1;
        if (sourceIndex < insertIndex)
        {
            insertIndex--;
        }
        if (sourceIndex == insertIndex)
        {
            return;
        }

        _projectTree.Move(sourceIndex, Math.Clamp(insertIndex, 0, _projectTree.Count - 1));
        SaveUiState();
        ScheduleRemotePrioritySync();
        StatusText.Text = "project order updated";
        e.Handled = true;
    }

    private ProjectDropPlacementKind? ProjectDropPlacement(System.Windows.DragEventArgs e, ProjectTreeItem? targetProject, bool isProjectHeaderTarget)
    {
        if (targetProject is null)
        {
            return null;
        }
        if (!isProjectHeaderTarget)
        {
            return ProjectDropPlacementKind.After;
        }

        var container = ProjectTree.ItemContainerGenerator.ContainerFromItem(targetProject) as TreeViewItem;
        if (container is null)
        {
            return ProjectDropPlacementKind.Before;
        }

        var position = e.GetPosition(container);
        return position.Y < container.ActualHeight / 2 ? ProjectDropPlacementKind.Before : ProjectDropPlacementKind.After;
    }

    private ProjectDropPlacementKind? ChatDropPlacement(System.Windows.DragEventArgs e, ChatTreeItem? targetChat)
    {
        if (targetChat is null)
        {
            return null;
        }

        if (e.OriginalSource is not DependencyObject source)
        {
            return ProjectDropPlacementKind.Before;
        }

        var container = FindVisualAncestor<TreeViewItem>(source);
        if (container is null)
        {
            return ProjectDropPlacementKind.Before;
        }

        var position = e.GetPosition(container);
        return position.Y < container.ActualHeight / 2 ? ProjectDropPlacementKind.Before : ProjectDropPlacementKind.After;
    }

    private void ClearProjectDropIndicators()
    {
        foreach (var item in _projectTree)
        {
            item.ShowDropBefore = false;
            item.ShowDropAfter = false;
            foreach (var chat in item.Chats)
            {
                chat.ShowDropBefore = false;
                chat.ShowDropAfter = false;
            }
        }
    }

    private static string ChatHistoryCacheKey(string projectId, string chatId) => $"{projectId}\u001f{chatId}";

    private ChatHistoryCacheEntry? CurrentChatHistoryCache()
    {
        if (_selectedProject is not ProjectDto project || _selectedChat is not ChatDto chat)
        {
            return null;
        }

        _chatHistoryCache.TryGetValue(ChatHistoryCacheKey(project.Id, chat.Id), out var entry);
        return entry;
    }

    private void RememberSelectedChatHistory()
    {
        RememberCurrentComposerDraft();
        var entry = CurrentChatHistoryCache();
        if (entry is null)
        {
            return;
        }

        UpdateCurrentChatHistoryState();
        if (FindVisualChild<ScrollViewer>(ActiveMessagesList, _ => true) is ScrollViewer scrollViewer)
        {
            entry.VerticalOffset = scrollViewer.VerticalOffset;
        }
    }

    private void ActivateChatHistory(string projectId, string chatId)
    {
        CloseHistorySearch();
        var key = ChatHistoryCacheKey(projectId, chatId);
        if (!_chatHistoryCache.TryGetValue(key, out var entry))
        {
            entry = new ChatHistoryCacheEntry
            {
                ProjectId = projectId,
                ChatId = chatId,
                View = CreateChatHistoryView()
            };
            BindCompactHistoryDisplay(entry.View, entry.Messages);
            entry.Messages.CollectionChanged += (_, _) => HistoryContentChanged(entry);
            ChatConversationPanel.Children.Add(entry.View);
            _chatHistoryCache[key] = entry;
        }

        ActiveMessagesList.Visibility = Visibility.Hidden;
        _messages = entry.Messages;
        _activeMessagesList = entry.View;
        ActiveMessagesList.Visibility = Visibility.Visible;
        System.Windows.Controls.Panel.SetZIndex(ActiveMessagesList, 1);
        _runProgress.Clear();
        HideRunProgress();
        RestoreChatHistoryState(entry);
        if (entry.IsLoaded && (entry.PendingScrollUpdate || entry.WasNearEnd))
        {
            ScheduleHistoryScrollUpdate(entry);
        }
    }

    private void HistoryContentChanged(ChatHistoryCacheEntry entry)
    {
        if (!entry.IsLoaded || entry.SuppressScrollUpdates) return;
        if (!entry.PendingScrollUpdate)
            entry.PendingVerticalOffset = entry.VerticalOffset;
        entry.PendingScrollUpdate = true;
        ScheduleHistoryScrollUpdate(entry);
    }

    private void ScheduleHistoryScrollUpdate(ChatHistoryCacheEntry entry)
    {
        if (entry.ScrollUpdateScheduled || !ConversationTab.IsSelected || !ReferenceEquals(ActiveMessagesList, entry.View)) return;
        entry.ScrollUpdateScheduled = true;
        var interactionVersion = _messageScrollInteractionVersion;
        Dispatcher.BeginInvoke(() =>
        {
            entry.ScrollUpdateScheduled = false;
            if (!ConversationTab.IsSelected || !ReferenceEquals(ActiveMessagesList, entry.View)) return;
            if (_isMessageScrollBarPointerDown) return;
            if (_messageScrollInteractionVersion != interactionVersion)
            {
                entry.PendingScrollUpdate = false;
                if (entry.WasNearEnd) ScheduleHistoryScrollUpdate(entry);
                return;
            }
            if (FindVisualChild<ScrollViewer>(entry.View, _ => true) is not ScrollViewer viewer) return;
            if (entry.WasNearEnd)
                viewer.ScrollToEnd();
            else if (entry.PendingScrollUpdate)
                viewer.ScrollToVerticalOffset(entry.PendingVerticalOffset);
            entry.PendingScrollUpdate = false;
        }, DispatcherPriority.Background);
    }

    private ListBox CreateChatHistoryView()
    {
        var view = new ListBox
        {
            HorizontalContentAlignment = System.Windows.HorizontalAlignment.Stretch,
            ItemsPanel = MessagesList.ItemsPanel,
            ItemContainerStyle = MessagesList.ItemContainerStyle,
            ItemTemplate = MessagesList.ItemTemplate,
            Visibility = Visibility.Hidden
        };
        view.SetValue(ScrollViewer.HorizontalScrollBarVisibilityProperty, MessagesList.GetValue(ScrollViewer.HorizontalScrollBarVisibilityProperty));
        view.SetValue(ScrollViewer.VerticalScrollBarVisibilityProperty, MessagesList.GetValue(ScrollViewer.VerticalScrollBarVisibilityProperty));
        view.SetValue(ScrollViewer.CanContentScrollProperty, MessagesList.GetValue(ScrollViewer.CanContentScrollProperty));
        view.SetValue(VirtualizingPanel.IsVirtualizingProperty, MessagesList.GetValue(VirtualizingPanel.IsVirtualizingProperty));
        view.SetValue(VirtualizingPanel.ScrollUnitProperty, MessagesList.GetValue(VirtualizingPanel.ScrollUnitProperty));
        view.SetValue(VirtualizingPanel.VirtualizationModeProperty, MessagesList.GetValue(VirtualizingPanel.VirtualizationModeProperty));
        view.SetValue(VirtualizingPanel.CacheLengthProperty, MessagesList.GetValue(VirtualizingPanel.CacheLengthProperty));
        view.SetValue(VirtualizingPanel.CacheLengthUnitProperty, MessagesList.GetValue(VirtualizingPanel.CacheLengthUnitProperty));
        view.AddHandler(ScrollViewer.ScrollChangedEvent, new ScrollChangedEventHandler(MessagesList_ScrollChanged));
        view.PreviewKeyDown += MessagesList_PreviewKeyDown;
        view.PreviewMouseWheel += MessagesList_PreviewMouseWheel;
        view.PreviewMouseDown += MessagesList_PreviewMouseDown;
        view.PreviewMouseUp += MessagesList_PreviewMouseUp;
        Grid.SetRow(view, 1);
        return view;
    }

    private static void BindCompactHistoryDisplay(ListBox view, ObservableCollection<MessageDto> messages)
    {
        // Keep the source intact for paging, deduplication and run replay.
        // Only the view drops intermediate events preceding displayed prose.
        var cutoff = DateTimeOffset.MinValue;
        static bool IsProse(MessageDto message) =>
            message.Role.Equals("assistant", StringComparison.OrdinalIgnoreCase)
            && (message.Kind.Equals("work", StringComparison.OrdinalIgnoreCase)
                || message.Kind.Equals("conclusion", StringComparison.OrdinalIgnoreCase))
            && !string.IsNullOrWhiteSpace(message.Content);
        var display = new ListCollectionView(messages);
        Predicate<object> filter = item => item is MessageDto message
            && (!(message.IsInlineStatus || message.IsActivityIndicator)
                || MessageCreatedAt(message) > cutoff);
        display.Filter = filter;
        messages.CollectionChanged += (_, change) =>
        {
            var nextCutoff = cutoff;
            if (change.Action == System.Collections.Specialized.NotifyCollectionChangedAction.Reset)
            {
                nextCutoff = DateTimeOffset.MinValue;
            }
            if (change.NewItems is not null)
            {
                foreach (MessageDto message in change.NewItems)
                {
                    if (IsProse(message))
                        nextCutoff = DateTimeOffset.Compare(MessageCreatedAt(message), nextCutoff) > 0
                            ? MessageCreatedAt(message) : nextCutoff;
                }
            }
            if (nextCutoff == cutoff) return;
            cutoff = nextCutoff;
            using (display.DeferRefresh())
            {
                display.Filter = null;
                display.Filter = filter;
            }
        };
        view.ItemsSource = display;
    }

    private void RestoreChatHistoryState(ChatHistoryCacheEntry entry)
    {
        _hasMoreOlderMessages = entry.HasMoreOlderMessages;
        _messageTotalCount = entry.TotalCount;
        _savedMessageVerticalOffset = entry.VerticalOffset;
    }

    private void MarkCurrentChatHistoryLoaded()
    {
        if (CurrentChatHistoryCache() is not ChatHistoryCacheEntry entry)
        {
            return;
        }

        entry.IsLoaded = true;
        entry.WasNearEnd = true;
        UpdateCurrentChatHistoryState();
        ScheduleHistoryScrollUpdate(entry);
    }

    private void UpdateCurrentChatHistoryState()
    {
        if (CurrentChatHistoryCache() is not ChatHistoryCacheEntry entry ||
            !ReferenceEquals(entry.Messages, _messages))
        {
            return;
        }

        entry.HasMoreOlderMessages = _hasMoreOlderMessages;
        entry.TotalCount = _messageTotalCount;
        entry.VerticalOffset = _savedMessageVerticalOffset;
    }

    private void ShowEmptyMessageCollection()
    {
        CloseHistorySearch();
        ActiveMessagesList.Visibility = Visibility.Hidden;
        _messages = new ObservableCollection<MessageDto>();
        _activeMessagesList = MessagesList;
        MessagesList.ItemsSource = _messages;
        _hasMoreOlderMessages = false;
        _messageTotalCount = 0;
        _savedMessageVerticalOffset = 0;
    }

    private void RemoveChatHistoryCache(string key)
    {
        if (!_chatHistoryCache.Remove(key, out var entry))
        {
            return;
        }
        ChatConversationPanel.Children.Remove(entry.View);
    }

    private void ClearChatHistoryCache()
    {
        foreach (var entry in _chatHistoryCache.Values)
        {
            ChatConversationPanel.Children.Remove(entry.View);
        }
        _chatHistoryCache.Clear();
    }

    private async Task RefreshMessagesAsync(bool forceReload = false)
    {
        using var phase = EnterUiPhase("RefreshMessages");
        if (_selectedProject is ProjectDto selectedProject && _selectedChat is ChatDto selectedChat &&
            (CurrentChatHistoryCache() is not ChatHistoryCacheEntry currentEntry ||
             !ReferenceEquals(currentEntry.Messages, _messages)))
        {
            ActivateChatHistory(selectedProject.Id, selectedChat.Id);
        }
        if (_selectedProject is not ProjectDto project || _selectedChat is not ChatDto chat ||
            CurrentChatHistoryCache() is not ChatHistoryCacheEntry entry)
        {
            return;
        }
        var generation = _selectionGeneration;
        bool IsCurrent() => IsSelectionCurrent(generation, project.Id, chat.Id)
            && ReferenceEquals(CurrentChatHistoryCache(), entry)
            && ReferenceEquals(_messages, entry.Messages)
            && ReferenceEquals(ActiveMessagesList, entry.View);

        while (IsCurrent())
        {
            if (!forceReload && entry.IsLoaded) return;
            if (entry.LoadTask is Task previous)
            {
                var previousGeneration = entry.LoadSelectionGeneration;
                await previous;
                if (!IsCurrent()) return;
                if (ReferenceEquals(entry.LoadTask, previous)) entry.LoadTask = null;
                // A failure for this selection is reported by that load. Do
                // not silently retry it; only a newer selection starts again.
                if (previousGeneration == generation || entry.IsLoaded) return;
                continue;
            }

            entry.LoadSelectionGeneration = generation;
            var task = LoadMessagesForSelectionAsync(project, chat, IsCurrent);
            entry.LoadTask = task;
            try { await task; }
            finally { if (ReferenceEquals(entry.LoadTask, task)) entry.LoadTask = null; }
            return;
        }
    }

    private async Task LoadMessagesForSelectionAsync(ProjectDto project, ChatDto chat, Func<bool> isCurrent)
    {
        _messages.Clear();
        _hasMoreOlderMessages = false;
        _messageTotalCount = 0;
        _runProgress.Clear();
        HideRunProgress();
        await Dispatcher.Yield(DispatcherPriority.Background);
        if (!isCurrent()) return;
        var startedAt = DateTimeOffset.Now;
        var heartbeat = new DispatcherTimer { Interval = TimeSpan.FromSeconds(1) };
        heartbeat.Tick += (_, _) =>
        {
            if (!isCurrent()) return;
            var elapsed = DateTimeOffset.Now - startedAt;
            var message = $"Loading history... | {elapsed:mm\\:ss} | {chat.Title}";
            StatusText.Text = message;
            if (ChatHistoryLoadingOverlay.Visibility == Visibility.Visible &&
                _selectedChat?.Id == chat.Id)
            {
                ChatHistoryLoadingText.Text = $"チャット履歴を読み込み中... {elapsed:mm\\:ss}\n{chat.Title}";
            }
        };
        heartbeat.Start();
        try
        {
            using var timeout = new CancellationTokenSource(InitialMessageLoadTimeout);
            var page = await _client.ListMessagePageAsync(project.Id, chat.Id, InitialMessagePageSize, cancellationToken: timeout.Token);
            if (!isCurrent()) return;
            var loadedMessages = OrderMessages(page?.Messages ?? []).ToList();
            _hasMoreOlderMessages = page?.HasMoreBefore ?? false;
            _messageTotalCount = page?.TotalCount ?? loadedMessages.Count;
            MarkSelectedConversationSeen();
            SetHistorySpacer();
            await AddLoadedMessagesAndPositionAsync(loadedMessages, startedAt, chat.Title, isCurrent);
            if (!isCurrent()) return;
            await LoadComposerHistoryAsync(project, chat);
            if (!isCurrent()) return;
            UpdateHistorySpacer();
            MarkCurrentChatHistoryLoaded();
            var elapsed = DateTimeOffset.Now - startedAt;
            StatusText.Text = $"history loaded | {LoadedHistoryMessageCount()} message(s) | {elapsed.TotalSeconds:F1}s";
            UpdateCommandButtonState();
        }
        catch (OperationCanceledException)
        {
            if (!isCurrent()) return;
            StatusText.Text = $"message load timeout | {chat.Title}";
            UpdateCommandButtonState();
        }
        catch (Exception ex)
        {
            if (!isCurrent()) return;
            StatusText.Text = $"message load error | {ShortError(ex)}";
            UpdateCommandButtonState();
        }
        finally
        {
            heartbeat.Stop();
        }
    }

    private async Task LoadComposerHistoryAsync(ProjectDto project, ChatDto chat)
    {
        try
        {
            using var timeout = new CancellationTokenSource(InitialMessageLoadTimeout);
            var entries = await _client.ListInputHistoryAsync(project.Id, chat.Id, timeout.Token);
            if (_selectedProject?.Id != project.Id || _selectedChat?.Id != chat.Id)
            {
                return;
            }

            var loadedHistory = (entries ?? [])
                .Where(entry => !string.IsNullOrWhiteSpace(entry))
                .Select(entry => entry.Trim())
                .ToList();
            var history = GetComposerHistory(chat.Id);
            var mergedHistory = loadedHistory.ToList();
            foreach (var entry in history)
            {
                if (!mergedHistory.Contains(entry, StringComparer.Ordinal))
                {
                    mergedHistory.Add(entry);
                }
            }
            history.Clear();
            history.AddRange(mergedHistory.TakeLast(ComposerHistoryLimit));
            _composerHistoryContextChatId = chat.Id;
            _composerHistoryIndex = null;
            _composerHistoryDraft = "";
        }
        catch (OperationCanceledException)
        {
            WritePerformanceLog("composer-history-load-timeout", $"chatId={LogText(chat.Id)}");
        }
        catch (Exception ex)
        {
            WritePerformanceLog("composer-history-load-error", $"chatId={LogText(chat.Id)} type={LogText(ex.GetType().Name)} message={LogText(ex.Message)}");
        }
    }

    private async Task AddLoadedMessagesAndPositionAsync(IReadOnlyList<MessageDto> messages, DateTimeOffset startedAt, string chatTitle, Func<bool> isCurrent)
    {
        using var phase = EnterUiPhase("AddLoadedMessagesAndPosition");
        var targetMessages = _messages;
        var targetView = ActiveMessagesList;
        var insertIndex = targetMessages.Any(message => message.Id == HistorySpacerMessageId) ? 1 : 0;
        var previousOpacity = targetView.Opacity;
        var previousHitTestVisibility = targetView.IsHitTestVisible;
        targetView.Opacity = 0;
        targetView.IsHitTestVisible = false;
        try
        {
            HistoryMessageMerge.PrependMissing(targetMessages, messages, message => message.Id, insertIndex);

            var elapsed = DateTimeOffset.Now - startedAt;
            SetBusyMessage($"Loading history... | {elapsed:mm\\:ss} | {messages.Count}/{messages.Count} | {chatTitle}");
            await Dispatcher.Yield(DispatcherPriority.Render);
            await Task.Delay(InitialHistoryLayoutSettleDelay);

            if (!isCurrent() || !ReferenceEquals(_messages, targetMessages) || !ReferenceEquals(ActiveMessagesList, targetView))
            {
                return;
            }

            PositionHistoryAtEnd(targetView, targetMessages);
            await Dispatcher.Yield(DispatcherPriority.Render);
            if (!isCurrent() || !ReferenceEquals(_messages, targetMessages) || !ReferenceEquals(ActiveMessagesList, targetView))
            {
                return;
            }

            PositionHistoryAtEnd(targetView, targetMessages);
        }
        finally
        {
            targetView.Opacity = previousOpacity;
            targetView.IsHitTestVisible = previousHitTestVisibility;
        }
    }

    private static void PositionHistoryAtEnd(ListBox targetView, IReadOnlyList<MessageDto> targetMessages)
    {
        var lastMessage = targetView.Items.OfType<MessageDto>().LastOrDefault(IsRealHistoryMessage);
        if (lastMessage is null)
        {
            return;
        }

        targetView.ScrollIntoView(lastMessage);
        targetView.UpdateLayout();
        if (targetView.ItemContainerGenerator.ContainerFromItem(lastMessage) is FrameworkElement container)
        {
            container.BringIntoView();
            targetView.UpdateLayout();
        }
        if (FindVisualChild<ScrollViewer>(targetView, _ => true) is ScrollViewer scrollViewer)
        {
            scrollViewer.ScrollToEnd();
            targetView.UpdateLayout();
        }
    }

    private async void MessageRefreshTimer_Tick(object? sender, EventArgs e)
    {
        if (_isRestartingDaemon || _isPollingChatTree || _isPollingMessages || _isLoadingMessages)
        {
            return;
        }

        if (DateTimeOffset.Now >= _nextChatTreePollAt)
        {
            _isPollingChatTree = true;
            _nextChatTreePollAt = DateTimeOffset.Now.AddSeconds(5);
            try
            {
                await LoadProjectChatsForTreeAsync(null, null, markUpdatedChats: true);
            }
            catch (Exception ex)
            {
                WritePerformanceLog("background-chat-tree-refresh-error", $"type={LogText(ex.GetType().Name)} message={LogText(ex.Message)}");
            }
            finally
            {
                _isPollingChatTree = false;
            }
        }

        if (SelectedActiveRun() is not null)
        {
            return;
        }
        if (DateTimeOffset.Now < _nextBackgroundMessagePollAt)
        {
            return;
        }
        if (_selectedProject is not ProjectDto project || _selectedChat is not ChatDto chat)
        {
            return;
        }

        _isPollingMessages = true;
        try
        {
            var projectId = project.Id;
            var chatId = chat.Id;
            using var timeout = new CancellationTokenSource(BackgroundMessagePollTimeout);
            var page = await _client.ListMessagePageAsync(projectId, chatId, BackgroundMessagePageSize, cancellationToken: timeout.Token);
            if (_selectedProject?.Id != projectId || _selectedChat?.Id != chatId)
            {
                return;
            }
            var incomingMessages = OrderMessages(page?.Messages ?? []).ToList();
            var oldestLoaded = _messages.FirstOrDefault(IsRealHistoryMessage);
            if (oldestLoaded is null)
            {
                _hasMoreOlderMessages = page?.HasMoreBefore == true || incomingMessages.Count > InitialMessagePageSize;
                incomingMessages = incomingMessages.TakeLast(InitialMessagePageSize).ToList();
            }
            else if (_hasMoreOlderMessages)
            {
                // Refresh the loaded range and its tail without filling the older pages.
                var oldestLoadedAt = MessageCreatedAt(oldestLoaded);
                var boundary = incomingMessages.FindIndex(message => message.Id == oldestLoaded.Id);
                if (boundary >= 0)
                {
                    incomingMessages.RemoveRange(0, boundary);
                }
                else
                {
                    incomingMessages.RemoveAll(message => MessageCreatedAt(message) < oldestLoadedAt);
                }
            }
            _messageTotalCount = page?.TotalCount ?? _messageTotalCount;

            var shouldFollowNewMessages = IsMessagesScrolledNearEnd();
            var added = AppendNewMessages(incomingMessages);
            if (added > 0)
            {
                StatusText.Text = $"history updated | +{added} message(s)";
                if (shouldFollowNewMessages)
                {
                    ScrollMessagesToEnd();
                }
            }
            UpdateHistorySpacer();
            UpdateCurrentChatHistoryState();
            UpdateCommandButtonState();
        }
        catch (OperationCanceledException)
        {
            _nextBackgroundMessagePollAt = DateTimeOffset.Now.AddSeconds(30);
            WritePerformanceLog("history-refresh-timeout", $"chatId={LogText(_selectedChat?.Id ?? "")} backoffSeconds=30");
            UpdateCommandButtonState();
        }
        catch (Exception ex)
        {
            _nextBackgroundMessagePollAt = DateTimeOffset.Now.AddSeconds(15);
            WritePerformanceLog("history-refresh-error", $"type={LogText(ex.GetType().Name)} message={LogText(ex.Message)} backoffSeconds=15");
            UpdateCommandButtonState();
        }
        finally
        {
            _isPollingMessages = false;
        }
    }

    private int AppendNewMessages(IEnumerable<MessageDto> orderedMessages)
    {
        using var phase = EnterUiPhase("AppendNewMessages");
        RemoveComposerHint();
        var existingIds = _messages.Select(message => message.Id).ToHashSet(StringComparer.Ordinal);
        var existingLocalSignatures = _messages
            .Where(message => message.Id.StartsWith("local-", StringComparison.Ordinal))
            .Select(MessageSignature)
            .ToHashSet(StringComparer.Ordinal);
        var added = 0;
        foreach (var message in orderedMessages)
        {
            if (existingIds.Contains(message.Id))
            {
                continue;
            }
            if (LocalMessageAlreadyRepresents(message, existingLocalSignatures))
            {
                continue;
            }
            InsertMessageInChronologicalOrder(message);
            existingIds.Add(message.Id);
            added++;
        }
        return added;
    }

    private bool LocalMessageAlreadyRepresents(MessageDto message, HashSet<string> existingLocalSignatures)
    {
        if (message.Id.StartsWith("local-", StringComparison.Ordinal))
        {
            return false;
        }
        if (existingLocalSignatures.Contains(MessageSignature(message)))
        {
            return true;
        }

        var localMessages = _messages
            .Where(item => item.Id.StartsWith("local-", StringComparison.Ordinal) &&
                           item.Role.Equals(message.Role, StringComparison.OrdinalIgnoreCase))
            .ToList();
        if (localMessages.Count == 0)
        {
            return false;
        }
        var incomingSignature = MessageContentSignature(message.Content);
        if (string.IsNullOrWhiteSpace(incomingSignature))
        {
            return false;
        }
        if (localMessages.Any(item => MessageContentSignature(item.Content) == incomingSignature))
        {
            return true;
        }
        if (!string.IsNullOrWhiteSpace(message.RunId) &&
            localMessages.Any(item => item.RunId == message.RunId))
        {
            WritePerformanceLog("message-local-content-mismatch", MessageDebugText(message, "run"));
        }
        return false;
    }

    private static string MessageDebugText(MessageDto message, string reason)
    {
        return $"reason={LogText(reason)} id={LogText(message.Id)} role={LogText(message.Role)} kind={LogText(message.Kind)} runId={LogText(message.RunId)} chars={message.Content.Length}";
    }

    private int LoadedHistoryMessageCount() => _messages.Count(IsRealHistoryMessage);

    private MessageDto HistorySpacerMessage(double height) => new(
        HistorySpacerMessageId,
        _selectedChat?.Id ?? "",
        "spacer",
        "",
        null,
        DateTimeOffset.MinValue.ToString("O"),
        "spacer",
        SpacerHeight: height,
        SpacerIsLoading: _isLoadingOlderMessages);

    private void SetHistorySpacer()
    {
        // Imported JSONL pages intentionally avoid a full scan for an exact count.
        var height = _hasMoreOlderMessages
            ? UnloadedHistoryIndicatorHeight
            : 0;
        var existingIndex = _messages.ToList().FindIndex(message => message.Id == HistorySpacerMessageId);
        if (height <= 0)
        {
            if (existingIndex >= 0)
            {
                _messages.RemoveAt(existingIndex);
            }
            return;
        }

        var spacer = HistorySpacerMessage(height);
        if (existingIndex >= 0)
        {
            var existing = _messages[existingIndex];
            if (Math.Abs(existing.SpacerHeight - spacer.SpacerHeight) < 0.1 &&
                existing.SpacerIsLoading == spacer.SpacerIsLoading &&
                existing.ChatId == spacer.ChatId)
            {
                return;
            }
            _messages[existingIndex] = spacer;
        }
        else
        {
            _messages.Insert(0, spacer);
        }
    }

    private void UpdateHistorySpacer()
    {
        SetHistorySpacer();
    }

    private double HistorySpacerHeight()
    {
        return _messages.FirstOrDefault(message => message.Id == HistorySpacerMessageId)?.SpacerHeight ?? 0;
    }

    private static string MessageSignature(MessageDto message)
    {
        return $"{message.Role}\u001f{MessageContentSignature(message.Content)}";
    }

    private static bool IsRealHistoryMessage(MessageDto message)
    {
        return !message.Id.StartsWith("local-", StringComparison.Ordinal)
            && !message.Role.Equals("spacer", StringComparison.OrdinalIgnoreCase);
    }

    private static string MessageContentSignature(string content)
    {
        var text = content.Split(["\n\nAttachments:"], 2, StringSplitOptions.None)[0];
        return string.Join(" ", text.Split((char[]?)null, StringSplitOptions.RemoveEmptyEntries));
    }

    private static IEnumerable<MessageDto> OrderMessages(IEnumerable<MessageDto> messages)
    {
        var rows = messages.ToList();
        return rows.All(message => message.HistorySequence.HasValue)
            ? rows.OrderBy(message => message.HistorySequence)
            : rows.OrderBy(MessageCreatedAt).ThenBy(message => message.HistorySequence ?? long.MaxValue)
                .ThenBy(message => message.Id, StringComparer.Ordinal);
    }

    private static DateTimeOffset MessageCreatedAt(MessageDto message)
    {
        return DateTimeOffset.TryParse(
            message.CreatedAt,
            CultureInfo.InvariantCulture,
            DateTimeStyles.AssumeUniversal | DateTimeStyles.AdjustToUniversal,
            out var timestamp)
            ? timestamp
            : DateTimeOffset.MinValue;
    }

    private void ScrollMessagesToEnd()
    {
        if (_messages.Count == 0)
        {
            return;
        }
        SetCurrentChatFollowNewMessages(true);
        var targetView = ActiveMessagesList;
        var targetMessages = _messages;
        var interactionVersion = _messageScrollInteractionVersion;
        Dispatcher.BeginInvoke(() =>
        {
            if (!ReferenceEquals(ActiveMessagesList, targetView) ||
                !ReferenceEquals(_messages, targetMessages) ||
                _messageScrollInteractionVersion != interactionVersion)
            {
                return;
            }
            if (FindVisualChild<ScrollViewer>(targetView, _ => true) is ScrollViewer scrollViewer)
            {
                scrollViewer.ScrollToEnd();
                return;
            }
            if (targetView.Items.Count > 0)
            {
                targetView.ScrollIntoView(targetView.Items[targetView.Items.Count - 1]);
            }
        }, System.Windows.Threading.DispatcherPriority.Background);
    }

    private void ScrollMessagesToEndThrottled()
    {
        var now = DateTimeOffset.Now;
        if (now - _lastMessageAutoScrollAt < AutoScrollInterval)
        {
            return;
        }

        _lastMessageAutoScrollAt = now;
        ScrollMessagesToEnd();
    }

    private void MainTabs_SelectionChanged(object sender, SelectionChangedEventArgs e)
    {
        if (!ReferenceEquals(e.OriginalSource, MainTabs))
        {
            return;
        }

        if (ReferenceEquals(MainTabs.SelectedItem, ConversationTab))
        {
            MarkSelectedConversationSeen();
            if (CurrentChatHistoryCache() is { IsLoaded: true } entry && (entry.PendingScrollUpdate || entry.WasNearEnd))
                ScheduleHistoryScrollUpdate(entry);
        }
        _ = RefreshChatHistorySizeAsync();
        SaveUiState();
    }

    private bool IsMessagesScrolledNearEnd()
    {
        if (CurrentChatHistoryCache() is ChatHistoryCacheEntry entry)
            return entry.WasNearEnd;
        return IsMessagesViewportNearEnd();
    }

    private bool IsMessagesViewportNearEnd()
    {
        if (FindVisualChild<ScrollViewer>(ActiveMessagesList, _ => true) is not ScrollViewer scrollViewer)
        {
            return false;
        }
        return ChatScrollFollowPolicy.IsNearEnd(scrollViewer.VerticalOffset, scrollViewer.ViewportHeight, scrollViewer.ExtentHeight);
    }

    private void SetCurrentChatFollowNewMessages(bool follow)
    {
        if (CurrentChatHistoryCache() is ChatHistoryCacheEntry entry)
        {
            entry.WasNearEnd = follow;
        }
    }

    private void UpdateCurrentChatFollowFromViewport()
    {
        SetCurrentChatFollowNewMessages(IsMessagesViewportNearEnd());
    }

    private async void MessagesList_PreviewKeyDown(object sender, System.Windows.Input.KeyEventArgs e)
    {
        if (e.Key == Key.Home)
        {
            _messageScrollInteractionVersion++;
            e.Handled = true;
            if (ActiveMessagesList.Items.Count > 0)
            {
                ActiveMessagesList.ScrollIntoView(ActiveMessagesList.Items[0]);
            }
            SetCurrentChatFollowNewMessages(false);
            if (FindVisualChild<ScrollViewer>(ActiveMessagesList, _ => true) is ScrollViewer scrollViewer)
            {
                await LoadOlderMessagesIfNeededAsync(scrollViewer);
            }
        }
        else if (e.Key == Key.End)
        {
            _messageScrollInteractionVersion++;
            e.Handled = true;
            ScrollMessagesToEnd();
        }
        else if (e.Key == Key.PageUp)
        {
            _messageScrollInteractionVersion++;
            e.Handled = true;
            if (FindVisualChild<ScrollViewer>(ActiveMessagesList, _ => true) is ScrollViewer scrollViewer)
            {
                SetCurrentChatFollowNewMessages(ChatScrollFollowPolicy.IsNearEnd(
                    Math.Max(0, scrollViewer.VerticalOffset - scrollViewer.ViewportHeight), scrollViewer.ViewportHeight, scrollViewer.ExtentHeight));
                ScrollMessagesByPage(-1);
                await LoadOlderMessagesIfNeededAsync(scrollViewer);
            }
        }
        else if (e.Key == Key.PageDown)
        {
            _messageScrollInteractionVersion++;
            e.Handled = true;
            if (FindVisualChild<ScrollViewer>(ActiveMessagesList, _ => true) is ScrollViewer scrollViewer)
                SetCurrentChatFollowNewMessages(ChatScrollFollowPolicy.IsNearEnd(
                    scrollViewer.VerticalOffset + scrollViewer.ViewportHeight, scrollViewer.ViewportHeight, scrollViewer.ExtentHeight));
            ScrollMessagesByPage(1);
        }
        else if (e.Key is Key.Up or Key.Down)
        {
            _messageScrollInteractionVersion++;
            var view = ActiveMessagesList;
            var interactionVersion = _messageScrollInteractionVersion;
            SetCurrentChatFollowNewMessages(false);
            _ = Dispatcher.BeginInvoke(() =>
            {
                if (ReferenceEquals(ActiveMessagesList, view) && _messageScrollInteractionVersion == interactionVersion)
                    UpdateCurrentChatFollowFromViewport();
            }, DispatcherPriority.Background);
        }
    }

    private async void MessagesList_PreviewMouseWheel(object sender, MouseWheelEventArgs e)
    {
        _messageScrollInteractionVersion++;
        if (FindVisualChild<ScrollViewer>(ActiveMessagesList, _ => true) is not ScrollViewer scrollViewer)
        {
            return;
        }

        var targetOffset = Math.Max(0, scrollViewer.VerticalOffset - e.Delta);
        SetCurrentChatFollowNewMessages(ChatScrollFollowPolicy.IsNearEnd(
            targetOffset, scrollViewer.ViewportHeight, scrollViewer.ExtentHeight));
        scrollViewer.ScrollToVerticalOffset(targetOffset);
        e.Handled = true;
        await LoadOlderMessagesIfNeededAsync(scrollViewer);
    }

    private void MessagesList_ScrollChanged(object sender, ScrollChangedEventArgs e)
    {
        if (!ReferenceEquals(sender, ActiveMessagesList))
        {
            return;
        }
        if (FindVisualChild<ScrollViewer>(ActiveMessagesList, _ => true) is ScrollViewer scrollViewer)
        {
            if (!ReferenceEquals(e.OriginalSource, scrollViewer)) return;
            if (_isMessageScrollBarPointerDown && e.VerticalChange != 0)
            {
                _messageScrollInteractionVersion++;
            }
            if (ConversationTab.IsSelected)
            {
                _savedMessageVerticalOffset = scrollViewer.VerticalOffset;
                if (CurrentChatHistoryCache() is ChatHistoryCacheEntry entry)
                {
                    entry.VerticalOffset = scrollViewer.VerticalOffset;
                    if (entry.IsLoaded && entry.WasNearEnd && !_isMessageScrollBarPointerDown &&
                        (e.ExtentHeightChange != 0 || e.ViewportHeightChange != 0))
                        ScheduleHistoryScrollUpdate(entry);
                }
            }
        }
    }

    private async Task LoadOlderMessagesIfNeededAsync(ScrollViewer scrollViewer)
    {
        if (!_hasMoreOlderMessages || _isLoadingOlderMessages || _isLoadingMessages)
        {
            return;
        }
        if (!IsUnloadedHistoryNearViewport(scrollViewer))
        {
            return;
        }
        if (_selectedProject is not ProjectDto project || _selectedChat is not ChatDto chat)
        {
            return;
        }
        var oldest = _messages.FirstOrDefault(IsRealHistoryMessage);
        if (oldest is null)
        {
            return;
        }

        _isLoadingOlderMessages = true;
        var targetEntry = CurrentChatHistoryCache();
        if (targetEntry is not null) targetEntry.SuppressScrollUpdates = true;
        try { UpdateHistorySpacer(); }
        finally { if (targetEntry is not null) targetEntry.SuppressScrollUpdates = false; }
        var targetView = ActiveMessagesList;
        var targetMessages = _messages;
        try
        {
            StatusText.Text = $"older history loading | {LoadedHistoryMessageCount()} message(s)";
            var page = await _client.ListMessagePageAsync(project.Id, chat.Id, OlderMessagePageSize, oldest.CreatedAt, oldest.Id);
            if (_selectedProject?.Id != project.Id || _selectedChat?.Id != chat.Id)
            {
                return;
            }
            _hasMoreOlderMessages = page?.HasMoreBefore ?? false;
            _messageTotalCount = page?.TotalCount ?? _messageTotalCount;
            if (!_hasMoreOlderMessages)
            {
                SetChatUnloadedHistoryIndicator(chat.Id, false);
            }
            var existingIds = _messages.Select(message => message.Id).ToHashSet(StringComparer.Ordinal);
            var olderMessages = OrderMessages(page?.Messages ?? [])
                .Where(message => !existingIds.Contains(message.Id))
                .ToList();
            // The user may have scrolled while the request was in flight.
            // Capture the current position immediately before changing the list.
            var position = new HistoryScrollPosition(
                scrollViewer.VerticalOffset, scrollViewer.ExtentHeight, _messageScrollInteractionVersion,
                scrollViewer.VerticalOffset + scrollViewer.ViewportHeight >= scrollViewer.ExtentHeight - 1);
            var insertIndex = _messages.Any(message => message.Id == HistorySpacerMessageId) ? 1 : 0;
            if (targetEntry is not null) targetEntry.SuppressScrollUpdates = true;
            try
            {
                for (var index = olderMessages.Count - 1; index >= 0; index--)
                {
                    _messages.Insert(insertIndex, olderMessages[index]);
                }
                UpdateHistorySpacer();
            }
            finally { if (targetEntry is not null) targetEntry.SuppressScrollUpdates = false; }
            await Dispatcher.Yield(DispatcherPriority.Background);
            if (!ReferenceEquals(ActiveMessagesList, targetView) || !ReferenceEquals(_messages, targetMessages))
            {
                return;
            }
            if (position.OffsetAfterInsertion(scrollViewer.ExtentHeight, scrollViewer.ViewportHeight, _messageScrollInteractionVersion) is double offset)
            {
                scrollViewer.ScrollToVerticalOffset(offset);
            }
            StatusText.Text = $"history loaded | {LoadedHistoryMessageCount()} message(s)";
            UpdateCurrentChatHistoryState();
        }
        catch (Exception ex)
        {
            StatusText.Text = $"older history error | {ShortError(ex)}";
        }
        finally
        {
            _isLoadingOlderMessages = false;
            if (ReferenceEquals(CurrentChatHistoryCache(), targetEntry))
            {
                if (targetEntry is not null) targetEntry.SuppressScrollUpdates = true;
                try { UpdateHistorySpacer(); }
                finally { if (targetEntry is not null) targetEntry.SuppressScrollUpdates = false; }
            }
            UpdateCurrentChatHistoryState();
        }
    }

    private bool IsUnloadedHistoryNearViewport(ScrollViewer scrollViewer)
    {
        var spacerHeight = HistorySpacerHeight();
        if (spacerHeight <= 0)
        {
            return false;
        }

        return scrollViewer.VerticalOffset <= spacerHeight + Math.Max(160, scrollViewer.ViewportHeight * 0.5);
    }

    private void ScrollMessagesByPage(int direction)
    {
        if (FindVisualChild<ScrollViewer>(ActiveMessagesList, _ => true) is not ScrollViewer scrollViewer)
        {
            return;
        }

        var page = scrollViewer.ViewportHeight > 0 ? scrollViewer.ViewportHeight : 10;
        scrollViewer.ScrollToVerticalOffset(scrollViewer.VerticalOffset + direction * page);
    }

    private void MessagesList_PreviewMouseDown(object sender, MouseButtonEventArgs e)
    {
        _messageScrollInteractionVersion++;
        var source = e.OriginalSource as DependencyObject;
        _isMessageScrollBarPointerDown = source is not null &&
            FindVisualAncestor<System.Windows.Controls.Primitives.ScrollBar>(source) is not null;
        if (_isMessageScrollBarPointerDown)
        {
            SetCurrentChatFollowNewMessages(false);
        }
        if (source is not null &&
            FindVisualAncestor<System.Windows.Documents.Hyperlink>(source) is not null)
        {
            return;
        }
        ActiveMessagesList.Focus();
    }

    private async void MessagesList_PreviewMouseUp(object sender, MouseButtonEventArgs e)
    {
        var wasScrollBarOperation = _isMessageScrollBarPointerDown;
        _isMessageScrollBarPointerDown = false;
        if (!wasScrollBarOperation ||
            !ReferenceEquals(sender, ActiveMessagesList) ||
            FindVisualChild<ScrollViewer>(ActiveMessagesList, _ => true) is not ScrollViewer scrollViewer)
        {
            return;
        }
        UpdateCurrentChatFollowFromViewport();
        if (CurrentChatHistoryCache() is { PendingScrollUpdate: true } entry)
        {
            if (!entry.WasNearEnd) entry.PendingVerticalOffset = scrollViewer.VerticalOffset;
            ScheduleHistoryScrollUpdate(entry);
        }
        await LoadOlderMessagesIfNeededAsync(scrollViewer);
    }

    private async Task RefreshFilesAsync(string path)
    {
        var generation = ++_fileTreeGeneration;
        var project = _selectedProject;
        _fileTreeProjectId = project?.Id;
        _fileTreeRootPath = path;
        _fileTreeRootRevision = null;
        _files.Clear();
        ResetFileSelection(path);
        if (project is null)
        {
            return;
        }
        BeginActivity(path.Length == 0 ? "ファイルを読み込み中..." : $"ファイルを読み込み中... | {path}");
        try
        {
            var listing = await _client.ListFilesAsync(project.Id, path);
            if (IsCurrentFileTree(project.Id, generation) && listing?.Entries is { } entries)
            {
                FileTreeItem.Reconcile(_files, entries);
                _fileTreeRootRevision = listing.Revision;
            }
        }
        catch (Exception ex)
        {
            if (IsCurrentFileTree(project.Id, generation))
                StatusText.Text = $"file list error | {ShortError(ex)}";
        }
        finally
        {
            if (IsCurrentFileTree(project.Id, generation)) _fileTreeRootRevision ??= "unknown";
            EndActivity();
        }
    }

    private bool IsCurrentFileTree(string projectId, int generation) =>
        generation == _fileTreeGeneration && _fileTreeProjectId == projectId && _selectedProject?.Id == projectId;

    private void ResetFileSelection(string directory)
    {
        _currentDirectoryPath = directory;
        _currentFilePath = "";
        FilePathText.Text = directory.Length == 0 ? "/" : directory;
        ClearFilePreview();
        UpdateCommandButtonState();
    }

    private void ApplyFileTreeListing(ObservableCollection<FileTreeItem> items, FileListDto listing)
    {
        if (listing.Entries is not { } entries) return;
        var removed = FileTreeItem.Reconcile(items, entries);
        if (removed.Any(item => ContainsFilePath(item.Path, _currentDirectoryPath) || ContainsFilePath(item.Path, _currentFilePath)))
            ResetFileSelection(listing.Path);
    }

    private static bool ContainsFilePath(string parent, string path) =>
        path == parent || path.StartsWith(parent + "/", StringComparison.Ordinal);

    private async void FileTreeRefreshTimer_Tick(object? sender, EventArgs e)
    {
        if (_isClosing || _isRestartingDaemon || _isRefreshingFileTree || !_isDaemonHttpReady ||
            !ReferenceEquals(MainTabs.SelectedItem, FilesTab) ||
            _fileTreeProjectId is not { } projectId || _fileTreeRootRevision is not { } revision ||
            !IsCurrentFileTree(projectId, _fileTreeGeneration))
        {
            return;
        }

        _isRefreshingFileTree = true;
        var generation = _fileTreeGeneration;
        try
        {
            using var timeout = new CancellationTokenSource(FilePreviewRefreshTimeout);
            await RefreshDirectoryAsync(_files, _fileTreeRootPath, revision, null, timeout.Token);
        }
        catch (OperationCanceledException)
        {
            WritePerformanceLog("file-tree-refresh-timeout", $"projectId={LogText(projectId)}");
        }
        catch (Exception ex)
        {
            WritePerformanceLog("file-tree-refresh-error", $"projectId={LogText(projectId)} message={LogText(ex.Message)}");
        }
        finally
        {
            _isRefreshingFileTree = false;
        }

        async Task RefreshDirectoryAsync(ObservableCollection<FileTreeItem> items, string path, string previousRevision,
            FileTreeItem? directory, CancellationToken cancellationToken)
        {
            bool IsCurrent() => !_isClosing && !_isRestartingDaemon && IsCurrentFileTree(projectId, generation) &&
                ReferenceEquals(MainTabs.SelectedItem, FilesTab);
            if (!IsCurrent()) return;
            var listing = await _client.CheckFileListAsync(projectId, path, previousRevision, cancellationToken);
            if (listing is null || !IsCurrent()) return;
            ApplyFileTreeListing(items, listing);
            if (directory is null) _fileTreeRootRevision = listing.Revision;
            else if (listing.Revision != previousRevision) directory.SetDirectoryRevision(listing.Revision);

            // Check loaded directories whose rows are visible, including an empty
            // directory that no longer has an expander. Do not visit hidden descendants.
            if (directory is not null && !directory.IsExpanded) return;
            foreach (var child in items.Where(item => item.IsDirectory && item.IsLoaded && !item.IsLoading).ToArray())
                await RefreshDirectoryAsync(child.Children, child.Path, child.DirectoryRevision, child, cancellationToken);
        }
    }

    private async Task RefreshDiagnosticsAsync()
    {
        await RunActivityAsync("診断情報を読み込み中...", async () =>
        {
            await ReconcileActiveRunsAsync();
            var settings = await _client.GetSettingsAsync();
            if (settings is not null)
            {
                ApplyRuntimeSettingsSelection(settings);
            }
            await RefreshModelListAsync();
            var text = await _client.GetDiagnosticsJsonAsync();
            using var document = JsonDocument.Parse(text);
            UpdateDiagnosticsSummary(document.RootElement);
            var diagnostics = JsonNode.Parse(text)?.AsObject() ?? new JsonObject();
            diagnostics["uiRunProjection"] = JsonSerializer.SerializeToNode(
                new
                {
                    selectedProjectId = _selectedProject?.Id,
                    selectedChatId = _selectedChat?.Id,
                    trackedRuns = _activeRunsByChat.Values.Select(run => new
                    {
                        runId = run.RunId,
                        projectId = run.ProjectId,
                        chatId = run.ChatId,
                    }),
                    activityChats = _runActivityDepthByChat.ToDictionary(item => item.Key, item => item.Value),
                    daemonHttpReady = _isDaemonHttpReady,
                    sendTransportReady = _isSendTransportReady,
                    statusText = StatusText.Text,
                },
                _json);
            DiagnosticsBox.Text = diagnostics.ToJsonString(_json);
        });
        await RefreshChatHistorySizeAsync();
    }

    private async Task RefreshModelListAsync(CancellationToken cancellationToken = default)
    {
        try
        {
            var models = await _client.GetModelsAsync(cancellationToken);
            if (models?.AvailableModels is { Count: > 0 })
            {
                ApplyModelList(models);
                WritePerformanceLog("model-list-refreshed", $"dynamic={models.Dynamic} count={models.AvailableModels.Count}");
            }
        }
        catch (OperationCanceledException) when (cancellationToken.IsCancellationRequested)
        {
        }
        catch (Exception ex)
        {
            // Settings and usage remain usable when app-server model discovery is unavailable.
            WritePerformanceLog("model-list-refresh-error", $"type={LogText(ex.GetType().Name)} message={LogText(ex.Message)}");
        }
    }

    private async Task RefreshAutomationsAsync()
    {
        _isRefreshingAutomations = true;
        UpdateAutomationButtonState();
        ClearAutomationContext();
        if (_selectedProject is not ProjectDto project || _selectedChat is not ChatDto chat)
        {
            _isRefreshingAutomations = false;
            UpdateAutomationButtonState();
            return;
        }
        try
        {
            var items = await _client.ListAutomationsAsync(project.Id, chat.Id) ?? [];
            if (_selectedProject?.Id != project.Id || _selectedChat?.Id != chat.Id)
            {
                return;
            }
            foreach (var item in items.OrderBy(item => item.CreatedAt, StringComparer.Ordinal))
            {
                _automations.Add(item);
            }
            SetChatAutomationState(chat.Id, _automations.Count > 0, _automations.Any(item => item.Enabled));
        }
        catch (Exception ex)
        {
            StatusText.Text = $"automation load error | {ShortError(ex)}";
        }
        finally
        {
            _isRefreshingAutomations = false;
            UpdateAutomationButtonState();
        }
    }

    private async void RefreshAutomations_Click(object sender, RoutedEventArgs e)
    {
        await RefreshAutomationsAsync();
    }

    private void AutomationInput_TextChanged(object sender, TextChangedEventArgs e)
    {
        if (_isLoadingAutomationSelection)
        {
            return;
        }
        if (ReferenceEquals(sender, AutomationIntervalBox))
        {
            UpdateAutomationScheduleEditor();
        }
        UpdateAutomationButtonState();
    }

    private void AutomationCheckbox_Changed(object sender, RoutedEventArgs e)
    {
        if (!_isLoadingAutomationSelection)
            UpdateAutomationButtonState();
    }

    private void InitializeAutomationScheduleInputs()
    {
        AutomationMinuteBox.ItemsSource = Enumerable.Range(0, 60).ToList();
        AutomationDailyMinuteBox.ItemsSource = Enumerable.Range(0, 60).ToList();
        AutomationHourBox.ItemsSource = Enumerable.Range(0, 24).ToList();
        AutomationMinuteBox.SelectedItem = 0;
        AutomationDailyMinuteBox.SelectedItem = 0;
        AutomationHourBox.SelectedItem = 9;
        UpdateAutomationScheduleEditor();
    }

    private void AutomationScheduleKind_Changed(object sender, RoutedEventArgs e)
    {
        UpdateAutomationScheduleEditor();
        if (!_isLoadingAutomationSelection)
        {
            UpdateAutomationButtonState();
        }
    }

    private void AutomationScheduleInput_Changed(object sender, SelectionChangedEventArgs e)
    {
        UpdateAutomationScheduleEditor();
        if (!_isLoadingAutomationSelection)
        {
            UpdateAutomationButtonState();
        }
    }

    private void UpdateAutomationScheduleEditor()
    {
        if (AutomationIntervalBox is null
            || AutomationMinuteBox is null
            || AutomationHourBox is null
            || AutomationDailyMinuteBox is null
            || AutomationIntervalRadio is null
            || AutomationHourlyRadio is null
            || AutomationDailyRadio is null
            || AutomationScheduleSummaryText is null)
        {
            return;
        }
        var kind = AutomationScheduleKind();
        AutomationIntervalBox.IsEnabled = kind == "interval_minutes";
        AutomationMinuteBox.IsEnabled = kind == "hourly_minute";
        AutomationHourBox.IsEnabled = kind == "daily_time";
        AutomationDailyMinuteBox.IsEnabled = kind == "daily_time";
        AutomationScheduleSummaryText.Text = kind switch
        {
            "hourly_minute" when AutomationMinuteBox.SelectedItem is int minute => $"毎時 {minute:D2} 分に実行します。",
            "daily_time" when AutomationHourBox.SelectedItem is int hour && AutomationDailyMinuteBox.SelectedItem is int dailyMinute
                => $"毎日 {hour:D2}:{dailyMinute:D2} に実行します（このPCの時刻）。",
            _ when int.TryParse(AutomationIntervalBox.Text.Trim(), NumberStyles.Integer, CultureInfo.InvariantCulture, out var interval) && interval >= 1
                => $"{interval}分ごとに実行します。",
            _ => "1分以上の間隔を入力してください。"
        };
    }

    private string AutomationScheduleKind()
    {
        if (AutomationDailyRadio.IsChecked == true) return "daily_time";
        if (AutomationHourlyRadio.IsChecked == true) return "hourly_minute";
        return "interval_minutes";
    }

    private void SelectAutomationScheduleKind(string scheduleKind)
    {
        AutomationIntervalRadio.IsChecked = scheduleKind == "interval_minutes";
        AutomationHourlyRadio.IsChecked = scheduleKind == "hourly_minute";
        AutomationDailyRadio.IsChecked = scheduleKind == "daily_time";
    }

    private void AutomationsGrid_SelectionChanged(object sender, SelectionChangedEventArgs e)
    {
        if (_isEditingAutomation)
        {
            return;
        }
        ShowSelectedAutomationDetails();
        UpdateAutomationButtonState();
    }

    private void ShowSelectedAutomationDetails()
    {
        if (AutomationsGrid.SelectedItem is not AutomationDto automation)
        {
            AutomationEmptyPanel.Visibility = Visibility.Visible;
            AutomationDetailsPanel.Visibility = Visibility.Collapsed;
            AutomationEditorPanel.Visibility = Visibility.Collapsed;
            return;
        }
        AutomationDetailsNameText.Text = automation.Name;
        AutomationDetailsStateText.Text = automation.DisplayState;
        AutomationDetailsScheduleText.Text = $"{automation.DisplaySchedule} / {automation.DisplayWindow} / 実行環境: {automation.DisplayExecutionEnvironment}";
        AutomationDetailsNextRunText.Text = $"次回実行: {automation.DisplayNextRunAt}";
        AutomationDetailsLastRunText.Text = $"最終実行: {automation.DisplayLastRunAt}";
        AutomationDetailsErrorText.Text = string.IsNullOrWhiteSpace(automation.LastError) ? "" : $"最終エラー: {automation.LastError}";
        AutomationDetailsPromptText.Text = automation.Prompt;
        ToggleAutomationButton.Content = automation.Enabled ? "無効にする" : "有効にする";
        AutomationEmptyPanel.Visibility = Visibility.Collapsed;
        AutomationDetailsPanel.Visibility = Visibility.Visible;
        AutomationEditorPanel.Visibility = Visibility.Collapsed;
    }

    private void ClearAutomationContext()
    {
        _isEditingAutomation = false;
        _automationEditorTarget = null;
        AutomationsGrid.SelectedItem = null;
        AutomationsGrid.IsEnabled = true;
        _automations.Clear();
        ClearAutomationEditor();
        ShowSelectedAutomationDetails();
        UpdateAutomationButtonState();
    }

    private void ClearAutomationEditor()
    {
        _isLoadingAutomationSelection = true;
        try
        {
            AutomationNameBox.Text = "";
            ((ComboBoxItem)AutomationExecutionEnvironmentBox.Items[1]).IsEnabled = !InstallationProfile.IsWindowsOnly;
            AutomationExecutionEnvironmentBox.SelectedValue = "chat";
            SelectAutomationScheduleKind("interval_minutes");
            AutomationIntervalBox.Text = "60";
            AutomationMinuteBox.SelectedItem = 0;
            AutomationHourBox.SelectedItem = 9;
            AutomationDailyMinuteBox.SelectedItem = 0;
            SetAutomationWindow(null);
            AutomationEnabledBox.IsChecked = false;
            AutomationPromptBox.Text = "";
            UpdateAutomationScheduleEditor();
        }
        finally
        {
            _isLoadingAutomationSelection = false;
        }
    }

    private void UpdateAutomationButtonState()
    {
        if (CreateAutomationButton is null
            || RefreshAutomationsButton is null
            || EditAutomationButton is null
            || SaveAutomationButton is null
            || CancelAutomationEditButton is null
            || RunAutomationNowButton is null
            || ToggleAutomationButton is null
            || DeleteAutomationButton is null
            || AutomationEditorPanel is null
            || AutomationWeekdayPanel is null
            || AutomationWindowStartBox is null
            || AutomationWindowEndBox is null)
        {
            return;
        }

        var hasChat = _selectedProject is not null && _selectedChat is not null;
        var canContinue = _selectedChat?.CanContinue == true;
        var hasValidSchedule = TryReadAutomationSchedule(out var scheduleKind, out var scheduleValue, showError: false);
        var window = ReadAutomationWindow();
        var hasInput = !string.IsNullOrWhiteSpace(AutomationNameBox.Text)
            && !string.IsNullOrWhiteSpace(AutomationPromptBox.Text)
            && hasValidSchedule && window is not null;
        var selectedAutomation = AutomationsGrid.SelectedItem as AutomationDto;
        var hasSelection = selectedAutomation is not null;
        var hasChanges = _isEditingAutomation && (_automationEditorTarget is null
            || (window is not null && AutomationEditorHasChanges(_automationEditorTarget, scheduleKind, scheduleValue, window)));
        var busy = _isRefreshingAutomations || _isSavingAutomation || _isRunningAutomationNow;

        RefreshAutomationsButton.IsEnabled = hasChat && !busy;
        CreateAutomationButton.IsEnabled = hasChat && canContinue && !_isEditingAutomation && !busy;
        EditAutomationButton.IsEnabled = hasChat && canContinue && hasSelection && !_isEditingAutomation && !busy;
        SaveAutomationButton.IsEnabled = hasChat && canContinue && _isEditingAutomation && hasInput && hasChanges && !busy;
        CancelAutomationEditButton.IsEnabled = _isEditingAutomation && !_isSavingAutomation;
        RunAutomationNowButton.IsEnabled = hasChat && canContinue && selectedAutomation?.Enabled == true && selectedAutomation.Running == false && !_isEditingAutomation && !busy;
        ToggleAutomationButton.IsEnabled = hasChat && hasSelection && selectedAutomation?.Running == false && !_isEditingAutomation && !busy;
        DeleteAutomationButton.IsEnabled = hasChat && hasSelection && selectedAutomation?.Running == false && !_isEditingAutomation && !busy;
        AutomationEditorPanel.IsEnabled = hasChat && canContinue && _isEditingAutomation && !busy;

        CreateAutomationButton.ToolTip = !hasChat
            ? "チャットを選択してください"
            : !canContinue
                ? "このチャットでは継続できないため作成できません"
                : null;
        SaveAutomationButton.ToolTip = !_isEditingAutomation
            ? "編集または新規作成を開始してください"
            : !canContinue
                ? "このチャットでは継続できないため保存できません"
                : window is null
                    ? "曜日を1つ以上選び、開始・終了をHH:mmで入力してください"
                    : !hasInput
                        ? "名前、実行予定、指示を入力してください"
                        : !hasChanges
                            ? "変更がありません"
                            : null;
        RunAutomationNowButton.ToolTip = !hasSelection
            ? "オートメーションを選択してください"
            : selectedAutomation?.Enabled != true
                ? "無効なオートメーションは実行できません"
                : selectedAutomation.Running
                    ? "実行中です"
                    : null;
    }

    private void NewAutomation_Click(object sender, RoutedEventArgs e)
    {
        if (_selectedProject is null || _selectedChat is not ChatDto chat || !chat.CanContinue)
        {
            return;
        }
        BeginAutomationEdit(null);
        StatusText.Text = "新しいオートメーションを編集中";
    }

    private void EditAutomation_Click(object sender, RoutedEventArgs e)
    {
        if (AutomationsGrid.SelectedItem is AutomationDto automation)
        {
            BeginAutomationEdit(automation);
        }
    }

    private void BeginAutomationEdit(AutomationDto? automation)
    {
        _isEditingAutomation = true;
        _automationEditorTarget = automation;
        _isLoadingAutomationSelection = true;
        try
        {
            AutomationEditorTitleText.Text = automation is null ? "新しいオートメーション" : "オートメーションを編集";
            AutomationNameBox.Text = automation?.Name ?? "";
            AutomationExecutionEnvironmentBox.SelectedValue = automation?.ExecutionEnvironment ?? "chat";
            SelectAutomationScheduleKind(automation?.ScheduleKind ?? "interval_minutes");
            AutomationIntervalBox.Text = (automation is { ScheduleKind: "interval_minutes" } ? automation.IntervalMinutes : 60).ToString(CultureInfo.InvariantCulture);
            AutomationMinuteBox.SelectedItem = automation is { ScheduleKind: "hourly_minute" } ? automation.IntervalMinutes : 0;
            AutomationHourBox.SelectedItem = automation is { ScheduleKind: "daily_time" } ? automation.IntervalMinutes / 60 : 9;
            AutomationDailyMinuteBox.SelectedItem = automation is { ScheduleKind: "daily_time" } ? automation.IntervalMinutes % 60 : 0;
            SetAutomationWindow(automation);
            AutomationEnabledBox.IsChecked = automation?.Enabled ?? true;
            AutomationPromptBox.Text = automation?.Prompt ?? "";
            UpdateAutomationScheduleEditor();
        }
        finally
        {
            _isLoadingAutomationSelection = false;
        }
        AutomationsGrid.IsEnabled = false;
        AutomationEmptyPanel.Visibility = Visibility.Collapsed;
        AutomationDetailsPanel.Visibility = Visibility.Collapsed;
        AutomationEditorPanel.Visibility = Visibility.Visible;
        UpdateAutomationButtonState();
        AutomationNameBox.Focus();
    }

    private void CancelAutomationEdit_Click(object sender, RoutedEventArgs e)
    {
        EndAutomationEdit();
        StatusText.Text = "編集をキャンセルしました";
    }

    private void EndAutomationEdit()
    {
        _isEditingAutomation = false;
        _automationEditorTarget = null;
        AutomationsGrid.IsEnabled = true;
        ClearAutomationEditor();
        ShowSelectedAutomationDetails();
        UpdateAutomationButtonState();
    }

    private async Task CreateAutomationFromEditorAsync(ProjectDto project, ChatDto chat, string name, string prompt,
        string scheduleKind, int scheduleValue, AutomationWindowInput window)
    {
        try
        {
            var created = await _client.CreateAutomationAsync(project.Id, chat.Id, name, prompt, scheduleKind, scheduleValue,
                AutomationEnabledBox.IsChecked == true, window, SelectedAutomationExecutionEnvironment());
            if (created is not null)
            {
                _automations.Add(created);
                AutomationsGrid.SelectedItem = created;
                SetChatAutomationState(chat.Id, true, _automations.Any(item => item.Enabled));
                EndAutomationEdit();
            }
            StatusText.Text = "オートメーションを作成しました";
            UpdateAutomationButtonState();
        }
        catch (Exception ex)
        {
            StatusText.Text = $"automation create error | {ShortError(ex)}";
            UpdateAutomationButtonState();
        }
    }

    private async void ToggleAutomation_Click(object sender, RoutedEventArgs e)
    {
        if (_selectedProject is not ProjectDto project || _selectedChat is not ChatDto chat || AutomationsGrid.SelectedItem is not AutomationDto automation)
        {
            return;
        }
        try
        {
            var updated = await _client.UpdateAutomationAsync(project.Id, chat.Id, automation.Id, !automation.Enabled);
            if (updated is not null)
            {
                ReplaceAutomation(updated);
            }
            StatusText.Text = updated?.Enabled == true ? "automation enabled" : "automation disabled";
            UpdateAutomationButtonState();
        }
        catch (Exception ex)
        {
            StatusText.Text = $"automation update error | {ShortError(ex)}";
            UpdateAutomationButtonState();
        }
    }

    private async void SaveAutomation_Click(object sender, RoutedEventArgs e)
    {
        if (_selectedProject is not ProjectDto project || _selectedChat is not ChatDto chat || !_isEditingAutomation)
        {
            return;
        }
        if (!TryReadAutomationEditor(out var name, out var prompt, out var scheduleKind, out var scheduleValue))
        {
            return;
        }
        if (ReadAutomationWindow() is not { } window)
        {
            StatusText.Text = "曜日を1つ以上選び、開始・終了をHH:mmで入力してください。";
            return;
        }
        _isSavingAutomation = true;
        UpdateAutomationButtonState();
        try
        {
            if (_automationEditorTarget is null)
            {
                await CreateAutomationFromEditorAsync(project, chat, name, prompt, scheduleKind, scheduleValue, window);
                return;
            }
            var updated = await _client.UpdateAutomationAsync(project.Id, chat.Id, _automationEditorTarget.Id, name, prompt,
                scheduleKind, scheduleValue, AutomationEnabledBox.IsChecked == true, window, SelectedAutomationExecutionEnvironment());
            if (updated is not null)
            {
                ReplaceAutomation(updated);
                EndAutomationEdit();
            }
            StatusText.Text = "オートメーションを保存しました";
        }
        catch (Exception ex)
        {
            StatusText.Text = $"automation save error | {ShortError(ex)}";
        }
        finally
        {
            _isSavingAutomation = false;
            UpdateAutomationButtonState();
        }
    }

    private async void RunAutomationNow_Click(object sender, RoutedEventArgs e)
    {
        if (_selectedProject is not ProjectDto project || _selectedChat is not ChatDto chat || AutomationsGrid.SelectedItem is not AutomationDto automation)
        {
            return;
        }
        var runCts = new CancellationTokenSource();
        var runStarted = false;
        var localMessageId = $"local-automation-user-{Guid.NewGuid():N}";
        var assistantMessageId = $"local-assistant-automation-{Guid.NewGuid():N}";
        var sendStartedAt = DateTimeOffset.Now;
        _isRunningAutomationNow = true;
        UpdateAutomationButtonState();
        BeginRunActivity(chat.Id, "オートメーションを開始中...");
        ShowPendingRunProgressForChat(chat.Id, "オートメーション開始待ち");
        var localPromptMessage = new MessageDto(
            localMessageId,
            chat.Id,
            "user",
            automation.Prompt,
            null,
            DateTimeOffset.UtcNow.ToString("O"),
            "instruction");
        var localWaitingMessage = new MessageDto(
            assistantMessageId,
            chat.Id,
            "assistant",
            StartingResponseText,
            null,
            DateTimeOffset.UtcNow.ToString("O"),
            "waiting");
        if (_selectedChat?.Id == chat.Id)
        {
            AppendMessage(localPromptMessage, scrollToEnd: true);
            AppendMessage(localWaitingMessage, scrollToEnd: true);
        }
        try
        {
            var result = await _client.RunAutomationNowAsync(project.Id, chat.Id, automation.Id, runCts.Token);
            if (result?.Automation is not null)
            {
                ReplaceAutomation(result.Automation);
            }
            if (result?.Run is null)
            {
                RemoveMessageById(chat.Id, localMessageId);
                RemoveMessageById(chat.Id, assistantMessageId);
                StatusText.Text = string.IsNullOrWhiteSpace(result?.Automation?.LastError)
                    ? "automation not started"
                    : $"automation not started | {result.Automation.LastError}";
                return;
            }
            ReplaceMessageById(chat.Id, localMessageId, localPromptMessage with
            {
                Id = result.Run.MessageId, RunId = result.Run.RunId,
                CreatedAt = result.Run.CreatedAt ?? throw new InvalidOperationException("送信受付に保存時刻がありません。")
            });
            ReplaceMessageById(chat.Id, assistantMessageId, localWaitingMessage with { RunId = result.Run.RunId });
            _activeRunsByChat[chat.Id] = new ActiveUiRun(result.Run.RunId, project.Id, chat.Id, runCts);
            runStarted = true;
            UpdateCommandButtonState();
            StatusText.Text = "automation started";
            await StreamRunAsync(result.Run.RunId, project.Id, chat.Id, assistantMessageId, sendStartedAt, runCts.Token);
        }
        catch (Exception ex)
        {
            RemoveMessageById(chat.Id, localMessageId);
            RemoveMessageById(chat.Id, assistantMessageId);
            StatusText.Text = $"automation run error | {ShortError(ex)}";
        }
        finally
        {
            _isRunningAutomationNow = false;
            if (!runStarted)
            {
                runCts.Dispose();
                HideRunProgressForChat(chat.Id);
            }
            EndRunActivity(chat.Id);
            UpdateAutomationButtonState();
            UpdateCommandButtonState();
        }
    }

    private async void DeleteAutomation_Click(object sender, RoutedEventArgs e)
    {
        if (_selectedProject is not ProjectDto project || _selectedChat is not ChatDto chat || AutomationsGrid.SelectedItem is not AutomationDto automation)
        {
            return;
        }
        if (System.Windows.MessageBox.Show(this, $"「{automation.Name}」を削除しますか？", "オートメーション削除", MessageBoxButton.OKCancel, MessageBoxImage.Warning) != MessageBoxResult.OK)
        {
            return;
        }
        try
        {
            await _client.DeleteAutomationAsync(project.Id, chat.Id, automation.Id);
            _automations.Remove(automation);
            ClearDeletedAutomationSelection();
            SetChatAutomationState(chat.Id, _automations.Count > 0, _automations.Any(item => item.Enabled));
            StatusText.Text = "オートメーションを削除しました";
        }
        catch (Exception ex)
        {
            StatusText.Text = $"automation delete error | {ShortError(ex)}";
            UpdateAutomationButtonState();
        }
    }

    private void ClearDeletedAutomationSelection()
    {
        AutomationsGrid.SelectedItem = null;
        ClearAutomationEditor();
        ShowSelectedAutomationDetails();
        UpdateAutomationButtonState();
    }

    private void ReplaceAutomation(AutomationDto updated)
    {
        for (var index = 0; index < _automations.Count; index++)
        {
            if (_automations[index].Id != updated.Id)
            {
                continue;
            }
            _automations[index] = updated;
            AutomationsGrid.SelectedItem = updated;
            ShowSelectedAutomationDetails();
            SetChatAutomationState(updated.ChatId, true, _automations.Any(item => item.Enabled));
            return;
        }
        _automations.Add(updated);
        AutomationsGrid.SelectedItem = updated;
        ShowSelectedAutomationDetails();
        SetChatAutomationState(updated.ChatId, true, _automations.Any(item => item.Enabled));
        UpdateAutomationButtonState();
    }

    private bool TryReadAutomationEditor(out string name, out string prompt, out string scheduleKind, out int scheduleValue)
    {
        name = CleanAutomationName(AutomationNameBox.Text);
        prompt = CleanAutomationPrompt(AutomationPromptBox.Text);
        scheduleKind = AutomationScheduleKind();
        scheduleValue = 0;
        if (string.IsNullOrWhiteSpace(name) || string.IsNullOrWhiteSpace(prompt))
        {
            StatusText.Text = "automation error | 名前と指示を入力してください";
            return false;
        }
        if (!TryReadAutomationSchedule(out scheduleKind, out scheduleValue, showError: true))
        {
            return false;
        }
        return true;
    }

    private bool TryReadAutomationSchedule(out string scheduleKind, out int scheduleValue, bool showError)
    {
        scheduleKind = AutomationScheduleKind();
        scheduleValue = 0;
        if (scheduleKind == "hourly_minute" && AutomationMinuteBox.SelectedItem is int minute)
        {
            scheduleValue = minute;
            return true;
        }
        if (scheduleKind == "daily_time" && AutomationHourBox.SelectedItem is int hour && AutomationDailyMinuteBox.SelectedItem is int dailyMinute)
        {
            scheduleValue = hour * 60 + dailyMinute;
            return true;
        }
        if (scheduleKind == "interval_minutes"
            && int.TryParse(AutomationIntervalBox.Text.Trim(), NumberStyles.Integer, CultureInfo.InvariantCulture, out scheduleValue)
            && scheduleValue >= 1)
        {
            return true;
        }
        if (showError)
        {
            StatusText.Text = "automation error | 実行予定を正しく指定してください";
        }
        return false;
    }

    private void SetAutomationWindow(AutomationDto? automation)
    {
        var days = automation?.Weekdays;
        var weekday = 1;
        foreach (var box in AutomationWeekdayPanel.Children.OfType<CheckBox>())
        {
            box.IsChecked = days is null || days.Contains(weekday);
            weekday++;
        }
        AutomationWindowStartBox.Text = AutomationDto.FormatMinute(automation?.StartMinute ?? 0);
        AutomationWindowEndBox.Text = AutomationDto.FormatMinute(automation?.EndMinute ?? 1439);
    }

    private AutomationWindowInput? ReadAutomationWindow()
    {
        var days = AutomationWeekdayPanel.Children.OfType<CheckBox>()
            .Select((box, index) => box.IsChecked == true ? index + 1 : 0)
            .Where(day => day != 0).ToArray();
        if (days.Length == 0
            || !TimeOnly.TryParseExact(AutomationWindowStartBox.Text, "HH:mm", CultureInfo.InvariantCulture, DateTimeStyles.None, out var start)
            || !TimeOnly.TryParseExact(AutomationWindowEndBox.Text, "HH:mm", CultureInfo.InvariantCulture, DateTimeStyles.None, out var end))
            return null;
        return new AutomationWindowInput(days, start.Hour * 60 + start.Minute, end.Hour * 60 + end.Minute);
    }

    private string SelectedAutomationExecutionEnvironment() => AutomationExecutionEnvironmentBox.SelectedValue as string ?? "chat";

    private bool AutomationEditorHasChanges(AutomationDto automation, string scheduleKind, int scheduleValue, AutomationWindowInput window)
    {
        return CleanAutomationName(AutomationNameBox.Text) != automation.Name
            || CleanAutomationPrompt(AutomationPromptBox.Text) != automation.Prompt
            || scheduleKind != automation.ScheduleKind
            || SelectedAutomationExecutionEnvironment() != automation.ExecutionEnvironment
            || scheduleValue != automation.IntervalMinutes
            || !window.Weekdays.SequenceEqual(automation.Weekdays)
            || window.StartMinute != automation.StartMinute
            || window.EndMinute != automation.EndMinute
            || (AutomationEnabledBox.IsChecked == true) != automation.Enabled;
    }

    private static string CleanAutomationName(string value)
    {
        return Regex.Replace(value.Trim(), "\\s+", " ");
    }

    private static string CleanAutomationPrompt(string value)
    {
        return value.Replace("\r\n", "\n").Replace("\r", "\n").Trim();
    }

    private void UpdateDiagnosticsSummary(JsonElement diagnostics)
    {
        DiagnosticsAppServerText.Text = TryGetBoolean(diagnostics, "appServerRunning") switch
        {
            true => "running",
            false => "stopped",
            null => "-"
        };
        DiagnosticsPermissionText.Text = TryGetString(diagnostics, "permissionProfile") ?? "-";
        DiagnosticsApprovalText.Text = TryGetString(diagnostics, "approvalPolicy") ?? "-";
        DiagnosticsModelText.Text = TryGetString(diagnostics, "model") is { Length: > 0 } model ? model : "既定";
        DiagnosticsCodexText.Text = TryGetString(diagnostics, "codexVersion")
            ?? TryGetString(diagnostics, "codexPath")
            ?? "-";
        if (TryGetBoolean(diagnostics, "codexHomeExists") == false)
        {
            var codexHome = TryGetString(diagnostics, "codexHome") ?? "$CODEX_HOME";
            StatusText.Text = $"CODEX_HOMEが見つかりません | {codexHome}";
        }
        if (diagnostics.TryGetProperty("activeRunIds", out var activeRuns) && activeRuns.ValueKind == JsonValueKind.Array)
        {
            DiagnosticsActiveRunText.Text = activeRuns.GetArrayLength().ToString(CultureInfo.InvariantCulture);
        }
        else
        {
            DiagnosticsActiveRunText.Text = "-";
        }
    }

    private static string? TryGetString(JsonElement element, string propertyName)
    {
        return element.TryGetProperty(propertyName, out var value) && value.ValueKind == JsonValueKind.String
            ? value.GetString()
            : null;
    }

    private static bool? TryGetBoolean(JsonElement element, string propertyName)
    {
        return element.TryGetProperty(propertyName, out var value) && value.ValueKind is JsonValueKind.True or JsonValueKind.False
            ? value.GetBoolean()
            : null;
    }

    private static string? SelectedPermissionMode(ComboBox comboBox)
    {
        return (comboBox.SelectedItem as ComboBoxItem)?.Tag as string;
    }

    private static string SelectedModel(ComboBox comboBox)
    {
        return (comboBox.SelectedItem as ComboBoxItem)?.Tag switch
        {
            ModelChoice choice => choice.Model,
            string model => model,
            _ => ""
        };
    }

    private static string? SelectedRecentReasoningEffort(ComboBox comboBox)
    {
        return (comboBox.SelectedItem as ComboBoxItem)?.Tag is ModelChoice choice && choice.IsRecent
            ? choice.ReasoningEffort
            : null;
    }

    private static string SelectedReasoningEffort(ComboBox comboBox)
    {
        return (comboBox.SelectedItem as ComboBoxItem)?.Tag as string ?? "";
    }

    private void ApplyRuntimeSettingsSelection(AppSettingsDto settings)
    {
        _runtimeSettings = settings;
        SetProviderAvailability(settings.OpenAiApiConfigured, settings.DeepSeekConfigured, settings.OpenCodeInstalled);
        UpdateModelChoices(settings.AvailableModels, settings.RecentModelReasoningChoices);
        ApplyRuntimeSettingsToControls(settings, NewChatPermissionModeBox, NewChatModelBox, NewChatReasoningEffortBox);
        SetNewChatRuntimeSettingsControlsEnabled(true);
        if (_selectedProject is not null && _selectedChat is null)
        {
            _ = RefreshUsageCapacityAsync();
        }
        RefreshSendTransportReadiness();
    }

    private void ApplyChatRuntimeSettingsSelection(AppSettingsDto settings)
    {
        if (_selectedProject is { } project && _selectedChat is { } chat && settings.WindowsExecution is { } execution)
        {
            var key = (project.Id, chat.Id);
            _windowsExecutionChoices[key] = execution.Enabled;
            _windowsModelChoices[key] = (execution.Model, execution.ReasoningEffort);
            _windowsSelectorsContext = null;
        }
        SetProviderAvailability(settings.OpenAiApiConfigured, settings.DeepSeekConfigured, settings.OpenCodeInstalled);
        UpdateModelChoices(settings.AvailableModels, settings.RecentModelReasoningChoices);
        ApplyRuntimeSettingsToControls(settings, ChatPermissionModeBox, ChatModelBox, ChatReasoningEffortBox);
        RefreshSendTransportReadiness();
    }

    private void ApplyRuntimeSettingsToControls(AppSettingsDto settings, ComboBox permissionModeBox, ComboBox modelBox, ComboBox reasoningBox)
    {
        _isLoadingRuntimeSettings = true;
        try
        {
            SelectPermissionMode(permissionModeBox, PermissionModeForSettings(settings));
            var providerBox = ReferenceEquals(modelBox, NewChatModelBox) ? NewChatProviderBox : ChatProviderBox;
            providerBox.SelectedValue = ProviderForModel(settings.Model);
            ApplyProviderModels(providerBox, modelBox, settings.Model);
            UpdateReasoningEffortChoices(reasoningBox, SelectedModel(modelBox));
            SelectReasoningEffort(reasoningBox, settings.ReasoningEffort);
        }
        finally
        {
            _isLoadingRuntimeSettings = false;
        }
    }

    private void InitializeChatRuntimeSettings()
    {
        SetProviderAvailability(false, false, false);
        PopulatePermissionModeChoices(NewChatPermissionModeBox);
        PopulatePermissionModeChoices(ChatPermissionModeBox);
        UpdateModelChoices(Array.Empty<string>());
        UpdateReasoningEffortChoices(NewChatReasoningEffortBox, "");
        UpdateReasoningEffortChoices(ChatReasoningEffortBox, "");
        SetNewChatRuntimeSettingsControlsEnabled(false);
        SetChatRuntimeSettingsControlsEnabled(false);
    }

    private bool _newChatRuntimeSettingsLoaded;
    private bool _chatRuntimeSettingsLoaded;

    private void SetNewChatRuntimeSettingsControlsEnabled(bool enabled)
    {
        _newChatRuntimeSettingsLoaded = enabled;
        RefreshRuntimeSettingsControlState(IsLikelyExternalProcessing());
    }

    private void SetChatRuntimeSettingsControlsEnabled(bool enabled)
    {
        _chatRuntimeSettingsLoaded = enabled;
        RefreshRuntimeSettingsControlState(IsLikelyExternalProcessing());
    }

    private void RefreshRuntimeSettingsControlState(bool externalProcessing)
    {
        var canChange = !_isApplyingRuntimeSetting && !HasQueuedComposerSubmissionForCurrentContext();
        var newChat = _newChatRuntimeSettingsLoaded && canChange && _selectedProject is not null && _selectedChat is null;
        var existingChat = _chatRuntimeSettingsLoaded && canChange && !externalProcessing && _selectedChat is { } chat
            && !IsChatRunning(chat.Id) && !_cancellingRunChatIds.Contains(chat.Id);
        var native = UsesWindowsExecution();
        _updatingExecutionEnvironment = true;
        try
        {
            foreach (var environment in new[] { NewChatEnvironmentBox, ChatEnvironmentBox })
            {
                ((ComboBoxItem)environment.Items[0]).IsEnabled = !InstallationProfile.IsWindowsOnly;
                environment.SelectedIndex = native ? 1 : 0;
            }
            if (native)
            {
                var provider = WindowsProviderForChoice(WindowsModelChoice().Model);
                foreach (var providerBox in new[] { NewChatWindowsProviderBox, ChatWindowsProviderBox })
                {
                    ((ComboBoxItem)providerBox.Items[1]).IsEnabled = _windowsApiConfigured;
                    providerBox.SelectedIndex = provider == "windows-openai-api" ? 1 : 0;
                }
                PopulateWindowsSelectors();
            }
        }
        finally { _updatingExecutionEnvironment = false; }
        NewChatEnvironmentBox.IsEnabled = newChat;
        ChatEnvironmentBox.IsEnabled = existingChat;
        NewChatPermissionModeBox.IsEnabled = newChat;
        ChatPermissionModeBox.IsEnabled = existingChat;
        NewChatModelBox.IsEnabled = NewChatProviderBox.IsEnabled = NewChatReasoningEffortBox.IsEnabled = newChat && !native;
        ChatModelBox.IsEnabled = ChatProviderBox.IsEnabled = ChatReasoningEffortBox.IsEnabled = existingChat && !native;
        foreach (var box in new[] { NewChatModelBox, NewChatProviderBox, NewChatReasoningEffortBox, ChatModelBox, ChatProviderBox, ChatReasoningEffortBox })
            box.Visibility = native ? Visibility.Collapsed : Visibility.Visible;
        foreach (var box in new[] { NewChatWindowsModelBox, NewChatWindowsProviderBox, NewChatWindowsEffortBox, ChatWindowsModelBox, ChatWindowsProviderBox, ChatWindowsEffortBox })
            box.Visibility = native ? Visibility.Visible : Visibility.Collapsed;
        NewChatWindowsModelBox.IsEnabled = NewChatWindowsProviderBox.IsEnabled = NewChatWindowsEffortBox.IsEnabled = newChat && native;
        ChatWindowsModelBox.IsEnabled = ChatWindowsProviderBox.IsEnabled = ChatWindowsEffortBox.IsEnabled = existingChat && native;
    }

    private static void PopulatePermissionModeChoices(ComboBox comboBox)
    {
        comboBox.Items.Clear();
        foreach (var choice in new[]
        {
            (Value: "ask-for-approval", Label: "承認を求める", Tip: "ワークスペース内で動作し、範囲外の操作は確認します"),
            (Value: "approve-for-me", Label: "自動で承認", Tip: "ワークスペース内で動作し、範囲外の確認を自動レビューします"),
            (Value: "full-access", Label: "フルアクセス", Tip: "サンドボックスと確認を無効にします")
        })
        {
            comboBox.Items.Add(new ComboBoxItem { Content = choice.Label, Tag = choice.Value, ToolTip = choice.Tip });
        }
        if (comboBox.Items.Count > 0)
        {
            comboBox.SelectedIndex = 0;
        }
    }

    private static (string PermissionProfile, string ApprovalPolicy, string ApprovalsReviewer) SettingsForPermissionMode(string mode)
    {
        return mode switch
        {
            "approve-for-me" => (":workspace", "on-request", "auto_review"),
            "full-access" => (":danger-full-access", "never", "user"),
            _ => (":workspace", "on-request", "user")
        };
    }

    private static string PermissionModeForSettings(AppSettingsDto settings)
    {
        if (string.Equals(settings.PermissionProfile, ":danger-full-access", StringComparison.Ordinal))
        {
            return "full-access";
        }
        return string.Equals(settings.ApprovalsReviewer, "auto_review", StringComparison.Ordinal)
            ? "approve-for-me"
            : "ask-for-approval";
    }

    private static string PermissionModeLabel(string mode)
    {
        return mode switch
        {
            "approve-for-me" => "自動で承認",
            "full-access" => "フルアクセス",
            _ => "承認を求める"
        };
    }

    private void UpdateModelChoices(IEnumerable<string> models, IEnumerable<RecentModelReasoningChoiceDto>? recentChoices = null)
    {
        if (recentChoices is not null)
        {
            _recentModelReasoningChoices.Clear();
            _recentModelReasoningChoices.AddRange(
                recentChoices
                    .Where(choice => !string.IsNullOrWhiteSpace(choice.Model))
                    .GroupBy(choice => $"{choice.Model}\u001f{choice.ReasoningEffort}", StringComparer.Ordinal)
                    .Select(group => group.First())
                    .Take(3));
        }

        var choices = new List<ModelChoice>();
        choices.AddRange(_recentModelReasoningChoices.Select(choice => new ModelChoice(choice.Model, choice.ReasoningEffort, true)));
        choices.Add(new ModelChoice("", "", false));
        var availableModels = _discoveredModels.Count > 0
            ? _discoveredModels.Concat(models)
            : models;
        foreach (var model in availableModels)
        {
            var normalized = (model ?? "").Trim();
            if (normalized.Length > 0 && !choices.Any(choice => string.Equals(choice.Model, normalized, StringComparison.Ordinal) && !choice.IsRecent))
            {
                choices.Add(new ModelChoice(normalized, "", false));
            }
        }
        var selectedModels = new[] { _runtimeSettings?.Model, SelectedModel(NewChatModelBox), SelectedModel(ChatModelBox) }
            .Where(model => !string.IsNullOrWhiteSpace(model))
            .Distinct(StringComparer.Ordinal);
        foreach (var selectedModel in selectedModels)
        {
            if (!choices.Any(choice => string.Equals(choice.Model, selectedModel, StringComparison.Ordinal)))
            {
                choices.Add(new ModelChoice(selectedModel!, "", false));
            }
        }

        _providerModelChoices = choices;
        _isLoadingRuntimeSettings = true;
        try
        {
            var newChatModel = SelectedModel(NewChatModelBox);
            var chatModel = SelectedModel(ChatModelBox);
            ApplyProviderModels(NewChatProviderBox, NewChatModelBox, newChatModel);
            ApplyProviderModels(ChatProviderBox, ChatModelBox, chatModel);
            UpdateReasoningEffortChoices(NewChatReasoningEffortBox, SelectedModel(NewChatModelBox));
            UpdateReasoningEffortChoices(ChatReasoningEffortBox, SelectedModel(ChatModelBox));
        }
        finally
        {
            _isLoadingRuntimeSettings = false;
        }
    }

    private static string ProviderForModel(string model) => model.StartsWith(OpenCodePrefix, StringComparison.Ordinal)
        ? "opencode" : model.StartsWith(OpenAiApiPrefix, StringComparison.Ordinal)
        ? "openai-api" : model.StartsWith("deepseek-", StringComparison.OrdinalIgnoreCase) ? "deepseek" : "openai";

    private static string ModelName(string model) => model.StartsWith(OpenCodePrefix, StringComparison.Ordinal)
        ? model[OpenCodePrefix.Length..] : model.StartsWith(OpenAiApiPrefix, StringComparison.Ordinal)
        ? model[OpenAiApiPrefix.Length..] : model;

    private static string UnselectedModel(string provider) => provider switch
    {
        "openai-api" => OpenAiApiPrefix,
        "opencode" => OpenCodePrefix,
        "deepseek" => SelectDeepSeekModel,
        _ => SelectOpenAiModel,
    };

    private static bool IsUnselectedModel(string model) => model is OpenAiApiPrefix or OpenCodePrefix or SelectDeepSeekModel or SelectOpenAiModel;

    private bool CanUseProviderModel(string model) => !IsUnselectedModel(model) && (ProviderForModel(model) switch
    {
        "openai-api" => _openAiApiConfigured,
        "opencode" => _openCodeInstalled,
        "deepseek" => _deepSeekConfigured,
        _ => true,
    });

    private void SetProviderAvailability(bool openAi, bool deepSeek, bool openCode)
    {
        _openAiApiConfigured = openAi;
        _deepSeekConfigured = deepSeek;
        _openCodeInstalled = openCode;
        var loading = _isLoadingRuntimeSettings;
        _isLoadingRuntimeSettings = true;
        try
        {
            foreach (var box in new[] { NewChatProviderBox, ChatProviderBox })
            {
                var selected = box.SelectedValue as string ?? "openai";
                box.SelectedValuePath = nameof(ComboBoxItem.Tag);
                box.Items.Clear();
                box.Items.Add(new ComboBoxItem { Tag = "openai", Content = "OpenAIサブスク" });
                box.Items.Add(new ComboBoxItem { Tag = "openai-api", Content = "OpenAI API", IsEnabled = openAi });
                box.Items.Add(new ComboBoxItem { Tag = "deepseek", Content = "DeepSeek API", IsEnabled = deepSeek });
                box.Items.Add(new ComboBoxItem { Tag = "opencode", Content = "OpenCode / OpenAI API", IsEnabled = openCode });
                box.SelectedValue = selected;
            }
        }
        finally { _isLoadingRuntimeSettings = loading; }
    }

    private void ApplyProviderModels(ComboBox providerBox, ComboBox modelBox, string selected)
    {
        var provider = providerBox.SelectedValue as string ?? "openai";
        var permissionBox = ReferenceEquals(modelBox, NewChatModelBox) ? NewChatPermissionModeBox : ChatPermissionModeBox;
        var nativeOpenCode = provider == "opencode";
        foreach (var item in permissionBox.Items.OfType<ComboBoxItem>())
        {
            if (Equals(item.Tag, "ask-for-approval"))
            {
                item.ToolTip = nativeOpenCode ? "保存済みの許可を除き、未許可の操作について確認します。"
                    : "ワークスペース内で動作し、範囲外の操作は確認します";
            }
            else if (Equals(item.Tag, "approve-for-me"))
            {
                item.Content = nativeOpenCode ? "OpenCode標準" : "自動で承認";
                item.ToolTip = nativeOpenCode ? "OpenCodeの権限ルールに従います。WSLのシェルはサンドボックスではありません。"
                    : "ワークスペース内で動作し、範囲外の確認を自動レビューします";
            }
            else if (Equals(item.Tag, "full-access")) item.IsEnabled = !nativeOpenCode;
        }
        if (nativeOpenCode && SelectedPermissionMode(permissionBox) == "full-access")
            SelectPermissionMode(permissionBox, "ask-for-approval");
        var choices = _providerModelChoices.Where(choice => ProviderForModel(choice.Model) == provider && !IsUnselectedModel(choice.Model)).ToList();
        if (ProviderForModel(selected) != provider || IsUnselectedModel(selected))
        {
            var name = ModelName(selected);
            selected = provider == "openai" ? "" :
                choices.FirstOrDefault(choice => !choice.IsRecent && name.Length > 0 && ModelName(choice.Model) == name)?.Model
                ?? choices.FirstOrDefault(choice => !choice.IsRecent)?.Model
                ?? UnselectedModel(provider);
        }
        if (!choices.Any(choice => choice.Model == selected))
            choices.Add(new ModelChoice(selected, "", false));
        PopulateModelChoices(modelBox, choices);
        SelectModel(modelBox, selected);
    }

    private static void PopulateModelChoices(ComboBox comboBox, IEnumerable<ModelChoice> choices)
    {
        comboBox.Items.Clear();
        var choiceList = choices.ToList();
        var recentCount = choiceList.Count(choice => choice.IsRecent);
        for (var index = 0; index < choiceList.Count; index++)
        {
            var choice = choiceList[index];
            var content = IsUnselectedModel(choice.Model) ? "利用可能なモデルなし" : choice.IsRecent
                ? $"{ModelName(choice.Model)} / {ReasoningEffortLabel(choice.ReasoningEffort)}"
                : choice.Model.Length == 0 ? "既定" : ModelName(choice.Model);
            comboBox.Items.Add(new ComboBoxItem { Content = content, Tag = choice });
            if (recentCount > 0 && index == recentCount - 1)
            {
                comboBox.Items.Add(new Separator { Margin = new Thickness(0, 2, 0, 2), IsEnabled = false });
            }
        }
        if (comboBox.Items.Count > 0)
        {
            comboBox.SelectedIndex = 0;
        }
    }

    private void ApplyModelList(ModelListDto modelList)
    {
        var previousComposerModel = SelectedComposerModel();
        SetProviderAvailability(modelList.OpenAiApiConfigured, modelList.DeepSeekConfigured, modelList.OpenCodeInstalled);
        if (modelList.Dynamic || _discoveredModels.Count == 0)
        {
            _discoveredModels.Clear();
            _discoveredModels.AddRange(
                modelList.AvailableModels
                    .Select(model => (model ?? "").Trim())
                    .Where(model => model.Length > 0)
                    .Distinct(StringComparer.Ordinal));
        }
        if (modelList.Dynamic || _reasoningEffortsByModel.Count == 0)
        {
            _reasoningEffortsByModel.Clear();
            foreach (var pair in modelList.ReasoningEffortsByModel ?? new Dictionary<string, IReadOnlyList<string>>())
            {
                if (pair.Value is { Count: > 0 })
                {
                    _reasoningEffortsByModel[pair.Key] = pair.Value;
                }
            }
        }
        UpdateModelChoices(modelList.AvailableModels);
        if (SelectedComposerModel() != previousComposerModel)
            RefreshSendTransportReadiness();
        else
            UpdateCommandButtonState();
    }

    private async void ModelBox_DropDownOpened(object sender, EventArgs e)
    {
        await RefreshModelListAsync();
    }

    private IReadOnlyList<string> ReasoningEffortsForModel(string model)
    {
        if (_reasoningEffortsByModel.TryGetValue(model, out var advertised) && advertised.Count > 0)
        {
            return new[] { "" }.Concat(advertised.Where(effort => !string.IsNullOrWhiteSpace(effort))).ToArray();
        }
        return model.EndsWith("luna", StringComparison.OrdinalIgnoreCase)
            ? new[] { "", "low", "medium", "high", "xhigh", "max" }
            : new[] { "", "low", "medium", "high", "xhigh", "max", "ultra" };
    }

    private void UpdateReasoningEffortChoices(ComboBox comboBox, string model)
    {
        var current = SelectedReasoningEffort(comboBox);
        PopulateReasoningEffortChoices(comboBox, ReasoningEffortsForModel(model));
        SelectReasoningEffort(comboBox, current);
    }

    private static void PopulateReasoningEffortChoices(ComboBox comboBox, IEnumerable<string> choices)
    {
        comboBox.Items.Clear();
        foreach (var effort in choices.Distinct(StringComparer.Ordinal))
        {
            var label = ReasoningEffortLabel(effort);
            comboBox.Items.Add(new ComboBoxItem { Content = label, Tag = effort, ToolTip = effort.Length == 0 ? "モデルの既定値" : $"reasoning effort: {effort}" });
        }
        if (comboBox.Items.Count > 0)
        {
            comboBox.SelectedIndex = 0;
        }
    }

    private static string ReasoningEffortLabel(string effort) => effort.Length == 0 ? "既定" : effort;

    private static void SelectPermissionMode(ComboBox comboBox, string mode)
    {
        foreach (var item in comboBox.Items.OfType<ComboBoxItem>())
        {
            if ((item.Tag as string) == mode)
            {
                comboBox.SelectedItem = item;
                return;
            }
        }
    }

    private static void SelectModel(ComboBox comboBox, string model)
    {
        foreach (var item in comboBox.Items.OfType<ComboBoxItem>())
        {
            if (item.Tag is ModelChoice choice && string.Equals(choice.Model, model, StringComparison.Ordinal))
            {
                comboBox.SelectedItem = item;
                return;
            }
            if (item.Tag is string legacyModel && string.Equals(legacyModel, model, StringComparison.Ordinal))
            {
                comboBox.SelectedItem = item;
                return;
            }
        }
        comboBox.SelectedIndex = 0;
    }

    private static void SelectReasoningEffort(ComboBox comboBox, string effort)
    {
        foreach (var item in comboBox.Items.OfType<ComboBoxItem>())
        {
            if ((item.Tag as string) == effort)
            {
                comboBox.SelectedItem = item;
                return;
            }
        }
        comboBox.SelectedIndex = 0;
    }

    private async void ChatRuntimeSetting_Changed(object sender, SelectionChangedEventArgs e)
    {
        if (sender is not ComboBox source)
        {
            return;
        }
        if (!source.IsEnabled || _isLoadingRuntimeSettings || _isApplyingRuntimeSetting || _runtimeSettings is null)
        {
            return;
        }

        var isNewChat = ReferenceEquals(source, NewChatModelBox)
            || ReferenceEquals(source, NewChatProviderBox)
            || ReferenceEquals(source, NewChatPermissionModeBox)
            || ReferenceEquals(source, NewChatReasoningEffortBox);
        var modelBox = isNewChat ? NewChatModelBox : ChatModelBox;
        var modeBox = isNewChat ? NewChatPermissionModeBox : ChatPermissionModeBox;
        var reasoningBox = isNewChat ? NewChatReasoningEffortBox : ChatReasoningEffortBox;
        var providerBox = isNewChat ? NewChatProviderBox : ChatProviderBox;
        if (ReferenceEquals(source, providerBox))
        {
            _isLoadingRuntimeSettings = true;
            try { ApplyProviderModels(providerBox, modelBox, SelectedModel(modelBox)); }
            finally { _isLoadingRuntimeSettings = false; }
            if (isNewChat && _selectedProject is not null && _selectedChat is null)
            {
                SetOpenCodeUsage(null, "取得中…");
                SetUsageProviderText(CurrentUsageProvider());
            }
        }
        if (ReferenceEquals(source, modelBox) || ReferenceEquals(source, providerBox))
        {
            _isLoadingRuntimeSettings = true;
            try
            {
                UpdateReasoningEffortChoices(reasoningBox, SelectedModel(modelBox));
                var recentEffort = SelectedRecentReasoningEffort(modelBox);
                if (recentEffort is not null)
                {
                    SelectReasoningEffort(reasoningBox, recentEffort);
                }
            }
            finally
            {
                _isLoadingRuntimeSettings = false;
            }
        }
        var mode = SelectedPermissionMode(modeBox);
        if (mode is null)
        {
            return;
        }
        var modeSettings = SettingsForPermissionMode(mode);

        var selectionGeneration = _selectionGeneration;
        var selectedProject = _selectedProject;
        var selectedChat = _selectedChat;
        ProjectTreeItem? projectToRefresh = null;
        _isApplyingRuntimeSetting = true;
        UpdateCommandButtonState();
        try
        {
            var settings = isNewChat
                ? await _client.UpdateSettingsAsync(
                    modeSettings.PermissionProfile,
                    modeSettings.ApprovalPolicy,
                    SelectedModel(modelBox),
                    SelectedReasoningEffort(reasoningBox),
                    modeSettings.ApprovalsReviewer)
                : selectedProject is ProjectDto project && selectedChat is ChatDto chat
                    ? await _client.UpdateChatSettingsAsync(
                        project.Id,
                        chat.Id,
                        modeSettings.PermissionProfile,
                        modeSettings.ApprovalPolicy,
                        SelectedModel(modelBox),
                        SelectedReasoningEffort(reasoningBox),
                        modeSettings.ApprovalsReviewer)
                    : null;
            if (settings is not null)
            {
                if (isNewChat)
                {
                    ApplyRuntimeSettingsSelection(settings);
                }
                else if (selectedProject is not null
                    && IsSelectionCurrent(selectionGeneration, selectedProject.Id, selectedChat?.Id))
                {
                    ApplyChatRuntimeSettingsSelection(settings);
                }
                StatusText.Text = $"このチャットの実行設定 | {DisplayRuntimeSettings(settings)}";
                if (!isNewChat && ReferenceEquals(source, modelBox)
                    && selectedProject is not null)
                {
                    projectToRefresh = FindProjectItem(selectedProject.Id);
                }
            }
        }
        catch (Exception ex)
        {
            StatusText.Text = $"実行設定の更新に失敗 | {ShortError(ex)}";
        }
        finally
        {
            _isApplyingRuntimeSetting = false;
            RefreshSendTransportReadiness();
        }
        if (projectToRefresh is not null)
        {
            await LoadProjectChatsAsync(projectToRefresh);
        }
    }

    private static string DisplayRuntimeSettings(AppSettingsDto settings)
    {
        var selected = PermissionModeForSettings(settings);
        var mode = ProviderForModel(settings.Model) == "opencode"
            ? (selected == "approve-for-me" ? "OpenCode標準" : "承認を求める")
            : PermissionModeLabel(selected);
        var model = string.IsNullOrWhiteSpace(settings.Model) ? "既定" : settings.Model;
        var effort = string.IsNullOrWhiteSpace(settings.ReasoningEffort) ? "思考:既定" : $"思考:{settings.ReasoningEffort}";
        return $"{mode}, {model}, {effort}";
    }

    private async void ChatFilterBox_TextChanged(object sender, TextChangedEventArgs e) => await RefreshProjectsAsync();

    private async void Refresh_Click(object sender, RoutedEventArgs e)
    {
        await RunBusyAsync("更新中...", async () =>
        {
            await RefreshProjectsAsync();
            await RefreshDiagnosticsAsync();
            StatusText.Text = "待機中 | 更新済み";
        });
    }

    private async void AddProject_Click(object sender, RoutedEventArgs e)
    {
        await RegisterFolderProjectAsync("新規作成");
    }

    private async void RegisterDirectoryProject_Click(object sender, RoutedEventArgs e)
    {
        await RegisterFolderProjectAsync("ディレクトリ登録");
    }

    private async Task RegisterFolderProjectAsync(string title)
    {
        var path = SelectProjectDirectory(title);
        if (!string.IsNullOrWhiteSpace(path))
        {
            var normalizedPath = path.Trim();
            var pendingProject = new ProjectDto(
                $"pending_{Guid.NewGuid():N}",
                $"登録中: {ProjectNameFromPath(normalizedPath)}",
                normalizedPath,
                "",
                "");
            var pendingItem = AddPendingProjectToTree(pendingProject);
            RememberSelectedChatHistory();
            _selectedProject = pendingProject;
            _selectedChat = null;
            ShowEmptyMessageCollection();
            UpdateCommandButtonState();
            UpdateRightPaneVisibility();
            await FocusProjectItemInTreeAsync(pendingItem);
            await RunActivityAsync("ディレクトリを登録中...", async () =>
            {
                try
                {
                    var project = await _client.CreateProjectAsync(normalizedPath, null);
                    if (project is not null)
                    {
                        var projectItem = ReplacePendingProject(pendingItem, project);
                        await LoadProjectChatsAsync(projectItem);
                        await SelectProjectInTreeAsync(project.Id);
                        StatusText.Text = $"project registered | {project.Name}";
                    }
                    else
                    {
                        await RemoveProjectFromTreeAsync(pendingProject.Id);
                    }
                }
                catch
                {
                    await RemoveProjectFromTreeAsync(pendingProject.Id);
                    throw;
                }
            });
        }
    }

    private string? SelectProjectDirectory(string title, string? initialPath = null)
    {
        using var dialog = new System.Windows.Forms.FolderBrowserDialog
        {
            Description = title,
            UseDescriptionForTitle = true,
            ShowNewFolderButton = true,
            InitialDirectory = WslPathToUncPath(initialPath ?? "$HOME")
        };
        return dialog.ShowDialog() == System.Windows.Forms.DialogResult.OK
            ? WindowsPathToWslPath(dialog.SelectedPath)
            : null;
    }

    private static string WindowsPathToWslPath(string path)
    {
        if (InstallationProfile.IsWindowsOnly)
            return path.Replace('\\', '/');
        var normalized = path.Replace('\\', '/');
        const string wslLocalhostPrefix = "//wsl.localhost/";
        const string wslLegacyPrefix = "//wsl$/";
        if (normalized.StartsWith(wslLocalhostPrefix, StringComparison.OrdinalIgnoreCase))
        {
            return WslUncPathToWslPath(normalized[wslLocalhostPrefix.Length..]);
        }
        if (normalized.StartsWith(wslLegacyPrefix, StringComparison.OrdinalIgnoreCase))
        {
            return WslUncPathToWslPath(normalized[wslLegacyPrefix.Length..]);
        }
        if (normalized.Length >= 3 && normalized[1] == ':' && normalized[2] == '/')
        {
            var drive = char.ToLowerInvariant(normalized[0]);
            return $"/mnt/{drive}/{normalized[3..]}";
        }
        return normalized;
    }

    private static string WslUncPathToWslPath(string distroAndPath)
    {
        var slashIndex = distroAndPath.IndexOf('/');
        if (slashIndex < 0 || slashIndex == distroAndPath.Length - 1)
        {
            return "/";
        }
        return "/" + distroAndPath[(slashIndex + 1)..];
    }

    private string WslPathToUncPath(string path)
    {
        if (path == "$HOME")
        {
            path = _wslHomePath;
        }
        if (InstallationProfile.IsWindowsOnly)
            return path.Replace('/', '\\');
        return $"\\\\wsl.localhost\\{_wslDistroName}{path.Replace('/', '\\')}";
    }

    private async void RegisterExistingProject_Click(object sender, RoutedEventArgs e)
    {
        List<ProjectCandidateDto> candidates = [];
        try
        {
            await RunBusyAsync("Codex履歴を読み込み中...", async () =>
            {
                candidates = await _client.ListProjectCandidatesAsync() ?? [];
                StatusText.Text = candidates.Count == 0
                    ? "scan complete | no candidates"
                    : $"scan complete | {candidates.Count} candidate(s)";
            });
        }
        catch (Exception ex)
        {
            StatusText.Text = $"candidate scan error | {ex.Message}";
            return;
        }

        var dialog = new ProjectHistoryImportDialog(candidates) { Owner = this };
        if (dialog.ShowDialog() == true && dialog.SelectedPaths.Count > 0)
        {
            var selectedPaths = dialog.SelectedPaths.ToArray();
            try
            {
                await RunBusyAsync($"選択した{selectedPaths.Length}プロジェクトの履歴を読み込み中...", async () =>
                {
                    var imported = await _client.ImportProjectCandidatesAsync(selectedPaths) ?? [];
                    await RefreshProjectsAsync();
                    StatusText.Text = $"履歴の読み込み完了 | {imported.Count}プロジェクト";
                });
            }
            catch (Exception ex)
            {
                StatusText.Text = $"import error | {ex.Message}";
            }
        }
    }

    private void NewChat_Click(object sender, RoutedEventArgs e)
    {
        if (_selectedProject is not ProjectDto project)
        {
            return;
        }
        _selectionGeneration++;
        RememberSelectedChatHistory();
        _selectedProject = project;
        _selectedChat = null;
        ShowEmptyMessageCollection();
        UpdateCommandButtonState();
        UpdateRightPaneVisibility();
        StatusText.Text = $"project | {project.Name} | メッセージ送信で新規チャットを作成";
        NewChatMessageBox.Focus();
    }

    private async void RenameChat_Click(object sender, RoutedEventArgs e)
    {
        if (_selectedProject is not ProjectDto project || _selectedChat is not ChatDto chat)
        {
            return;
        }
        await BeginEditChatAsync(project.Id, chat.Id);
    }

    private async Task BeginEditChatAsync(string projectId, string chatId)
    {
        var item = FindChatItem(projectId, chatId);
        if (item is null)
        {
            return;
        }

        foreach (var chatItem in _projectTree.SelectMany(project => project.Chats))
        {
            chatItem.IsEditing = false;
        }

        item.ResetEditTitle();
        item.IsEditing = true;
        await Dispatcher.InvokeAsync(() =>
        {
            ProjectTree.UpdateLayout();
            if (FindVisualChild<TextBox>(ProjectTree, textBox => ReferenceEquals(textBox.DataContext, item)) is TextBox editor)
            {
                editor.Focus();
                editor.SelectAll();
            }
        }, DispatcherPriority.Loaded);
    }

    private ChatTreeItem? FindChatItem(string projectId, string chatId)
    {
        return FindProjectItem(projectId)?.Chats.FirstOrDefault(item => item.Chat.Id == chatId);
    }

    private ChatTreeItem? FindChatItem(string chatId)
    {
        return _projectTree.SelectMany(project => project.Chats).FirstOrDefault(item => item.Chat.Id == chatId);
    }

    private string? ProjectIdForChat(string chatId)
    {
        if (_activeRunsByChat.TryGetValue(chatId, out var activeRun))
        {
            return activeRun.ProjectId;
        }
        if (_selectedChat?.Id == chatId)
        {
            return _selectedProject?.Id;
        }
        return FindChatItem(chatId)?.Project.Id;
    }

    private void SetChatAutomationState(string chatId, bool hasAutomation, bool hasEnabledAutomation)
    {
        if (FindChatItem(chatId) is not { } item)
        {
            return;
        }
        item.SetAutomationState(hasAutomation, hasEnabledAutomation);
        if (_selectedChat?.Id == chatId)
        {
            _selectedChat = item.Chat;
        }
    }

    private void SetChatUnloadedHistoryIndicator(string projectId, string chatId, bool hasUnloadedHistory)
    {
        var key = (projectId, chatId);
        if (hasUnloadedHistory)
        {
            _chatsWithUnloadedHistory.Add(key);
        }
        else
        {
            _chatsWithUnloadedHistory.Remove(key);
        }

        if (FindChatItem(projectId, chatId) is { } item)
        {
            item.HasUnloadedHistory = hasUnloadedHistory;
        }
    }

    private void SetChatUnloadedHistoryIndicator(string chatId, bool hasUnloadedHistory)
    {
        if (ProjectIdForChat(chatId) is { } projectId)
        {
            SetChatUnloadedHistoryIndicator(projectId, chatId, hasUnloadedHistory);
        }
    }

    private bool IsChatRunning(string chatId)
    {
        return _runActivityDepthByChat.ContainsKey(chatId) || ActiveRunForChat(chatId) is not null
            || _queuedComposerSubmissions.Any(item => item.ChatId == chatId && item.State != "failed");
    }

    private void UpdateChatRunningIndicator(string chatId)
    {
        if (FindChatItem(chatId) is { } item)
        {
            item.IsRunning = IsChatRunning(chatId);
        }
        UpdateProjectRunningIndicators();
    }

    private bool IsProjectRunning(string projectId)
    {
        return _activeRunsByChat.Values.Any(run => run.ProjectId == projectId)
            || _queuedComposerSubmissions.Any(item => item.ProjectId == projectId && item.State != "failed")
            || _runActivityDepthByChat.Keys.Any(chatId => ProjectIdForChat(chatId) == projectId);
    }

    private void UpdateProjectRunningIndicators()
    {
        foreach (var projectItem in _projectTree)
        {
            projectItem.HasQueuedNewChat = _queuedComposerSubmissions.Any(item =>
                item.ProjectId == projectItem.Project.Id && item.ChatId is null && item.State != "failed");
            projectItem.IsRunning = IsProjectRunning(projectItem.Project.Id);
        }
    }

    private void MarkChatUnreadIfConversationNotVisible(string projectId, string chatId)
    {
        if (_selectedProject?.Id == projectId
            && _selectedChat?.Id == chatId
            && ReferenceEquals(MainTabs.SelectedItem, ConversationTab))
        {
            return;
        }
        SetChatUnloadedHistoryIndicator(projectId, chatId, true);
    }

    private void MarkChatUnreadIfConversationNotVisible(string chatId)
    {
        if (ProjectIdForChat(chatId) is { } projectId)
        {
            MarkChatUnreadIfConversationNotVisible(projectId, chatId);
        }
    }

    private void MarkSelectedConversationSeen()
    {
        if (_selectedProject is ProjectDto project
            && _selectedChat is ChatDto chat
            && ReferenceEquals(MainTabs.SelectedItem, ConversationTab))
        {
            SetChatUnloadedHistoryIndicator(project.Id, chat.Id, false);
        }
    }

    private async Task CommitChatTitleEditAsync(ChatTreeItem item)
    {
        if (!item.IsEditing)
        {
            return;
        }

        var title = item.EditTitle.Trim();
        if (string.IsNullOrWhiteSpace(title))
        {
            item.ResetEditTitle();
            item.IsEditing = false;
            return;
        }

        var previousTitle = item.Chat.Title;
        item.IsEditing = false;
        if (title == previousTitle)
        {
            return;
        }

        item.SetTitle(title);
        try
        {
            var updated = await _client.RenameChatAsync(item.Project.Id, item.Chat.Id, title);
            item.SetTitle(updated?.Title ?? title);
            _selectedProject = item.Project;
            _selectedChat = item.Chat;
            StatusText.Text = $"chat | {item.Project.Name} | {item.Title}";
        }
        catch (Exception ex)
        {
            item.SetTitle(previousTitle);
            StatusText.Text = $"rename chat error | {ShortError(ex)}";
        }
    }

    private void CancelChatTitleEdit(ChatTreeItem item)
    {
        item.ResetEditTitle();
        item.IsEditing = false;
        ProjectTree.Focus();
    }

    private async Task ArchiveChatAsync(ChatTreeItem item)
    {
        if (item.IsArchiving)
        {
            return;
        }

        item.IsArchiving = true;
        BeginActivity($"Archiving chat... | {item.Title}");
        try
        {
            var archived = await _client.ArchiveChatAsync(item.Project.Id, item.Chat.Id);
            InvalidateProjectChatLoads(item.Project.Id);
            await RemoveChatFromTreeAsync(item.Project.Id, item.Chat.Id, archived?.ArchivedChildIds);
        }
        catch (Exception ex)
        {
            if (FindProjectItem(item.Project.Id) is { } projectItem)
                await LoadProjectChatsAsync(projectItem);
            StatusText.Text = $"archive chat warning | {ShortError(ex)}";
        }
        finally
        {
            item.IsArchiving = false;
            EndActivity();
        }
    }

    private async Task DeleteChatAsync(ChatTreeItem item)
    {
        var projectId = item.Project.Id;
        var chatId = item.Chat.Id;
        if (item.IsArchiving)
            return;
        if (IsChatRunning(chatId) || _handoffsByChat.ContainsKey(chatId))
        {
            StatusText.Text = "チャットの処理が終わってから削除してください。";
            return;
        }
        if (System.Windows.MessageBox.Show(this,
                $"「{item.Title}」と、紐づくサブエージェントのチャット履歴・オートメーションを完全に削除します。よろしいですか？",
                "チャットの削除", MessageBoxButton.YesNo, MessageBoxImage.Warning, MessageBoxResult.No) != MessageBoxResult.Yes)
            return;

        item.IsArchiving = true;
        BeginActivity($"チャットを削除中… | {item.Title}");
        UpdateCommandButtonState();
        try
        {
            var deleted = await _client.DeleteChatPermanentlyAsync(projectId, chatId);
            InvalidateProjectChatLoads(projectId);
            await RemoveChatFromTreeAsync(projectId, chatId, deleted?.DeletedChildIds);
            StatusText.Text = $"チャットを削除しました | {item.Title}";
        }
        catch (Exception ex)
        {
            if (FindProjectItem(projectId) is { } projectItem)
                await LoadProjectChatsAsync(projectItem);
            StatusText.Text = $"チャットの削除を完了できませんでした | {ShortError(ex)}";
        }
        finally
        {
            item.IsArchiving = false;
            EndActivity();
            UpdateCommandButtonState();
        }
    }

    private static string ShortError(Exception ex)
    {
        var message = ex.Message;
        try
        {
            using var document = JsonDocument.Parse(message);
            if (document.RootElement.TryGetProperty("error", out var error) &&
                error.TryGetProperty("message", out var detail) &&
                detail.ValueKind == JsonValueKind.String)
            {
                message = detail.GetString() ?? message;
            }
        }
        catch
        {
        }
        return message.Length > 220 ? message[..217] + "..." : message;
    }

    private async Task RemoveChatFromTreeAsync(string projectId, string chatId, IReadOnlyList<string>? childIds = null)
    {
        var projectItem = _projectTree.FirstOrDefault(item => item.Project.Id == projectId);
        if (projectItem is null)
        {
            return;
        }

        var removedIds = new HashSet<string>(childIds ?? [], StringComparer.Ordinal) { chatId };
        var removedIndex = projectItem.Chats.ToList().FindIndex(item => removedIds.Contains(item.Chat.Id));
        if (removedIndex < 0)
        {
            return;
        }

        var nextItem = projectItem.Chats.Skip(removedIndex).FirstOrDefault(item => !item.IsHiddenBySubagentCollapse && !removedIds.Contains(item.Chat.Id))
            ?? projectItem.Chats.Take(removedIndex).LastOrDefault(item => !item.IsHiddenBySubagentCollapse);
        var removedWasSelected = _selectedChat is not null && removedIds.Contains(_selectedChat.Id);
        if (removedWasSelected)
        {
            RememberSelectedChatHistory();
        }
        foreach (var removed in projectItem.Chats.Where(item => removedIds.Contains(item.Chat.Id)).ToArray())
            projectItem.Chats.Remove(removed);
        UpdateSubagentVisibility(projectItem);
        foreach (var removedId in removedIds)
        {
            _composerDraftsByChat.Remove(removedId);
            RemoveChatHistoryCache(ChatHistoryCacheKey(projectItem.Project.Id, removedId));
        }

        if (!removedWasSelected)
        {
            SaveUiState();
            return;
        }

        _selectedChat = null;
        ShowEmptyMessageCollection();
        if (nextItem is not null)
        {
            await SelectChatAsync(nextItem);
            await SelectTreeItemAsync(nextItem);
            return;
        }

        await SelectProjectAsync(projectItem.Project);
        await SelectTreeItemAsync(projectItem);
    }

    private async Task SelectTreeItemAsync(object item)
    {
        await Dispatcher.InvokeAsync(() =>
        {
            _suppressTreeSelectionChanged = true;
            try
            {
                ProjectTree.UpdateLayout();
                if (item is ProjectTreeItem projectItem)
                {
                    if (ProjectTree.ItemContainerGenerator.ContainerFromItem(projectItem) is TreeViewItem projectContainer)
                    {
                        projectContainer.IsSelected = true;
                        projectContainer.Focus();
                    }
                    return;
                }

                if (item is ChatTreeItem chatItem)
                {
                    var parentItem = _projectTree.FirstOrDefault(project => project.Project.Id == chatItem.Project.Id);
                    if (parentItem is null ||
                        ProjectTree.ItemContainerGenerator.ContainerFromItem(parentItem) is not TreeViewItem projectContainer)
                    {
                        return;
                    }

                    parentItem.IsExpanded = true;
                    projectContainer.IsExpanded = true;
                    projectContainer.UpdateLayout();
                    if (projectContainer.ItemContainerGenerator.ContainerFromItem(chatItem) is TreeViewItem chatContainer)
                    {
                        chatContainer.IsSelected = true;
                        chatContainer.Focus();
                    }
                }
            }
            finally
            {
                _suppressTreeSelectionChanged = false;
            }
        }, DispatcherPriority.Loaded);
    }

    private async Task RelocateProjectAsync(ProjectTreeItem item)
    {
        var project = item.Project;
        var (currentParent, currentDirectoryName) = ProjectPathParts(project.Path);
        var parentPath = SelectProjectDirectory("移動先の親ディレクトリを選択", currentParent);
        if (string.IsNullOrWhiteSpace(parentPath))
        {
            return;
        }
        var directoryName = Prompt("新しいプロジェクトディレクトリ名", currentDirectoryName)?.Trim();
        if (string.IsNullOrWhiteSpace(directoryName))
        {
            return;
        }
        var targetPath = parentPath == "/"
            ? $"/{directoryName}"
            : $"{parentPath.TrimEnd('/')}/{directoryName}";
        if (targetPath == project.Path.TrimEnd('/'))
        {
            return;
        }
        var message =
            "実際のプロジェクトディレクトリを移動し、Codex Liteの登録パスを更新します。\n" +
            "移動先が既に存在する場合や、チャット・オートメーションの実行中は変更しません。\n\n" +
            $"変更前: {project.Path}\n変更後: {targetPath}\n\n" +
            "プロジェクトの表示名は変更されません。";
        if (System.Windows.MessageBox.Show(this, message, "プロジェクトディレクトリの移動・名前変更", MessageBoxButton.OKCancel, MessageBoxImage.Warning) != MessageBoxResult.OK)
        {
            return;
        }

        try
        {
            await RunActivityAsync("プロジェクトディレクトリを移動中...", async () =>
            {
                var updated = await _client.RelocateProjectAsync(project.Id, parentPath, directoryName);
                if (updated is null)
                {
                    throw new InvalidOperationException("The daemon returned no relocated project.");
                }
                item.SetProject(updated);
                if (_selectedProject?.Id == updated.Id)
                {
                    _selectedProject = updated;
                    await RefreshFilesAsync("");
                }
                UpdateCommandButtonState();
                SaveUiState();
                StatusText.Text = $"project moved | {updated.Path}";
            });
        }
        catch (Exception ex)
        {
            StatusText.Text = $"move project error | {ShortError(ex)}";
        }
    }

    private static (string ParentPath, string DirectoryName) ProjectPathParts(string projectPath)
    {
        var trimmed = projectPath.TrimEnd('/');
        var separator = trimmed.LastIndexOf('/');
        if (separator < 0)
        {
            return ("/", trimmed);
        }
        var parent = separator == 0 ? "/" : trimmed[..separator];
        return (parent, trimmed[(separator + 1)..]);
    }

    private async Task RenameProjectAsync(ProjectDto project)
    {
        await BeginEditProjectAsync(project.Id);
    }

    private async Task BeginEditProjectAsync(string projectId)
    {
        var item = FindProjectItem(projectId);
        if (item is null)
        {
            return;
        }

        foreach (var projectItem in _projectTree)
        {
            projectItem.IsEditing = false;
            foreach (var chatItem in projectItem.Chats)
            {
                chatItem.IsEditing = false;
            }
        }

        item.ResetEditName();
        item.IsEditing = true;
        await Dispatcher.InvokeAsync(() =>
        {
            ProjectTree.UpdateLayout();
            if (FindVisualChild<TextBox>(ProjectTree, textBox => ReferenceEquals(textBox.DataContext, item)) is TextBox editor)
            {
                editor.Focus();
                editor.SelectAll();
            }
        }, DispatcherPriority.Loaded);
    }

    private ProjectTreeItem? FindProjectItem(string projectId)
    {
        return _projectTree.FirstOrDefault(item => item.Project.Id == projectId);
    }

    private async Task SelectProjectInTreeAsync(string projectId)
    {
        var item = FindProjectItem(projectId);
        if (item is null)
        {
            return;
        }
        await SelectProjectAsync(item.Project);
        await Dispatcher.InvokeAsync(() =>
        {
            ProjectTree.UpdateLayout();
            if (ProjectTree.ItemContainerGenerator.ContainerFromItem(item) is TreeViewItem container)
            {
                container.IsSelected = true;
                container.Focus();
            }
        }, DispatcherPriority.Loaded);
    }

    private async Task FocusProjectItemInTreeAsync(ProjectTreeItem item)
    {
        await Dispatcher.InvokeAsync(() =>
        {
            ProjectTree.UpdateLayout();
            if (ProjectTree.ItemContainerGenerator.ContainerFromItem(item) is TreeViewItem container)
            {
                _suppressTreeSelectionChanged = true;
                try
                {
                    container.IsSelected = true;
                    container.Focus();
                }
                finally
                {
                    _suppressTreeSelectionChanged = false;
                }
            }
        }, DispatcherPriority.Loaded);
    }

    private async Task CommitProjectNameEditAsync(ProjectTreeItem item)
    {
        if (!item.IsEditing)
        {
            return;
        }

        var name = item.EditName.Trim();
        if (string.IsNullOrWhiteSpace(name))
        {
            item.ResetEditName();
            item.IsEditing = false;
            return;
        }

        var previousName = item.Project.Name;
        item.IsEditing = false;
        if (name == previousName)
        {
            return;
        }

        item.SetName(name);
        try
        {
            var updated = await _client.RenameProjectAsync(item.Project.Id, name);
            item.SetName(updated?.Name ?? name);
            _selectedProject = item.Project;
            StatusText.Text = $"project | {item.Name} | {item.Project.Path}";
        }
        catch (Exception ex)
        {
            item.SetName(previousName);
            StatusText.Text = $"rename project error | {ShortError(ex)}";
        }
    }

    private void CancelProjectNameEdit(ProjectTreeItem item)
    {
        item.ResetEditName();
        item.IsEditing = false;
        ProjectTree.Focus();
    }

    private async Task DeleteProjectAsync(ProjectDto project)
    {
        var message = $"このプロジェクトの登録を解除します。ファイルやディレクトリは削除されません。\n\n{project.Name}\n{project.Path}";
        if (System.Windows.MessageBox.Show(this, message, "プロジェクト登録解除", MessageBoxButton.OKCancel, MessageBoxImage.Warning) == MessageBoxResult.OK)
        {
            await _client.DeleteProjectAsync(project.Id);
            await RemoveProjectFromTreeAsync(project.Id);
            StatusText.Text = $"project unregistered | {project.Name}";
        }
    }

    private void ProjectMenu_Click(object sender, RoutedEventArgs e)
    {
        OpenContextMenu(sender, e);
    }

    private readonly HashSet<string> _chatSubagentOperations = new(StringComparer.Ordinal);

    private async void ChatContextMenu_Opened(object sender, RoutedEventArgs e)
    {
        if (sender is not ContextMenu menu)
            return;
        var archive = menu.Items.OfType<MenuItem>().FirstOrDefault(item => item.Uid == "ArchiveChatSubagents");
        var delete = menu.Items.OfType<MenuItem>().FirstOrDefault(item => item.Uid == "DeleteChatSubagents");
        if (archive is null || delete is null)
            return;
        archive.IsEnabled = delete.IsEnabled = false;
        var request = new object();
        menu.Tag = request;
        if (menu.PlacementTarget is not FrameworkElement { Tag: ChatTreeItem chat }
            || !chat.IsAvailable || _chatSubagentOperations.Contains(chat.Chat.Id))
            return;
        try
        {
            var targets = await _client.GetChatSubagentTargetsAsync(chat.Project.Id, chat.Chat.Id);
            if (!menu.IsOpen || !ReferenceEquals(menu.Tag, request) || targets is null)
                return;
            menu.Tag = targets;
            archive.IsEnabled = targets.ArchivableIds.Count > 0;
            delete.IsEnabled = targets.DeletableIds.Count > 0;
        }
        catch (Exception ex)
        {
            if (menu.IsOpen && ReferenceEquals(menu.Tag, request))
                StatusText.Text = $"サブエージェントの一覧を確認できませんでした | {ShortError(ex)}";
        }
    }

    private async void ChangeChatSubagentsMenu_Click(object sender, RoutedEventArgs e)
    {
        if (sender is not MenuItem entry
            || ItemsControl.ItemsControlFromItemContainer(entry) is not ContextMenu
                { PlacementTarget: FrameworkElement { Tag: ChatTreeItem chat }, Tag: ChatSubagentTargetsDto targets })
            return;
        var deleting = entry.Uid == "DeleteChatSubagents";
        var projectId = chat.Project.Id;
        var chatId = chat.Chat.Id;
        var ids = deleting ? targets.DeletableIds : targets.ArchivableIds;
        if (ids.Count == 0 || !_chatSubagentOperations.Add(chatId))
            return;
        try
        {
            if (deleting && System.Windows.MessageBox.Show(this,
                    $"「{chat.Title}」配下のサブエージェント {ids.Count} 件を、アーカイブ済みも含めて完全に削除します。親チャットや別のチャットの配下は削除しません。よろしいですか？",
                    "サブエージェントの完全削除", MessageBoxButton.YesNo, MessageBoxImage.Warning, MessageBoxResult.No) != MessageBoxResult.Yes)
                return;
            var action = deleting ? "削除" : "アーカイブ";
            BeginActivity($"サブエージェントを{action}中… | {chat.Title}");
            try
            {
                var result = await _client.ChangeChatSubagentsAsync(projectId, chatId, deleting, ids);
                if (result is null)
                    throw new InvalidOperationException("処理結果を確認できませんでした。");
                InvalidateProjectChatLoads(projectId);
                if (result.ChangedIds.FirstOrDefault() is { } first)
                    await RemoveChatFromTreeAsync(projectId, first, result.ChangedIds);
                StatusText.Text = $"サブエージェント {result.ChangedIds.Count} 件を{action}しました。";
            }
            catch (Exception ex)
            {
                if (FindProjectItem(projectId) is { } project)
                    await LoadProjectChatsAsync(project);
                StatusText.Text = $"サブエージェントの{action}を完了できませんでした | {ShortError(ex)}";
            }
            finally
            {
                EndActivity();
            }
        }
        finally
        {
            _chatSubagentOperations.Remove(chatId);
        }
    }

    private void ChatMenu_Click(object sender, RoutedEventArgs e)
    {
        OpenContextMenu(sender, e);
    }

    private void HistoryWarning_Click(object sender, RoutedEventArgs e)
    {
        if (sender is Button { ContextMenu: not null } button)
        {
            button.ContextMenu.PlacementTarget = button;
            button.ContextMenu.IsOpen = true;
            e.Handled = true;
        }
    }

    private async void RecheckHistoryWarning_Click(object sender, RoutedEventArgs e)
    {
        if (GetChatFromMenu(sender) is ChatTreeItem item
            && FindProjectItem(item.Project.Id) is ProjectTreeItem project)
        {
            await LoadProjectChatsAsync(project);
        }
    }

    private async void ChooseModelForHistoryWarning_Click(object sender, RoutedEventArgs e)
    {
        if (GetChatFromMenu(sender) is not ChatTreeItem item)
        {
            return;
        }

        try
        {
            var generation = _selectionGeneration;
            if (!IsSelectionCurrent(generation, item.Project.Id, item.Chat.Id))
            {
                generation = ++_selectionGeneration;
                await SelectChatAsync(item, generation);
                if (!IsSelectionCurrent(generation, item.Project.Id, item.Chat.Id))
                {
                    return;
                }
                await SelectTreeItemAsync(item);
            }
            if (IsSelectionCurrent(generation, item.Project.Id, item.Chat.Id) && ChatModelBox.IsEnabled)
            {
                ConversationTab.IsSelected = true;
                ChatModelBox.Focus();
                ChatModelBox.IsDropDownOpen = true;
            }
        }
        catch (Exception ex)
        {
            StatusText.Text = $"モデルの選択を開けませんでした | {ShortError(ex)}";
        }
    }

    private static void OpenContextMenu(object sender, RoutedEventArgs e)
    {
        if (sender is FrameworkElement { ContextMenu: not null } element)
        {
            SelectTreeItemForContextMenu(element);
            element.ContextMenu.PlacementTarget = element;
            element.ContextMenu.IsOpen = true;
            e.Handled = true;
        }
    }

    private static void SelectTreeItemForContextMenu(FrameworkElement element)
    {
        if (FindVisualAncestor<TreeViewItem>(element) is TreeViewItem treeItem)
        {
            treeItem.IsSelected = true;
            treeItem.Focus();
        }
    }

    private async void RenameProjectMenu_Click(object sender, RoutedEventArgs e)
    {
        if (GetProjectItemFromMenu(sender) is ProjectTreeItem item)
        {
            await BeginEditProjectAsync(item.Project.Id);
        }
    }

    private async void RelocateProjectMenu_Click(object sender, RoutedEventArgs e)
    {
        if (GetProjectItemFromMenu(sender) is ProjectTreeItem item)
        {
            await RelocateProjectAsync(item);
        }
    }

    private async void DeleteProjectMenu_Click(object sender, RoutedEventArgs e)
    {
        if (GetProjectFromMenu(sender) is ProjectDto project)
        {
            await DeleteProjectAsync(project);
        }
    }

    private static ProjectDto? GetProjectFromMenu(object sender)
    {
        return GetProjectItemFromMenu(sender)?.Project;
    }

    private static ProjectTreeItem? GetProjectItemFromMenu(object sender)
    {
        if (sender is MenuItem { Tag: ProjectTreeItem taggedItem })
        {
            return taggedItem;
        }
        if (sender is MenuItem { Parent: ContextMenu { PlacementTarget: FrameworkElement { Tag: ProjectTreeItem item } } })
        {
            return item;
        }
        return null;
    }

    private async void RenameChatMenu_Click(object sender, RoutedEventArgs e)
    {
        if (GetChatFromMenu(sender) is ChatTreeItem item)
        {
            await BeginEditChatAsync(item.Project.Id, item.Chat.Id);
        }
    }

    private async void ArchiveChatMenu_Click(object sender, RoutedEventArgs e)
    {
        if (GetChatFromMenu(sender) is ChatTreeItem item)
        {
            await ArchiveChatAsync(item);
        }
    }

    private async void DeleteChatMenu_Click(object sender, RoutedEventArgs e)
    {
        if (GetChatFromMenu(sender) is ChatTreeItem item)
            await DeleteChatAsync(item);
    }

    private static ChatTreeItem? GetChatFromMenu(object sender)
    {
        if (sender is MenuItem { Tag: ChatTreeItem taggedItem })
        {
            return taggedItem;
        }
        if (sender is MenuItem { Parent: ContextMenu { PlacementTarget: FrameworkElement { Tag: ChatTreeItem item } } })
        {
            return item;
        }
        return null;
    }

    private async void ProjectTree_KeyDown(object sender, System.Windows.Input.KeyEventArgs e)
    {
        if (e.Key == Key.F2)
        {
            e.Handled = true;
            if (ProjectTree.SelectedItem is ChatTreeItem chatItem)
            {
                await SelectChatAsync(chatItem);
                await BeginEditChatAsync(chatItem.Project.Id, chatItem.Chat.Id);
            }
            else if (ProjectTree.SelectedItem is ProjectTreeItem projectItem)
            {
                await SelectProjectAsync(projectItem.Project);
                await BeginEditProjectAsync(projectItem.Project.Id);
            }
        }
        else if (e.Key == Key.Delete)
        {
            if (ProjectTree.SelectedItem is ChatTreeItem chatItem)
            {
                e.Handled = true;
                StatusText.Text = $"chat | {chatItem.Project.Name} | {chatItem.Title} | Delete is not available. Use archive.";
            }
            else if (ProjectTree.SelectedItem is ProjectTreeItem projectItem)
            {
                e.Handled = true;
                await SelectProjectAsync(projectItem.Project);
                await DeleteProjectAsync(projectItem.Project);
            }
        }
    }

    private async void ProjectNameEdit_KeyDown(object sender, System.Windows.Input.KeyEventArgs e)
    {
        if (sender is not TextBox { DataContext: ProjectTreeItem item })
        {
            return;
        }

        if (e.Key == Key.Enter)
        {
            e.Handled = true;
            await CommitProjectNameEditAsync(item);
            ProjectTree.Focus();
        }
        else if (e.Key == Key.Escape)
        {
            e.Handled = true;
            CancelProjectNameEdit(item);
        }
    }

    private async void ProjectNameEdit_LostKeyboardFocus(object sender, KeyboardFocusChangedEventArgs e)
    {
        if (sender is TextBox { DataContext: ProjectTreeItem item } && item.IsEditing)
        {
            await CommitProjectNameEditAsync(item);
        }
    }

    private async void ChatTitleEdit_KeyDown(object sender, System.Windows.Input.KeyEventArgs e)
    {
        if (sender is not TextBox { DataContext: ChatTreeItem item })
        {
            return;
        }

        if (e.Key == Key.Enter)
        {
            e.Handled = true;
            await CommitChatTitleEditAsync(item);
            ProjectTree.Focus();
        }
        else if (e.Key == Key.Escape)
        {
            e.Handled = true;
            CancelChatTitleEdit(item);
        }
    }

    private async void ChatTitleEdit_LostKeyboardFocus(object sender, KeyboardFocusChangedEventArgs e)
    {
        if (sender is TextBox { DataContext: ChatTreeItem item } && item.IsEditing)
        {
            await CommitChatTitleEditAsync(item);
        }
    }

    private async void Send_Click(object sender, RoutedEventArgs e) => await SubmitMessageBoxAsync();

    private async void NewChatSend_Click(object sender, RoutedEventArgs e) => await SubmitMessageBoxAsync();

    private async void MessageBox_PreviewKeyDown(object sender, System.Windows.Input.KeyEventArgs e)
    {
        await ComposerPreviewKeyDownAsync(e);
    }

    private async void NewChatMessageBox_PreviewKeyDown(object sender, System.Windows.Input.KeyEventArgs e)
    {
        await ComposerPreviewKeyDownAsync(e);
    }

    private async Task ComposerPreviewKeyDownAsync(System.Windows.Input.KeyEventArgs e)
    {
        if (TryHandleComposerPaste(e))
        {
            return;
        }
        if (IsComposerImeInputActive(e))
        {
            return;
        }
        if (e.OriginalSource is TextBox textBox && HandleComposerHistoryKey(textBox, e))
        {
            return;
        }
        var modifiers = e.KeyboardDevice.Modifiers;
        if (ComposerSendKey.ShouldSend(_composerSendKey, e.Key == Key.Enter,
            modifiers.HasFlag(ModifierKeys.Control), modifiers.HasFlag(ModifierKeys.Shift),
            modifiers.HasFlag(ModifierKeys.Alt), modifiers.HasFlag(ModifierKeys.Windows), false))
        {
            e.Handled = true;
            await SubmitMessageBoxAsync();
        }
    }

    private void UpdateComposerSendKeyHints()
    {
        var hint = ComposerSendKey.Hint(_composerSendKey);
        SendButton.ToolTip = hint;
        NewChatSendButton.ToolTip = hint;
    }

    private bool TryHandleComposerPaste(System.Windows.Input.KeyEventArgs e)
    {
        if (e.Key != Key.V || e.KeyboardDevice.Modifiers != System.Windows.Input.ModifierKeys.Control)
        {
            return false;
        }

        if (!CanAttachToComposer() || !System.Windows.Clipboard.ContainsImage())
        {
            return false;
        }

        AddClipboardImageAttachment();
        if (System.Windows.Clipboard.ContainsText())
        {
            // Leave the event unhandled so the TextBox also pastes the text.
            return false;
        }

        e.Handled = true;
        return true;
    }

    private void RegisterComposerImeHandlers(TextBox textBox)
    {
        textBox.AddHandler(TextCompositionManager.PreviewTextInputStartEvent, new TextCompositionEventHandler(Composer_TextInputStart), true);
        textBox.AddHandler(TextCompositionManager.PreviewTextInputUpdateEvent, new TextCompositionEventHandler(Composer_TextInputUpdate), true);
        textBox.AddHandler(TextCompositionManager.PreviewTextInputEvent, new TextCompositionEventHandler(Composer_TextInput), true);
        textBox.LostKeyboardFocus += (_, _) => _isComposerTextCompositionActive = false;
    }

    private void Composer_TextInputStart(object sender, TextCompositionEventArgs e)
    {
        _isComposerTextCompositionActive = !string.IsNullOrEmpty(e.TextComposition.CompositionText);
    }

    private void Composer_TextInputUpdate(object sender, TextCompositionEventArgs e)
    {
        _isComposerTextCompositionActive = !string.IsNullOrEmpty(e.TextComposition.CompositionText);
    }

    private void Composer_TextInput(object sender, TextCompositionEventArgs e)
    {
        _isComposerTextCompositionActive = false;
    }

    private bool IsComposerImeInputActive(System.Windows.Input.KeyEventArgs e)
    {
        return _isComposerTextCompositionActive || e.Key is Key.ImeProcessed or Key.DeadCharProcessed;
    }

    private void MessageBox_TextChanged(object sender, TextChangedEventArgs e)
    {
        if (!_isApplyingComposerDraft && sender is TextBox textBox)
        {
            RememberComposerDraft(textBox);
            _composerDraftSaveTimer.Stop();
            _composerDraftSaveTimer.Start();
        }
        if (!_isApplyingComposerHistory)
        {
            _composerHistoryIndex = null;
            _composerHistoryDraft = "";
        }
        RefreshSendTransportReadiness();
    }

    private void RememberComposerDraft(TextBox textBox)
    {
        if (_selectedProject is not ProjectDto project)
        {
            return;
        }
        if (_selectedChat is ChatDto chat && ReferenceEquals(textBox, MessageBox))
        {
            SetComposerDraft(_composerDraftsByChat, chat.Id, textBox.Text);
        }
        else if (_selectedChat is null && ReferenceEquals(textBox, NewChatMessageBox))
        {
            SetComposerDraft(_newChatComposerDraftsByProject, project.Id, textBox.Text);
        }
    }

    private void RememberCurrentComposerDraft()
    {
        if (_selectedProject is null)
        {
            return;
        }
        RememberComposerDraft(_selectedChat is null ? NewChatMessageBox : MessageBox);
    }

    private static void SetComposerDraft(Dictionary<string, string> drafts, string key, string content)
    {
        if (content.Length == 0)
        {
            drafts.Remove(key);
        }
        else
        {
            drafts[key] = content;
        }
    }

    private void RestoreCurrentComposerDraft()
    {
        if (_selectedProject is not ProjectDto project)
        {
            _activeComposerDraftContext = null;
            return;
        }
        var context = _selectedChat is ChatDto chat
            ? $"chat:{chat.Id}"
            : $"project:{project.Id}";
        if (string.Equals(_activeComposerDraftContext, context, StringComparison.Ordinal))
        {
            return;
        }
        _activeComposerDraftContext = context;

        var textBox = _selectedChat is null ? NewChatMessageBox : MessageBox;
        var draft = _selectedChat is ChatDto selectedChat
            ? _composerDraftsByChat.GetValueOrDefault(selectedChat.Id, "")
            : _newChatComposerDraftsByProject.GetValueOrDefault(project.Id, "");
        _isApplyingComposerDraft = true;
        try
        {
            textBox.Text = draft;
            textBox.CaretIndex = draft.Length;
            textBox.SelectionLength = 0;
        }
        finally
        {
            _isApplyingComposerDraft = false;
        }
    }

    private bool HandleComposerHistoryKey(TextBox textBox, System.Windows.Input.KeyEventArgs e)
    {
        if (e.KeyboardDevice.Modifiers != System.Windows.Input.ModifierKeys.None)
        {
            return false;
        }
        if (e.Key == Key.Up)
        {
            if (!IsCaretOnFirstTextLine(textBox))
            {
                return false;
            }
            if (!IsCaretAtTextStart(textBox))
            {
                e.Handled = true;
                MoveCaretToTextStart(textBox);
                return true;
            }
            e.Handled = true;
            ShowPreviousComposerHistory(textBox);
            return true;
        }
        if (e.Key == Key.Down)
        {
            if (!IsCaretOnLastTextLine(textBox))
            {
                return false;
            }
            if (!IsCaretAtTextEnd(textBox))
            {
                e.Handled = true;
                MoveCaretToTextEnd(textBox);
                return true;
            }
            e.Handled = true;
            ShowNextComposerHistory(textBox);
            return true;
        }
        return false;
    }

    private static bool IsCaretOnFirstTextLine(TextBox textBox)
    {
        return textBox.GetLineIndexFromCharacterIndex(Math.Clamp(textBox.CaretIndex, 0, textBox.Text.Length)) == 0;
    }

    private static bool IsCaretAtTextStart(TextBox textBox)
    {
        return textBox.CaretIndex <= 0;
    }

    private static bool IsCaretOnLastTextLine(TextBox textBox)
    {
        var caretLine = textBox.GetLineIndexFromCharacterIndex(Math.Clamp(textBox.CaretIndex, 0, textBox.Text.Length));
        var lastCharacterIndex = Math.Max(0, textBox.Text.Length - 1);
        var lastLine = textBox.GetLineIndexFromCharacterIndex(lastCharacterIndex);
        return caretLine >= lastLine;
    }

    private static bool IsCaretAtTextEnd(TextBox textBox)
    {
        return textBox.CaretIndex >= textBox.Text.Length;
    }

    private static void MoveCaretToTextStart(TextBox textBox)
    {
        textBox.CaretIndex = 0;
        textBox.SelectionLength = 0;
    }

    private static void MoveCaretToTextEnd(TextBox textBox)
    {
        textBox.CaretIndex = textBox.Text.Length;
        textBox.SelectionLength = 0;
    }

    private void ShowPreviousComposerHistory(TextBox textBox)
    {
        var history = CurrentComposerHistory();
        if (history.Count == 0)
        {
            return;
        }
        if (_composerHistoryIndex is null)
        {
            _composerHistoryDraft = textBox.Text;
            _composerHistoryIndex = history.Count;
        }
        if (_composerHistoryIndex <= 0)
        {
            return;
        }
        _composerHistoryIndex--;
        ApplyComposerHistoryText(textBox, history[_composerHistoryIndex.Value], caretAtEnd: false);
    }

    private void ShowNextComposerHistory(TextBox textBox)
    {
        var history = CurrentComposerHistory();
        if (_composerHistoryIndex is null)
        {
            return;
        }
        if (_composerHistoryIndex >= history.Count)
        {
            return;
        }
        _composerHistoryIndex++;
        ApplyComposerHistoryText(
            textBox,
            _composerHistoryIndex == history.Count ? _composerHistoryDraft : history[_composerHistoryIndex.Value],
            caretAtEnd: true);
    }

    private void ApplyComposerHistoryText(TextBox textBox, string value, bool caretAtEnd)
    {
        _isApplyingComposerHistory = true;
        try
        {
            textBox.Text = value;
            textBox.CaretIndex = caretAtEnd ? textBox.Text.Length : 0;
        }
        finally
        {
            _isApplyingComposerHistory = false;
        }
        UpdateCommandButtonState();
    }

    private List<string> CurrentComposerHistory()
    {
        var chatId = _selectedChat?.Id;
        if (!string.Equals(_composerHistoryContextChatId, chatId, StringComparison.Ordinal))
        {
            _composerHistoryContextChatId = chatId;
            _composerHistoryIndex = null;
            _composerHistoryDraft = "";
        }
        return chatId is null ? [] : GetComposerHistory(chatId);
    }

    private List<string> GetComposerHistory(string chatId)
    {
        if (!_composerHistoryByChat.TryGetValue(chatId, out var history))
        {
            history = new List<string>();
            _composerHistoryByChat[chatId] = history;
        }
        return history;
    }

    private void AddComposerHistory(string chatId, string content)
    {
        var clean = content.Trim();
        if (clean.Length == 0)
        {
            return;
        }
        var history = GetComposerHistory(chatId);
        if (history.Count > 0 && history[^1] == clean)
        {
            if (string.Equals(_composerHistoryContextChatId, chatId, StringComparison.Ordinal))
            {
                _composerHistoryIndex = null;
                _composerHistoryDraft = "";
            }
            return;
        }
        history.Add(clean);
        while (history.Count > ComposerHistoryLimit)
        {
            history.RemoveAt(0);
        }
        if (string.Equals(_composerHistoryContextChatId, chatId, StringComparison.Ordinal))
        {
            _composerHistoryIndex = null;
            _composerHistoryDraft = "";
        }
    }

    private Task SubmitMessageBoxAsync()
    {
        UpdateCommandButtonState();
        if ((_selectedChat is null && !NewChatSendButton.IsEnabled)
            || (_selectedChat is not null && !SendButton.IsEnabled))
        {
            return Task.CompletedTask;
        }
        QueueCurrentComposerSubmission();
        return Task.CompletedTask;
    }

    private void QueueCurrentComposerSubmission()
    {
        if (_selectedProject is not ProjectDto project || SelectedHandoff() is not null)
        {
            return;
        }
        var content = (_selectedChat is null ? NewChatMessageBox.Text : MessageBox.Text).Trim();
        var attachments = _pendingAttachments.ToArray();
        if (content.Length == 0 && attachments.Length == 0)
        {
            return;
        }
        if (content.Length == 0)
        {
            content = "添付ファイルを確認してください。";
        }
        _queuedComposerSubmissions.Add(new QueuedComposerSubmission(
            project.Id,
            _selectedChat?.Id,
            SelectedComposerModel(),
            UsesWindowsExecution() ? WindowsModelChoice().Effort : null,
            content,
            attachments));
        if (_selectedChat is null)
        {
            NewChatMessageBox.Text = "";
        }
        else
        {
            MessageBox.Text = "";
        }
        _pendingAttachments.Clear();
        _sendReadinessTimer.Start();
        RefreshVisibleComposerQueue();
        StatusText.Text = $"送信待ち | {_queuedComposerSubmissions.Count}件";
        WritePerformanceLog(
            "composer-queued",
            $"projectId={LogText(project.Id)} chatId={LogText(_selectedChat?.Id)} count={_queuedComposerSubmissions.Count}");
        UpdateCommandButtonState();
        _ = ProcessComposerQueueAsync();
    }

    private async Task ProcessComposerQueueAsync()
    {
        if (_isProcessingComposerQueue || _isClosing || !_client.HasEndpoint)
        {
            return;
        }
        _isProcessingComposerQueue = true;
        try
        {
            // Finish the input's TextChanged event and paint the queue before
            // sending. Preparation is optional: the message API starts Codex.
            await System.Windows.Threading.Dispatcher.Yield(DispatcherPriority.Background);
            while (!_isClosing)
            {
                if (SelectedHandoff() is not null)
                    return;

                var projectId = _selectedProject?.Id;
                var chatId = _selectedChat?.Id;
                var index = _queuedComposerSubmissions.FindIndex(item =>
                    string.Equals(item.ProjectId, projectId, StringComparison.Ordinal)
                    && string.Equals(item.ChatId, chatId, StringComparison.Ordinal)
                    && !string.Equals(item.State, "failed", StringComparison.Ordinal));
                if (index < 0)
                {
                    return;
                }
                var submission = _queuedComposerSubmissions[index];
                if (!submission.Receipt.CanCheck(DateTimeOffset.UtcNow)) return;
                try
                {
                    if (!string.Equals(_selectedProject?.Id, submission.ProjectId, StringComparison.Ordinal)
                        || !string.Equals(_selectedChat?.Id, submission.ChatId, StringComparison.Ordinal))
                    {
                        return;
                    }
                    submission.SetState("sending");
                    StatusText.Text = $"送信キューを処理中 | 残り {_queuedComposerSubmissions.Count}件";
                    var accepted = await SendCurrentMessageAsync(submission);
                    if (!accepted)
                    {
                        return;
                    }
                }
                catch (Exception ex)
                {
                    WritePerformanceLog(
                        "composer-queue-error",
                        $"type={LogText(ex.GetType().Name)} message={LogText(ex.Message)} count={_queuedComposerSubmissions.Count}");
                    submission.SetState("failed");
                    StatusText.Text = $"送信エラー | {ShortError(ex)}";
                    return;
                }
            }
        }
        finally
        {
            _isProcessingComposerQueue = false;
            _isPreparingSend = false;
            UpdateCommandButtonState();
        }
    }

    private void RefreshVisibleComposerQueue()
    {
        var projectId = _selectedProject?.Id;
        var chatId = _selectedChat?.Id;
        var expected = _queuedComposerSubmissions
            .Where(item => string.Equals(item.ProjectId, projectId, StringComparison.Ordinal)
                && string.Equals(item.ChatId, chatId, StringComparison.Ordinal))
            .ToArray();
        if (_visibleComposerSubmissions.SequenceEqual(expected))
        {
            return;
        }
        _visibleComposerSubmissions.Clear();
        foreach (var submission in expected)
        {
            _visibleComposerSubmissions.Add(submission);
        }
    }

    private void RemoveQueuedComposerSubmission(QueuedComposerSubmission submission)
    {
        _queuedComposerSubmissions.Remove(submission);
        RefreshVisibleComposerQueue();
        RefreshSendTransportReadiness();
        UpdateCommandButtonState();
        UpdateProjectRunningIndicators();
    }

    private void RetryComposerSubmission_Click(object sender, RoutedEventArgs e)
    {
        if (sender is not Button { DataContext: QueuedComposerSubmission submission }
            || !_queuedComposerSubmissions.Contains(submission)
            || !string.Equals(submission.State, "failed", StringComparison.Ordinal))
        {
            return;
        }
        submission.Receipt.ResetChecks();
        submission.SetState("queued");
        StatusText.Text = submission.NeedsReceiptConfirmation ? "受付確認待ち" : "再送待ち";
        _sendReadinessTimer.Start();
        UpdateCommandButtonState();
        UpdateProjectRunningIndicators();
        _ = ProcessComposerQueueAsync();
    }

    private void DeleteComposerSubmission_Click(object sender, RoutedEventArgs e)
    {
        if (sender is not Button { DataContext: QueuedComposerSubmission submission }
            || !_queuedComposerSubmissions.Contains(submission)
            || !string.Equals(submission.State, "failed", StringComparison.Ordinal))
        {
            return;
        }
        RemoveQueuedComposerSubmission(submission);
        StatusText.Text = "送信エラーの項目を削除しました";
    }

    private void AssignNewChatQueue(string projectId, string chatId)
    {
        foreach (var submission in _queuedComposerSubmissions.Where(item =>
                     string.Equals(item.ProjectId, projectId, StringComparison.Ordinal)
                     && item.ChatId is null))
        {
            submission.AssignChat(chatId);
        }
        RefreshVisibleComposerQueue();
    }

    private void AttachFiles_Click(object sender, RoutedEventArgs e)
    {
        var dialog = new Microsoft.Win32.OpenFileDialog
        {
            Multiselect = true,
            Title = "添付ファイルを選択",
            InitialDirectory = WslPathToUncPath("$HOME")
        };
        if (dialog.ShowDialog(this) != true)
        {
            return;
        }
        foreach (var fileName in dialog.FileNames)
        {
            AddAttachmentFromWindowsPath(fileName);
        }
    }

    private void Composer_PreviewDragOver(object sender, System.Windows.DragEventArgs e)
    {
        e.Effects = CanAcceptComposerFileDrop(e) ? DragDropEffects.Copy : DragDropEffects.None;
        e.Handled = true;
    }

    private void Composer_PreviewDrop(object sender, System.Windows.DragEventArgs e)
    {
        e.Handled = true;
        var hasFileDrop = e.Data.GetDataPresent(System.Windows.DataFormats.FileDrop);
        var canAttach = CanAttachToComposer();
        WritePerformanceLog(
            "composer-file-drop",
            $"source={LogText(sender.GetType().Name)} hasFileDrop={hasFileDrop} canAttach={canAttach} preparingSend={_isPreparingSend} projectId={LogText(_selectedProject?.Id)} chatId={LogText(_selectedChat?.Id)} canContinue={_selectedChat?.CanContinue}");
        if (!hasFileDrop || !canAttach)
        {
            StatusText.Text = "ここには添付できません";
            return;
        }

        if (e.Data.GetData(System.Windows.DataFormats.FileDrop) is not string[] paths || paths.Length == 0)
        {
            StatusText.Text = "添付できるファイルがありません";
            return;
        }

        var attachedCount = 0;
        var skippedDirectoryCount = 0;
        foreach (var path in paths)
        {
            if (Directory.Exists(path))
            {
                skippedDirectoryCount++;
                continue;
            }
            if (!File.Exists(path))
            {
                continue;
            }
            AddAttachmentFromWindowsPath(path);
            attachedCount++;
        }

        StatusText.Text = attachedCount switch
        {
            > 0 when skippedDirectoryCount > 0 => $"attached | {attachedCount} file(s), skipped {skippedDirectoryCount} folder(s)",
            > 0 => $"attached | {attachedCount} file(s)",
            _ when skippedDirectoryCount > 0 => "フォルダは添付できません",
            _ => "添付できるファイルがありません"
        };
        UpdateCommandButtonState();
    }

    private bool CanAcceptComposerFileDrop(System.Windows.DragEventArgs e)
    {
        if (!e.Data.GetDataPresent(System.Windows.DataFormats.FileDrop))
        {
            return false;
        }
        return CanAttachToComposer();
    }

    private bool CanAttachToComposer()
    {
        if (_selectedProject is null || _isPreparingSend || SelectedHandoff() is not null || IsLikelyExternalProcessing())
        {
            return false;
        }
        return _selectedChat is null || (_selectedChat.CanContinue && FindChatItem(_selectedChat.Id)?.IsArchiving != true);
    }

    private void PasteImage_Click(object sender, RoutedEventArgs e)
    {
        AddClipboardImageAttachment();
    }

    private void RemoveAttachment_Click(object sender, RoutedEventArgs e)
    {
        if (sender is Button { DataContext: MessageAttachmentDto attachment })
        {
            _pendingAttachments.Remove(attachment);
            StatusText.Text = $"attachment removed | {attachment.Name}";
            RefreshSendTransportReadiness();
        }
    }

    private void AddClipboardImageAttachment()
    {
        if (!System.Windows.Clipboard.ContainsImage())
        {
            StatusText.Text = "clipboard image not found";
            return;
        }
        var image = System.Windows.Clipboard.GetImage();
        if (image is null)
        {
            StatusText.Text = "clipboard image not found";
            return;
        }
        var directory = AttachmentDirectory();
        Directory.CreateDirectory(directory);
        var fileName = $"clipboard-{DateTimeOffset.Now:yyyyMMdd-HHmmss}-{Guid.NewGuid():N}.png";
        var windowsPath = Path.Combine(directory, fileName);
        using (var stream = File.Create(windowsPath))
        {
            var encoder = new PngBitmapEncoder();
            encoder.Frames.Add(BitmapFrame.Create(image));
            encoder.Save(stream);
        }
        AddAttachmentFromWindowsPath(windowsPath, "image");
    }

    private void AddAttachmentFromWindowsPath(string windowsPath, string? forcedKind = null)
    {
        var kind = forcedKind ?? (IsImagePath(windowsPath) ? "image" : "file");
        _pendingAttachments.Add(new MessageAttachmentDto(
            WindowsPathToWslPath(windowsPath),
            Path.GetFileName(windowsPath),
            kind,
            new Uri(windowsPath).AbsoluteUri));
        WritePerformanceLog("attachment-added", $"windowsPath={LogText(windowsPath)} wslPath={LogText(WindowsPathToWslPath(windowsPath))} kind={LogText(kind)}");
        StatusText.Text = $"attached | {Path.GetFileName(windowsPath)}";
        RefreshSendTransportReadiness();
    }

    private async Task<bool> SendCurrentMessageAsync(QueuedComposerSubmission submission)
    {
        using var phase = EnterUiPhase("SendCurrentMessage");
        if (_selectedProject is not ProjectDto project)
        {
            submission.SetState("failed");
            return false;
        }
        if (_selectedChat is { CanContinue: false } readOnlyChat)
        {
            StatusText.Text = $"read-only chat | {readOnlyChat.ContinueDisabledReason}";
            submission.SetState("failed");
            return false;
        }
        var startsNewChat = submission.ChatId is null;
        var content = submission.Content;
        var attachments = submission.Attachments;
        if (string.IsNullOrWhiteSpace(content) && attachments.Count == 0)
        {
            submission.SetState("failed");
            return false;
        }
        if (string.IsNullOrWhiteSpace(content))
        {
            content = "添付ファイルを確認してください。";
        }
        WritePerformanceLog(
            "send-request",
            $"projectId={LogText(project.Id)} selectedChatId={LogText(_selectedChat?.Id)} startsNewChat={startsNewChat} content={LogText(content)} attachments={LogText(AttachmentLogText(attachments), 12000)}");
        _isPreparingSend = true;
        UpdateCommandButtonState();
        ChatDto? chat;
        using (EnterUiPhase("SendCurrentMessage/EnsureChat"))
        {
            chat = await EnsureChatForSendAsync(project, content, submission.Model, submission.ReasoningEffort);
        }
        if (chat is null)
        {
            _isPreparingSend = false;
            submission.SetState("failed");
            UpdateCommandButtonState();
            WritePerformanceLog("send-aborted", "reason=chat-null");
            return false;
        }
        if (startsNewChat)
        {
            var native = IsWindowsModel(submission.Model);
            _windowsExecutionChoices[(project.Id, chat.Id)] = native;
            if (native)
                _windowsModelChoices[(project.Id, chat.Id)] = (WindowsChoiceFromRunModel(submission.Model), submission.ReasoningEffort ?? "");
            AssignNewChatQueue(project.Id, chat.Id);
        }
        AddComposerHistory(chat.Id, content);
        WritePerformanceLog("send-chat-ready", $"chatId={LogText(chat.Id)} title={LogText(chat.Title)}");
        var runCts = new CancellationTokenSource();
        var runToken = runCts.Token;
        _runProgress.Clear();
        SendButton.IsEnabled = false;
        NewChatSendButton.IsEnabled = false;
        AttachButton.IsEnabled = false;
        PasteImageButton.IsEnabled = false;
        NewChatAttachButton.IsEnabled = false;
        NewChatPasteImageButton.IsEnabled = false;
        CancelButton.IsEnabled = true;
        _isPreparingSend = false;
        RemoveComposerHint();
        RemoveNewChatComposerHint();
        var assistantMessageId = $"local-assistant-pending-{Guid.NewGuid():N}";
        var sendStartedAt = DateTimeOffset.Now;
        var startHeartbeat = new DispatcherTimer { Interval = TimeSpan.FromSeconds(1) };
        startHeartbeat.Tick += (_, _) =>
        {
            var elapsed = DateTimeOffset.Now - sendStartedAt;
            var message = $"開始待ち | {elapsed:mm\\:ss}";
            ShowPendingRunProgressForChat(chat.Id, message);
        };
        startHeartbeat.Start();
        BeginRunActivity(chat.Id, "応答を開始中...");
        ShowPendingRunProgressForChat(chat.Id, "開始待ち");
        var runAccepted = false;
        try
        {
            MessagePostResult? result;
            using (EnterUiPhase("SendCurrentMessage/PostMessage"))
            {
                if (submission.NeedsReceiptConfirmation) submission.SetState("confirming");
                result = await submission.Receipt.ResolveAsync(
                    () => _client.SendMessageAsync(project.Id, chat.Id, content, attachments, runToken, submission.RequestId, ActiveRunForChat(chat.Id)?.RunId, submission.Model, submission.ReasoningEffort),
                    () => _client.GetSubmissionReceiptAsync(project.Id, chat.Id, submission.RequestId, runToken),
                    ex =>
                    {
                        var uncertain = (ex is OperationCanceledException && !runToken.IsCancellationRequested)
                            || ex is System.Net.Http.HttpRequestException or IOException or JsonException
                            || (ex is DaemonRequestException requestError && (int)requestError.StatusCode >= 500);
                        if (uncertain) WritePerformanceLog("send-receipt-pending", $"requestId={submission.RequestId} type={ex.GetType().Name} message={LogText(ex.Message)}");
                        return uncertain;
                    }, DateTimeOffset.UtcNow);
            }
            if (result is not null)
            {
                runAccepted = true;
                RemoveQueuedComposerSubmission(submission);
                var alreadyTracked = ActiveRunForChat(chat.Id)?.RunId == result.RunId;
                using (EnterUiPhase("SendCurrentMessage/AppendLocalMessages"))
                {
                    AppendMessageForChat(project.Id, chat.Id, new MessageDto(
                        result.MessageId,
                        chat.Id,
                        "user",
                        content,
                        result.RunId,
                        result.CreatedAt ?? throw new InvalidOperationException("送信受付に保存時刻がありません。"),
                        "instruction",
                        attachments),
                        scrollToEnd: true);
                    if (!alreadyTracked)
                    {
                        AppendMessageForChat(project.Id, chat.Id, new MessageDto(
                            assistantMessageId,
                            chat.Id,
                            "assistant",
                            StartingResponseText,
                            null,
                            DateTimeOffset.UtcNow.ToString("O"),
                            "waiting"),
                            scrollToEnd: true);
                    }
                }
                WritePerformanceLog("send-run-started", $"runId={LogText(result.RunId)} messageId={LogText(result.MessageId)}");
                var startElapsed = DateTimeOffset.Now - sendStartedAt;
                startHeartbeat.Stop();
                StatusText.Text = "応答中";
                ShowRunProgressForChat(chat.Id, $"実行中 | started after {startElapsed.TotalSeconds:F1}s");
                EndRunActivity(chat.Id);
                UpdateCommandButtonState();
                if (alreadyTracked)
                {
                    runCts.Dispose();
                }
                else
                {
                    _activeRunsByChat[chat.Id] = new ActiveUiRun(result.RunId, project.Id, chat.Id, runCts,
                        IsWindowsModel(submission.Model) ? WindowsProviderForChoice(submission.Model) : ProviderForModel(submission.Model));
                    _ = ContinueAcceptedRunAsync(result.RunId, project.Id, chat.Id, assistantMessageId, sendStartedAt, runToken);
                }
            }
            else
            {
                submission.SetState(submission.NeedsReceiptConfirmation && !submission.Receipt.Exhausted ? "confirming" : "failed");
                if (submission.NeedsReceiptConfirmation)
                {
                    StatusText.Text = submission.Receipt.Exhausted ? "受付未確認 | 受付確認ボタンで照合を再開できます" : "受付確認中（再送せず確認しています）";
                    ShowPendingRunProgressForChat(chat.Id, StatusText.Text);
                }
            }
        }
        catch (OperationCanceledException)
        {
            WritePerformanceLog("send-cancelled", $"runAccepted={runAccepted}");
            if (!runAccepted)
            {
                submission.SetState(submission.NeedsReceiptConfirmation && !submission.Receipt.Exhausted ? "confirming" : "failed");
            }
            var cancellationStatus = submission.NeedsReceiptConfirmation ? submission.StateLabel : "キャンセルしました";
            ReplaceMessageContentIfWaiting(chat.Id, assistantMessageId, cancellationStatus);
            StatusText.Text = cancellationStatus;
            ShowPendingRunProgressForChat(chat.Id, cancellationStatus);
        }
        catch (Exception ex)
        {
            WritePerformanceLog("send-error", $"type={LogText(ex.GetType().Name)} message={LogText(ex.Message)}");
            submission.SetState(submission.NeedsReceiptConfirmation && !submission.Receipt.Exhausted ? "confirming" : "failed");
            ReplaceMessageContentIfWaiting(chat.Id, assistantMessageId, $"send error | {ShortError(ex)}");
            StatusText.Text = $"{submission.StateLabel} | {ShortError(ex)}";
            ShowPendingRunProgressForChat(chat.Id, StatusText.Text);
        }
        finally
        {
            startHeartbeat.Stop();
            if (!runAccepted)
            {
                EndRunActivity(chat.Id);
                runCts.Dispose();
                CancelButton.IsEnabled = SelectedActiveRun() is not null;
            }
            UpdateCommandButtonState();
        }
        return runAccepted;
    }

    private async Task ContinueAcceptedRunAsync(
        string runId,
        string projectId,
        string chatId,
        string assistantMessageId,
        DateTimeOffset sendStartedAt,
        CancellationToken cancellationToken)
    {
        try
        {
            using (EnterUiPhase("SendCurrentMessage/StreamRun"))
            {
                await StreamRunAsync(runId, projectId, chatId, assistantMessageId, sendStartedAt, cancellationToken);
            }
        }
        catch (OperationCanceledException)
        {
            ReplaceMessageContentIfWaiting(chatId, assistantMessageId, "キャンセルしました");
            StatusText.Text = "キャンセルしました";
            ShowPendingRunProgressForChat(chatId, "キャンセルしました");
        }
        catch (Exception ex)
        {
            WritePerformanceLog("stream-background-error", $"runId={LogText(runId)} type={LogText(ex.GetType().Name)} message={LogText(ex.Message)}");
            ReplaceMessageContentIfWaiting(chatId, assistantMessageId, $"stream error | {ShortError(ex)}");
            StatusText.Text = $"stream error | {ShortError(ex)}";
        }
        finally
        {
            UpdateCommandButtonState();
        }
    }

    private async Task<ChatDto?> EnsureChatForSendAsync(ProjectDto project, string firstMessage, string model, string? reasoningEffort)
    {
        if (_selectedChat is ChatDto selectedChat)
        {
            return selectedChat;
        }

        var title = TitleFromFirstInstruction(firstMessage);
        try
        {
            var native = IsWindowsModel(model);
            var modeSettings = SettingsForPermissionMode(SelectedPermissionMode(NewChatPermissionModeBox) ?? "ask-for-approval");
            var created = await RunActivityAsync(
                "チャットを作成中...",
                () => _client.CreateChatAsync(
                    project.Id,
                    title,
                    modeSettings.PermissionProfile,
                    modeSettings.ApprovalPolicy,
                    native ? SelectedModel(NewChatModelBox) : model,
                    SelectedReasoningEffort(NewChatReasoningEffortBox),
                    modeSettings.ApprovalsReviewer,
                    windowsExecution: native,
                    windowsModel: native ? WindowsChoiceFromRunModel(model) : null,
                    windowsEffort: native ? reasoningEffort : null));
            if (created is null)
            {
                return null;
            }
            AddCreatedChatToTree(project, created);
            RememberSelectedChatHistory();
            _selectedProject = project;
            _selectedChat = created;
            ActivateChatHistory(project.Id, created.Id);
            UpdateCommandButtonState();
            UpdateRightPaneVisibility();
            await LoadChatRuntimeSettingsAsync(project.Id, created.Id);
            StatusText.Text = $"chat | {project.Name} | {created.Title}";
            return created;
        }
        catch (Exception ex)
        {
            StatusText.Text = $"create chat error | {ShortError(ex)}";
            return null;
        }
    }

    private void AddCreatedChatToTree(ProjectDto project, ChatDto chat)
    {
        // A list request started before this chat was created must not replace
        // the tree with its now-stale response and remove the new item again.
        InvalidateProjectChatLoads(project.Id);
        var projectItem = FindProjectItem(project.Id);
        if (projectItem is null)
        {
            return;
        }
        var existing = projectItem.Chats.FirstOrDefault(item => item.Chat.Id == chat.Id);
        if (existing is not null)
        {
            existing.SetTitle(chat.Title);
            _ = SelectTreeItemAsync(existing);
            return;
        }
        projectItem.IsExpanded = true;
        var chatItem = new ChatTreeItem(project, chat);
        projectItem.Chats.Insert(0, chatItem);
        RememberChatOrder(projectItem, projectItem.Chats.Select(item => item.Chat));
        _ = SelectTreeItemAsync(chatItem);
    }

    private static string TitleFromFirstInstruction(string content)
    {
        var text = string.Join(" ", content.Split((char[]?)null, StringSplitOptions.RemoveEmptyEntries));
        if (string.IsNullOrWhiteSpace(text))
        {
            return "New Chat";
        }
        return text.Length > 80 ? text[..77].TrimEnd() + "..." : text;
    }

    private async Task StreamRunAsync(string runId, string projectId, string chatId, string assistantMessageId, DateTimeOffset sendStartedAt, CancellationToken cancellationToken, long afterSequence = 0)
    {
        if (_isClosing) return;
        if (!_streamOwners.Add(runId)) return;
        using var streamLifetime = CancellationTokenSource.CreateLinkedTokenSource(cancellationToken, _runStreamShutdownCts.Token);
        if (_lastRunEventSequenceByRun.TryGetValue(runId, out var lastProcessed))
            afterSequence = Math.Max(afterSequence, lastProcessed);
        using var phase = EnterUiPhase("StreamRun");
        BeginRunActivity(chatId, "応答待ち...");
        var currentAssistantMessageId = assistantMessageId;
        var currentAgentMessageItemId = "";
        var currentAssistantMessagePhase = "";
        MarkAssistantMessageWaiting(chatId, currentAssistantMessageId, runId);
        var startedAt = DateTimeOffset.Now;
        var lastEventAt = startedAt;
        var lastEventName = "connected";
        var reconnectingMessage = "";
        var heartbeat = new DispatcherTimer { Interval = TimeSpan.FromSeconds(1) };
        var receivedOutput = false;
        var receivedOutputChars = 0;
        var completed = false;
        var receivedTerminal = false;
        var reconnectAfterStreamLoss = false;
        RunDto? terminalRunForReplay = null;
        heartbeat.Tick += (_, _) =>
        {
            var elapsed = DateTimeOffset.Now - startedAt;
            var idle = DateTimeOffset.Now - lastEventAt;
            var total = DateTimeOffset.Now - sendStartedAt;
            var elapsedText = RunTimeDisplay.Format(elapsed);
            var idleText = RunTimeDisplay.Format(idle);
            var totalText = RunTimeDisplay.Format(total);
            if (!string.IsNullOrWhiteSpace(reconnectingMessage))
            {
                ShowRunProgressForChat(chatId, $"{reconnectingMessage} | stream {elapsedText} | last {idleText} ago");
            }
            else if (_approvalsByRun.TryGetValue(runId, out var inbox) && inbox.Pending.Count != 0)
            {
                ShowRunProgressForChat(chatId, $"承認待ち | {inbox.Pending.Count}件");
            }
            else
            {
                ShowRunProgressForChat(chatId, $"実行中 | stream {elapsedText} | total {totalText} | last {lastEventName} {idleText} ago");
            }
        };
        heartbeat.Start();
        try
        {
            await foreach (var item in _client.StreamRunEventsAsync(runId, afterSequence, streamLifetime.Token))
            {
                if (item.Sequence > 0)
                {
                    if (_lastRunEventSequenceByRun.TryGetValue(runId, out var processedSequence)
                        && item.Sequence <= processedSequence) continue;
                }
                using var eventPhase = EnterUiPhase($"StreamRun/Event/{item.Event}");
                var occurredAt = ExtractSseString(item.Data, "occurredAt");
                if (!string.IsNullOrWhiteSpace(occurredAt)) _eventTimesByRun[runId] = occurredAt;
                // A replay may already have thousands of buffered events. Allow
                // paint and input between events instead of starving UI timers.
                if (item.Sequence % 32 == 0)
                    await System.Windows.Threading.Dispatcher.Yield(DispatcherPriority.Background);
                lastEventAt = DateTimeOffset.Now;
                lastEventName = item.Event;
                if (item.Event == "instructions")
                {
                    using var document = JsonDocument.Parse(item.Data);
                    foreach (var value in document.RootElement.GetProperty("messages").EnumerateArray())
                    {
                        var message = value.Deserialize<MessageDto>(new JsonSerializerOptions(JsonSerializerDefaults.Web));
                        if (message is not null && message.ChatId == chatId && message.Role == "user")
                        {
                            AppendMessageForChat(projectId, chatId, message, scrollToEnd: false);
                            if (value.TryGetProperty("requestId", out var requestId) && requestId.ValueKind == JsonValueKind.String)
                            {
                                foreach (var queued in _queuedComposerSubmissions.Where(queued =>
                                    queued.ProjectId == projectId && queued.ChatId == chatId
                                    && queued.RequestId == requestId.GetString()).ToArray())
                                    RemoveQueuedComposerSubmission(queued);
                            }
                        }
                    }
                    if (item.Sequence > 0) _lastRunEventSequenceByRun[runId] = item.Sequence;
                    continue;
                }
                if (item.Event == "approval")
                {
                    FlushReasoningProgress(runId);
                    HandleApprovalEvent(runId, item.Data, item.Sequence);
                }
                else if (item.Event == "output")
                {
                    reconnectingMessage = "";
                    var text = ExtractSseText(item.Data);
                    var agentMessageItemId = ExtractSseString(item.Data, "messageId");
                    var assistantMessagePhase = ExtractSseString(item.Data, "phase");
                    if (!string.IsNullOrWhiteSpace(agentMessageItemId)
                        && !agentMessageItemId.Equals(currentAgentMessageItemId, StringComparison.Ordinal))
                    {
                        FlushAssistantMessageText(currentAssistantMessageId);
                        if (HasRealAssistantContent(currentAssistantMessageId))
                        {
                            MarkAssistantMessageCompleted(chatId, currentAssistantMessageId);
                        }
                        RemoveAssistantPlaceholder(currentAssistantMessageId);
                        currentAssistantMessageId = $"local-assistant-{runId}-{agentMessageItemId}";
                        currentAgentMessageItemId = agentMessageItemId;
                    }
                    if (!string.IsNullOrWhiteSpace(assistantMessagePhase))
                    {
                        currentAssistantMessagePhase = assistantMessagePhase;
                    }
                    if (!receivedOutput && !string.IsNullOrEmpty(text))
                    {
                        WritePerformanceLog(
                            "stream-first-output",
                            $"runId={LogText(runId)} elapsedMs={(DateTimeOffset.Now - sendStartedAt).TotalMilliseconds:F0}");
                    }
                    receivedOutput |= !string.IsNullOrEmpty(text);
                    receivedOutputChars += text.Length;
                    AppendOrUpdateAssistantMessage(chatId, currentAssistantMessageId, runId, text, MessageKindForPhase(currentAssistantMessagePhase));
                }
                else if (item.Event == "error")
                {
                    reconnectingMessage = "";
                    var text = ExtractSseText(item.Data);
                    WritePerformanceLog("stream-error-event", $"runId={LogText(runId)} chars={text.Length} text={LogText(text)} raw={LogText(item.Data)}");
                    AppendOrUpdateAssistantMessage(chatId, currentAssistantMessageId, runId, text);
                }
                else if (item.Event == "progress")
                {
                    var progress = ExtractSseText(item.Data);
                    var progressMethod = ExtractSseString(item.Data, "method");
                    if (progressMethod is "approval/resolved" or "serverRequest/resolved")
                        RemoveRunApproval(runId, ExtractSseString(item.Data, "requestId"), item.Sequence);
                    var progressDetails = ExtractSseString(item.Data, "details");
                    if (IsCodexLiteDynamicToolProgress(progressMethod))
                    {
                        await RefreshCodexLiteDynamicToolProjectionAsync(projectId, chatId, progressMethod);
                    }
                    if (IsReasoningDeltaProgress(progressMethod))
                    {
                        QueueReasoningProgress(chatId, runId, progressMethod, ExtractReasoningDelta(progressDetails, progress));
                        _lastRunEventSequenceByRun[runId] = item.Sequence;
                        continue;
                    }
                    FlushReasoningProgress(runId);
                    WritePerformanceLog("stream-progress", $"runId={LogText(runId)} method={LogText(progressMethod)} summary={LogText(progress)} raw={LogText(item.Data)}");
                    if (progressMethod.Equals("app_server/reconnecting", StringComparison.Ordinal))
                    {
                        reconnectingMessage = progress;
                    }
                    else if (!IsLowLevelDeltaProgress(progressMethod, progress))
                    {
                        reconnectingMessage = "";
                    }
                    if (IsAssistantMessageBoundaryProgress(progressMethod))
                    {
                        FlushAssistantMessageText(currentAssistantMessageId);
                        if (HasRealAssistantContent(currentAssistantMessageId))
                        {
                            MarkAssistantMessageCompleted(chatId, currentAssistantMessageId);
                            currentAssistantMessageId = $"local-assistant-boundary-{Guid.NewGuid():N}";
                        }
                        _lastRunEventSequenceByRun[runId] = item.Sequence;
                        continue;
                    }
                    var isDisplayableProgress = IsDisplayableProgress(progress);
                    if (isDisplayableProgress)
                    {
                        if (!IsLowLevelDeltaProgress(progressMethod, progress))
                        {
                            ShowRunProgressForChat(chatId, $"実行中 | {progress}");
                            AddRunProgress(progress, ProgressCategory(progressMethod, progress));
                        }
                    }
                    if (isDisplayableProgress && ShouldShowInlineProgress(progressMethod, progress))
                    {
                        FlushAssistantMessageText(currentAssistantMessageId);
                        if (HasRealAssistantContent(currentAssistantMessageId))
                        {
                            MarkAssistantMessageCompleted(chatId, currentAssistantMessageId);
                        }
                        else
                        {
                            RemoveAssistantPlaceholder(currentAssistantMessageId);
                        }
                        AddInlineProgressMessage(chatId, runId, progressMethod, progress, progressDetails);
                        currentAssistantMessageId = $"local-assistant-progress-{Guid.NewGuid():N}";
                    }
                }
                if (item.Event is "done" or "error")
                {
                    receivedTerminal = true;
                    FlushReasoningProgress(runId);
                    WritePerformanceLog(
                        "stream-terminal",
                        $"runId={LogText(runId)} event={LogText(item.Event)} outputChars={receivedOutputChars} raw={LogText(item.Data)}");
                    FlushAssistantMessageText(currentAssistantMessageId);
                    completed = item.Event == "done";
                    if (completed)
                    {
                        MarkAssistantMessageCompleted(chatId, currentAssistantMessageId);
                        StatusText.Text = "応答完了";
                        ShowRunProgressForChat(chatId, "完了");
                    }
                    else
                    {
                        StatusText.Text = "応答エラー";
                        ShowRunProgressForChat(chatId, "エラー");
                    }
                    var terminalStatus = ExtractSseString(item.Data, "status");
                    if (item.Event == "done" && terminalStatus.Equals("succeeded", StringComparison.OrdinalIgnoreCase))
                    {
                        // The completed stream already contains the visible answer.
                        // Replacing it with the persisted row is best-effort and must
                        // neither delay run completion nor fabricate an error answer.
                        if (ExtractSseString(item.Data, "historyThreadId").Length > 0 && FindProjectItem(projectId) is { } projectItem)
                            await LoadProjectChatsAsync(projectItem);
                        else
                            _ = ReconcileTerminalRunConclusionAsync(projectId, chatId, runId);
                    }
                    await CompleteHandoffRunAsync(chatId, runId, terminalStatus, ExtractSseString(item.Data, "message"));
                    _lastRunEventSequenceByRun.Remove(runId);
                    break;
                }
                _lastRunEventSequenceByRun[runId] = item.Sequence;
            }
            if (!receivedTerminal && !streamLifetime.IsCancellationRequested)
                throw new IOException("途中経過の配信が完了通知なしで終了しました。");
            if (completed && !receivedOutput)
            {
                ReplaceMessageContentIfWaiting(chatId, currentAssistantMessageId, "応答のストリーム出力なしで完了しました。");
            }
        }
        catch (Exception) when (_runStreamShutdownCts.IsCancellationRequested)
        {
            // A closing window intentionally drops its subscriptions.
        }
        catch (Exception ex) when (!cancellationToken.IsCancellationRequested)
        {
            try
            {
                using var timeout = new CancellationTokenSource(TimeSpan.FromSeconds(2));
                var daemonRun = await _client.GetRunAsync(runId, timeout.Token);
                reconnectAfterStreamLoss = daemonRun?.Status is "running" or "queued";
                if (!reconnectAfterStreamLoss
                    && daemonRun?.TerminalReason?.Equals("daemon_restarted", StringComparison.Ordinal) == true)
                {
                    terminalRunForReplay = daemonRun;
                }
            }
            catch (Exception stateError)
            {
                WritePerformanceLog(
                    "stream-state-check-error",
                    $"runId={LogText(runId)} type={LogText(stateError.GetType().Name)} message={LogText(stateError.Message)}");
            }
            if (reconnectAfterStreamLoss)
            {
                WritePerformanceLog(
                    "stream-lost-run-still-active",
                    $"runId={LogText(runId)} type={LogText(ex.GetType().Name)} message={LogText(ex.Message)}");
                ReplaceMessageContentIfWaiting(chatId, currentAssistantMessageId, "途中経過の配信が切れました。実行状態へ再接続しています...");
                StatusText.Text = "途中経過の配信切断 | 実行は継続中";
                ShowRunProgressForChat(chatId, "途中経過の配信へ再接続中");
            }
            else if (terminalRunForReplay is not null)
            {
                WritePerformanceLog(
                    "stream-lost-daemon-restarted",
                    $"runId={LogText(runId)} action=replay-persisted-events");
                ReplaceMessageContentIfWaiting(chatId, currentAssistantMessageId, "daemon再起動前の途中経過を復元しています...");
                StatusText.Text = "daemon再起動 | 保存済み途中経過を復元中";
                ShowRunProgressForChat(chatId, "保存済み途中経過を復元中");
            }
            else
            {
                ReplaceMessageContentIfWaiting(chatId, currentAssistantMessageId, $"stream error | {ShortError(ex)}");
                ShowRunProgressForChat(chatId, $"ストリームエラー | {ShortError(ex)}");
                throw;
            }
        }
        finally
        {
            heartbeat.Stop();
            _streamOwners.Remove(runId);
            _approvalsByRun.Remove(runId);
            FlushAssistantMessageText(currentAssistantMessageId);
            FlushReasoningProgress(runId, remove: true);
            if (_streamOwners.Count == 0 && _streamingText.Count == 0)
            {
                _eventTimesByRun.Clear();
                _eventTimesByMessage.Clear();
            }
            if (_activeRunsByChat.TryGetValue(chatId, out var activeRun) && activeRun.RunId == runId)
            {
                _activeRunsByChat.Remove(chatId);
                activeRun.Cancellation.Dispose();
            }
            EndRunActivity(chatId);
            UpdateCommandButtonState();
            if (ActiveRunForChat(chatId) is null) HideRunProgressForChat(chatId);
        }
        if (_isClosing) return;
        if (reconnectAfterStreamLoss)
        {
            await ReconcileActiveRunsAsync();
        }
        else if (terminalRunForReplay is not null && ActiveRunForChat(chatId) is null && ProjectIdForChat(chatId) is { } replayProjectId)
        {
            var replayCts = new CancellationTokenSource();
            _activeRunsByChat[chatId] = new ActiveUiRun(runId, replayProjectId, chatId, replayCts);
            UpdateChatRunningIndicator(chatId);
            var replaySequence = _lastRunEventSequenceByRun.TryGetValue(runId, out var lastSequence) ? lastSequence : 0;
            await TrackRecoveredRunAsync(terminalRunForReplay with { ProjectId = replayProjectId }, replaySequence, replayCts.Token);
        }
    }

    private async Task ReconcileTerminalRunConclusionAsync(string projectId, string chatId, string runId)
    {
        try
        {
            using var timeout = new CancellationTokenSource(TerminalMessageSyncTimeout);
            var conclusions = await _client.ListRunConclusionsAsync(runId, timeout.Token);

            if (conclusions.Count == 0)
            {
                WritePerformanceLog("terminal-conclusion-missing", $"runId={LogText(runId)}");
                return;
            }
            if (!_chatHistoryCache.TryGetValue(ChatHistoryCacheKey(projectId, chatId), out var entry))
            {
                return;
            }

            var shouldFollow = _selectedProject?.Id == projectId
                && _selectedChat?.Id == chatId
                && IsMessagesScrolledNearEnd();
            for (var i = entry.Messages.Count - 1; i >= 0; i--)
            {
                var message = entry.Messages[i];
                if (message.Id.StartsWith("local-", StringComparison.Ordinal)
                    && message.RunId == runId
                    && message.Kind.Equals("waiting", StringComparison.OrdinalIgnoreCase))
                {
                    entry.Messages.RemoveAt(i);
                }
            }

            var localConclusions = entry.Messages
                .Where(message => message.Id.StartsWith("local-", StringComparison.Ordinal)
                    && message.RunId == runId
                    && message.Kind.Equals("conclusion", StringComparison.OrdinalIgnoreCase))
                .ToList();
            var localIndex = 0;
            foreach (var conclusion in conclusions)
            {
                var existingIndex = entry.Messages.ToList().FindIndex(message => message.Id == conclusion.Id);
                if (existingIndex >= 0)
                {
                    entry.Messages[existingIndex] = conclusion;
                }
                else if (localIndex < localConclusions.Count)
                {
                    var localMessage = localConclusions[localIndex++];
                    var replacementIndex = entry.Messages.IndexOf(localMessage);
                    if (replacementIndex >= 0)
                    {
                        entry.Messages[replacementIndex] = conclusion;
                    }
                }
                else
                {
                    InsertMessageInChronologicalOrder(entry.Messages, conclusion);
                }
            }
            entry.TotalCount = Math.Max(entry.TotalCount, entry.Messages.Count(IsRealHistoryMessage));
            if (shouldFollow)
            {
                ScrollMessagesToEnd();
            }
            WritePerformanceLog("terminal-conclusions-synchronized", $"runId={LogText(runId)} count={conclusions.Count}");
        }
        catch (Exception ex)
        {
            WritePerformanceLog(
                "terminal-conclusion-sync-error",
                $"runId={LogText(runId)} type={LogText(ex.GetType().Name)} message={LogText(ex.Message)}");
        }
    }

    private static void InsertMessageInChronologicalOrder(ObservableCollection<MessageDto> messages, MessageDto message)
    {
        var messageTime = MessageCreatedAt(message);
        var index = 0;
        while (index < messages.Count)
        {
            var existing = messages[index];
            var timeComparison = existing.HistorySequence.HasValue && message.HistorySequence.HasValue
                ? existing.HistorySequence.Value.CompareTo(message.HistorySequence.Value)
                : MessageCreatedAt(existing).CompareTo(messageTime);
            if (timeComparison > 0
                || (timeComparison == 0 && string.Compare(existing.Id, message.Id, StringComparison.Ordinal) > 0))
            {
                break;
            }
            index++;
        }
        messages.Insert(index, message);
    }

    private void AppendMessage(MessageDto message, bool scrollToEnd)
    {
        if (message.Id.StartsWith("local-", StringComparison.Ordinal) && message.RunId is not null
            && _eventTimesByRun.TryGetValue(message.RunId, out var eventTime))
        {
            _eventTimesByMessage.TryAdd(message.Id, eventTime);
            message = message with { CreatedAt = _eventTimesByMessage[message.Id] };
        }
        var messages = MessagesForChat(message.ChatId);
        if (messages is null) return;
        InsertMessageInChronologicalOrder(messages, message);
        if (scrollToEnd && _selectedChat?.Id == message.ChatId && IsMessagesScrolledNearEnd())
        {
            ScrollMessagesToEnd();
        }
    }

    private ObservableCollection<MessageDto>? MessagesForChat(string chatId)
    {
        if (_selectedChat?.Id == chatId) return _messages;
        var projectId = ProjectIdForChat(chatId);
        return projectId is not null
            && _chatHistoryCache.TryGetValue(ChatHistoryCacheKey(projectId, chatId), out var entry)
            ? entry.Messages : null;
    }

    private void AppendMessageForChat(string projectId, string chatId, MessageDto message, bool scrollToEnd)
    {
        if (string.Equals(_selectedProject?.Id, projectId, StringComparison.Ordinal)
            && string.Equals(_selectedChat?.Id, chatId, StringComparison.Ordinal))
        {
            if (_messages.Any(item => string.Equals(item.Id, message.Id, StringComparison.Ordinal)))
            {
                return;
            }
            AppendMessage(message, scrollToEnd);
            return;
        }
        if (_chatHistoryCache.TryGetValue(ChatHistoryCacheKey(projectId, chatId), out var entry))
        {
            if (entry.Messages.Any(item => string.Equals(item.Id, message.Id, StringComparison.Ordinal)))
            {
                return;
            }
            InsertMessageInChronologicalOrder(entry.Messages, message);
            entry.TotalCount = Math.Max(entry.TotalCount, entry.Messages.Count(IsRealHistoryMessage));
        }
    }

    private void ReplaceMessageById(string chatId, string messageId, MessageDto replacement)
    {
        if (_selectedChat?.Id != chatId)
        {
            return;
        }
        for (var index = 0; index < _messages.Count; index++)
        {
            if (_messages[index].Id == messageId)
            {
                _messages[index] = replacement;
                return;
            }
        }
    }

    private void RemoveMessageById(string chatId, string messageId)
    {
        if (_selectedChat?.Id != chatId)
        {
            return;
        }
        var message = _messages.FirstOrDefault(item => item.Id == messageId);
        if (message is not null)
        {
            _messages.Remove(message);
        }
    }

    private void InsertMessageInChronologicalOrder(MessageDto message)
    {
        if (!IsChronologicalMessage(message))
        {
            _messages.Add(message);
            return;
        }

        var messageCreatedAt = MessageCreatedAt(message);
        var insertIndex = _messages.Count;
        for (var index = 0; index < _messages.Count; index++)
        {
            var current = _messages[index];
            if (!IsChronologicalMessage(current))
            {
                continue;
            }
            var currentCreatedAt = MessageCreatedAt(current);
            if (currentCreatedAt > messageCreatedAt ||
                (currentCreatedAt == messageCreatedAt && string.CompareOrdinal(current.Id, message.Id) > 0))
            {
                insertIndex = index;
                break;
            }
        }
        _messages.Insert(insertIndex, message);
    }

    private static bool IsChronologicalMessage(MessageDto message)
    {
        return !message.Role.Equals("spacer", StringComparison.OrdinalIgnoreCase)
            && !message.Role.Equals("activity", StringComparison.OrdinalIgnoreCase);
    }

    private void AddRunProgress(string content, string? category = null)
    {
        if (!IsDisplayableProgress(content))
        {
            return;
        }
        var entry = new RunProgressEntry(DateTimeOffset.Now, content, category);
        _runProgress.Clear();
        _runProgress.Add(entry);
    }

    private void AddInlineProgressMessage(string chatId, string runId, string method, string content, string details)
    {
        var messages = MessagesForChat(chatId);
        if (string.IsNullOrWhiteSpace(content) || messages is null)
        {
            return;
        }
        var shouldFollow = _selectedChat?.Id == chatId && IsMessagesScrolledNearEnd();
        var detailLine = InlineProgressDetailLine(method, content, details);
        if (IsLowLevelDeltaProgress(method, content))
        {
            for (var i = messages.Count - 1; i >= 0; i--)
            {
                var message = messages[i];
                if (!message.Role.Equals("status", StringComparison.OrdinalIgnoreCase))
                {
                    break;
                }
                if (message.RunId == runId)
                {
                    messages[i] = message with
                    {
                        ActivityDetails = AppendActivityDetail(message.ActivityDetails, detailLine)
                    };
                    if (shouldFollow)
                    {
                        ScrollMessagesToEnd();
                    }
                    return;
                }
            }
        }
        AppendMessage(new MessageDto(
            $"local-progress-{Guid.NewGuid():N}",
            chatId,
            "status",
            content,
            runId,
            DateTimeOffset.UtcNow.ToString("O"),
            "status",
            ActivityDetails: detailLine),
            scrollToEnd: shouldFollow);
    }

    private void QueueReasoningProgress(string chatId, string runId, string method, string delta)
    {
        if (string.IsNullOrEmpty(delta))
        {
            return;
        }
        if (!_reasoningProgressByRun.TryGetValue(runId, out var state))
        {
            state = new ReasoningProgressState(runId, chatId);
            _reasoningProgressByRun[runId] = state;
        }
        state.Method = method;
        if (state.CreatedAt is null && _eventTimesByRun.TryGetValue(runId, out var eventTime))
            state.CreatedAt = eventTime;
        state.Pending.Append(delta);
        if (!_reasoningProgressTimer.IsEnabled)
        {
            _reasoningProgressTimer.Start();
        }
    }

    private void ReasoningProgressTimer_Tick(object? sender, EventArgs e)
    {
        using var phase = EnterUiPhase("ReasoningProgressTimer");
        foreach (var state in _reasoningProgressByRun.Values.ToList())
        {
            FlushReasoningProgressState(state);
        }
    }

    private void FlushReasoningProgress(string runId, bool remove = false)
    {
        if (_reasoningProgressByRun.TryGetValue(runId, out var state))
        {
            FlushReasoningProgressState(state);
            if (remove)
            {
                _reasoningProgressByRun.Remove(runId);
            }
        }
        if (_reasoningProgressByRun.Count == 0)
        {
            _reasoningProgressTimer.Stop();
        }
    }

    private void FlushReasoningProgressState(ReasoningProgressState state)
    {
        if (state.Pending.Length == 0)
        {
            return;
        }
        state.Displayed.Append(state.Pending);
        state.Pending.Clear();
        if (state.Displayed.Length > ReasoningProgressDisplayLimit)
        {
            state.Displayed.Remove(0, state.Displayed.Length - ReasoningProgressDisplayLimit);
        }
        WritePerformanceLog(
            "stream-reasoning-batch",
            $"runId={LogText(state.RunId)} chars={state.Displayed.Length}");
        UpsertReasoningProgressMessage(state);
    }

    private void UpsertReasoningProgressMessage(ReasoningProgressState state)
    {
        var messages = MessagesForChat(state.ChatId);
        if (messages is null)
        {
            return;
        }
        var shouldFollow = _selectedChat?.Id == state.ChatId && IsMessagesScrolledNearEnd();
        var detail = state.Displayed.ToString();
        for (var i = messages.Count - 1; i >= 0; i--)
        {
            var message = messages[i];
            if (message.Id == state.MessageId)
            {
                messages[i] = message with
                {
                    Content = string.IsNullOrWhiteSpace(state.Method) ? "思考中" : state.Method,
                    ActivityDetails = detail
                };
                if (shouldFollow)
                {
                    ScrollMessagesToEnd();
                }
                return;
            }
        }
        if (state.CreatedAt is not null) _eventTimesByMessage.TryAdd(state.MessageId, state.CreatedAt);
        AppendMessage(
            new MessageDto(
                state.MessageId,
                state.ChatId,
                "status",
                string.IsNullOrWhiteSpace(state.Method) ? "思考中" : state.Method,
                state.RunId,
                DateTimeOffset.UtcNow.ToString("O"),
                "status",
                ActivityDetails: detail),
            scrollToEnd: shouldFollow);
    }

    private static bool IsReasoningDeltaProgress(string method)
    {
        return method.StartsWith("item/reasoning/", StringComparison.OrdinalIgnoreCase)
            && method.Contains("delta", StringComparison.OrdinalIgnoreCase);
    }

    private static string ExtractReasoningDelta(string details, string fallback)
    {
        if (!string.IsNullOrWhiteSpace(details))
        {
            try
            {
                using var document = JsonDocument.Parse(details);
                if (document.RootElement.ValueKind == JsonValueKind.Object
                    && document.RootElement.TryGetProperty("delta", out var delta)
                    && delta.ValueKind == JsonValueKind.String)
                {
                    return delta.GetString() ?? "";
                }
            }
            catch (JsonException)
            {
                // Legacy daemons may send the delta as plain text.
            }
            return details;
        }
        return fallback;
    }

    private static string InlineProgressDetailLine(string method, string content, string details)
    {
        var timestamp = DateTimeOffset.Now.ToString("HH:mm:ss", CultureInfo.CurrentCulture);
        var header = string.IsNullOrWhiteSpace(method)
            ? $"{timestamp} {content.Trim()}"
            : $"{timestamp} [{method.Trim()}] {content.Trim()}";
        return string.IsNullOrWhiteSpace(details)
            ? header
            : header + Environment.NewLine + details.TrimEnd();
    }

    private static string AppendActivityDetail(string? current, string next)
    {
        if (string.IsNullOrWhiteSpace(current))
        {
            return next;
        }
        return current + Environment.NewLine + next;
    }

    private bool HasRealAssistantContent(string messageId)
    {
        var message = _chatHistoryCache.Values.SelectMany(entry => entry.Messages)
            .Concat(_messages).FirstOrDefault(item => item.Id == messageId);
        if (message is null)
        {
            return false;
        }
        var content = message.Content.Trim();
        return content.Length > 0 && message.Kind != "waiting";
    }

    private void RemoveAssistantPlaceholder(string messageId)
    {
        foreach (var messages in _chatHistoryCache.Values.Select(entry => entry.Messages).Append(_messages).Distinct())
        {
            var message = messages.FirstOrDefault(item => item.Id == messageId && item.Kind == "waiting");
            if (message is not null) messages.Remove(message);
        }
    }

    private static bool ShouldShowInlineProgress(string method, string content)
    {
        if (method.Equals("app_server/reconnecting", StringComparison.Ordinal))
        {
            return false;
        }
        if (IsInternalStateProgress(content))
        {
            return false;
        }
        if (IsLowLevelDeltaProgress(method, content)
            && !method.Equals("exec_command_output_delta", StringComparison.Ordinal))
        {
            return false;
        }
        if (IsAssistantMessageBoundaryProgress(method))
        {
            return false;
        }
        return method.StartsWith("item/", StringComparison.Ordinal)
            || method.StartsWith("exec_command_", StringComparison.Ordinal)
            || method.StartsWith("mcp_tool_call_", StringComparison.Ordinal)
            || method.StartsWith("apply_patch_", StringComparison.Ordinal)
            || method == "thread/settings/applied";
    }

    private static bool IsCodexLiteDynamicToolProgress(string method) =>
        method.StartsWith("item/tool/call/codex_lite_", StringComparison.Ordinal);

    private async Task RefreshCodexLiteDynamicToolProjectionAsync(string projectId, string chatId, string method)
    {
        try
        {
            if (FindProjectItem(projectId) is { } projectItem)
            {
                await LoadProjectChatsAsync(projectItem, chatId);
            }

            var changesAutomation = method.Equals("item/tool/call/codex_lite_create_automation", StringComparison.Ordinal)
                || method.Equals("item/tool/call/codex_lite_update_automation", StringComparison.Ordinal)
                || method.Equals("item/tool/call/codex_lite_delete_automation", StringComparison.Ordinal);
            if (changesAutomation && _selectedProject?.Id == projectId && _selectedChat?.Id == chatId)
            {
                await RefreshAutomationsAsync();
            }
        }
        catch (Exception ex)
        {
            WritePerformanceLog(
                "dynamic-tool-projection-refresh-error",
                $"projectId={LogText(projectId)} chatId={LogText(chatId)} method={LogText(method)} type={LogText(ex.GetType().Name)} message={LogText(ex.Message)}");
        }
    }

    private static bool IsAssistantMessageBoundaryProgress(string method)
    {
        return method.StartsWith("item/agentMessage", StringComparison.Ordinal)
            && !method.Equals("item/agentMessage/delta", StringComparison.Ordinal);
    }

    private static string? ProgressCategory(string method, string content)
    {
        if (method.Equals("app_server/reconnecting", StringComparison.Ordinal))
        {
            return "app-server-reconnecting";
        }
        if (IsInternalStateProgress(content))
        {
            return "internal-state";
        }
        var normalized = string.IsNullOrWhiteSpace(method) ? content.Trim() : method.Trim();
        if (normalized.StartsWith("item/", StringComparison.Ordinal))
        {
            var parts = normalized.Split('/');
            return parts.Length >= 3 ? $"item/{parts[1]}" : "item";
        }
        if (normalized.StartsWith("exec_command_", StringComparison.Ordinal))
        {
            return "exec-command";
        }
        if (normalized.StartsWith("mcp_tool_call_", StringComparison.Ordinal))
        {
            return "mcp-tool-call";
        }
        if (normalized.StartsWith("apply_patch_", StringComparison.Ordinal))
        {
            return "apply-patch";
        }
        return normalized.Length > 0 ? normalized : null;
    }

    private static bool IsLowLevelDeltaProgress(string method, string content)
    {
        var normalizedMethod = method.Trim();
        var normalizedContent = content.Trim();
        return normalizedMethod.Contains("outputDelta", StringComparison.OrdinalIgnoreCase)
            || normalizedMethod.Contains("delta", StringComparison.OrdinalIgnoreCase)
            || normalizedContent.Contains("outputDelta", StringComparison.OrdinalIgnoreCase)
            || normalizedContent.Contains("/delta", StringComparison.OrdinalIgnoreCase);
    }

    private static bool IsDisplayableProgress(string content)
    {
        if (string.IsNullOrWhiteSpace(content))
        {
            return false;
        }

        var normalized = content.Trim();
        return !normalized.Equals("inProgress", StringComparison.OrdinalIgnoreCase)
            && !normalized.Equals("completed", StringComparison.OrdinalIgnoreCase)
            && !normalized.Equals("agentMessage", StringComparison.OrdinalIgnoreCase);
    }

    private static bool IsInternalStateProgress(string content)
    {
        var normalized = content.Trim();
        return normalized.Equals("userMessage", StringComparison.OrdinalIgnoreCase)
            || normalized.Equals("assistantMessage", StringComparison.OrdinalIgnoreCase)
            || normalized.Equals("systemMessage", StringComparison.OrdinalIgnoreCase)
            || normalized.Equals("toolMessage", StringComparison.OrdinalIgnoreCase);
    }

    private static string MessageKindForAssistantMessageId(string messageId)
    {
        return messageId.StartsWith("local-assistant-progress-", StringComparison.Ordinal)
            ? "work"
            : "conclusion";
    }

    private static string? MessageKindForPhase(string phase)
    {
        return phase switch
        {
            "commentary" => "work",
            "final_answer" => "conclusion",
            _ => null
        };
    }

    private static string NewAssistantMessageIdForPhase(string phase)
    {
        var category = phase == "commentary" ? "progress" : "final";
        return $"local-assistant-{category}-{Guid.NewGuid():N}";
    }

    private void AppendOrUpdateAssistantMessage(string chatId, string messageId, string runId, string delta, string? messageKind = null)
    {
        if (string.IsNullOrEmpty(delta))
        {
            return;
        }
        QueueAssistantMessageDelta(chatId, messageId, runId, delta, messageKind);
    }

    private void QueueAssistantMessageDelta(string chatId, string messageId, string runId, string delta, string? messageKind)
    {
        if (_eventTimesByRun.TryGetValue(runId, out var eventTime))
            _eventTimesByMessage.TryAdd(messageId, eventTime);
        if (!_streamingText.TryGetValue(messageId, out var state))
        {
            state = new StreamingTextState(runId, chatId);
            _streamingText[messageId] = state;
        }
        if (!string.IsNullOrWhiteSpace(messageKind))
        {
            state.MessageKind = messageKind;
        }
        state.Pending.Append(delta);
        if (!_streamingTextTimer.IsEnabled)
        {
            _streamingTextTimer.Start();
        }
    }

    private void StreamingTextTimer_Tick(object? sender, EventArgs e)
    {
        using var phase = EnterUiPhase("StreamingTextTimer");
        foreach (var entry in _streamingText.ToList())
        {
            var messageId = entry.Key;
            var state = entry.Value;
            if (state.Pending.Length == 0)
            {
                _streamingText.Remove(messageId);
                continue;
            }

            var count = state.Pending.Length;
            var next = state.Pending.ToString(0, count);
            state.Pending.Remove(0, count);
            AppendAssistantMessageTextNow(state.ChatId, messageId, state.RunId, next, state.MessageKind);
            if (state.Pending.Length == 0)
            {
                _streamingText.Remove(messageId);
            }
        }

        if (_streamingText.Count == 0)
        {
            _streamingTextTimer.Stop();
        }
    }

    private void FlushAssistantMessageText(string messageId)
    {
        if (!_streamingText.TryGetValue(messageId, out var state))
        {
            return;
        }
        if (state.Pending.Length > 0)
        {
            var text = state.Pending.ToString();
            state.Pending.Clear();
            AppendAssistantMessageTextNow(state.ChatId, messageId, state.RunId, text, state.MessageKind);
        }
        _streamingText.Remove(messageId);
        if (_streamingText.Count == 0)
        {
            _streamingTextTimer.Stop();
        }
    }

    private void AppendAssistantMessageTextNow(string chatId, string messageId, string runId, string text, string? messageKind)
    {
        using var phase = EnterUiPhase("AppendAssistantMessageText");
        var messages = MessagesForChat(chatId);
        if (messages is null)
        {
            return;
        }
        var shouldFollow = _selectedChat?.Id == chatId && IsMessagesScrolledNearEnd();
        var index = -1;
        for (var i = 0; i < messages.Count; i++)
        {
            if (messages[i].Id == messageId)
            {
                index = i;
                break;
            }
        }
        if (index < 0)
        {
            FlushReasoningProgress(runId, remove: true);
            AppendMessage(new MessageDto(
                messageId,
                chatId,
                "assistant",
                text,
                runId,
                DateTimeOffset.UtcNow.ToString("O"),
                messageKind ?? MessageKindForAssistantMessageId(messageId)),
                scrollToEnd: shouldFollow);
            return;
        }
        var current = messages[index];
        var isPlaceholder = current.Kind == "waiting";
        if (isPlaceholder)
        {
            FlushReasoningProgress(runId, remove: true);
            // Flushing pending reasoning can insert a row before the placeholder.
            index = messages.IndexOf(current);
        }
        var content = isPlaceholder ? text : current.Content + text;
        messages[index] = current with
        {
            Content = content,
            Kind = isPlaceholder ? messageKind ?? MessageKindForAssistantMessageId(messageId) : current.Kind,
            CreatedAt = isPlaceholder && _eventTimesByMessage.TryGetValue(messageId, out var eventTime) ? eventTime : current.CreatedAt
        };
        if (shouldFollow)
        {
            ScrollMessagesToEndThrottled();
        }
    }

    private void ReplaceMessageContentIfWaiting(string chatId, string messageId, string content)
    {
        if (_selectedChat?.Id != chatId)
        {
            return;
        }
        var shouldFollow = IsMessagesScrolledNearEnd();
        for (var i = 0; i < _messages.Count; i++)
        {
            if (_messages[i].Id == messageId && _messages[i].Kind == "waiting")
            {
                _messages[i] = _messages[i] with { Content = content, Kind = MessageKindForAssistantMessageId(messageId) };
                if (shouldFollow)
                {
                    ScrollMessagesToEnd();
                }
                return;
            }
        }
    }

    private void MarkAssistantMessageCompleted(string chatId, string messageId)
    {
        if (_selectedChat?.Id != chatId)
        {
            return;
        }
        for (var i = 0; i < _messages.Count; i++)
        {
            if (_messages[i].Id == messageId)
            {
                // Completion is not a new message. Keep its authoritative
                // event timestamp, including fractional seconds.
                return;
            }
        }
    }

    private void MarkAssistantMessageWaiting(string chatId, string messageId, string runId)
    {
        if (_selectedChat?.Id != chatId)
        {
            return;
        }
        for (var i = 0; i < _messages.Count; i++)
        {
            if (_messages[i].Id == messageId)
            {
                _messages[i] = _messages[i] with { Content = WaitingForResponseText, RunId = runId, Kind = "waiting" };
                if (IsMessagesScrolledNearEnd())
                {
                    ScrollMessagesToEnd();
                }
                return;
            }
        }

        AppendMessage(new MessageDto(
            messageId,
            chatId,
            "assistant",
            WaitingForResponseText,
            runId,
            DateTimeOffset.UtcNow.ToString("O"),
            "waiting"),
            scrollToEnd: IsMessagesScrolledNearEnd());
    }

    private static string ExtractSseText(string data)
    {
        try
        {
            using var document = JsonDocument.Parse(data);
            var root = document.RootElement;
            if (root.TryGetProperty("text", out var text) && text.ValueKind == JsonValueKind.String)
            {
                return text.GetString() ?? "";
            }
            if (root.TryGetProperty("message", out var message) && message.ValueKind == JsonValueKind.String)
            {
                return message.GetString() ?? "";
            }
            if (root.TryGetProperty("summary", out var summary) && summary.ValueKind == JsonValueKind.String)
            {
                return summary.GetString() ?? "";
            }
            if (root.TryGetProperty("method", out var method) && method.ValueKind == JsonValueKind.String)
            {
                return method.GetString() ?? "";
            }
        }
        catch
        {
        }
        return "";
    }

    private static string ExtractSseString(string data, string propertyName)
    {
        try
        {
            using var document = JsonDocument.Parse(data);
            var root = document.RootElement;
            if (root.TryGetProperty(propertyName, out var value) && value.ValueKind == JsonValueKind.String)
            {
                return value.GetString() ?? "";
            }
        }
        catch
        {
        }
        return "";
    }

    private static string ApprovalPromptText(PendingApprovalDto approval)
    {
        var details = new List<string>();
        if (!string.IsNullOrWhiteSpace(approval.Reason))
        {
            details.Add($"理由: {approval.Reason}");
        }
        if (!string.IsNullOrWhiteSpace(approval.Command))
        {
            details.Add($"コマンド:\n{approval.Command}");
        }
        if (!string.IsNullOrWhiteSpace(approval.Cwd))
        {
            details.Add($"作業場所: {approval.Cwd}");
        }
        if (CanDecideApproval(approval, "acceptAlways"))
        {
            details.Add($"常に許可で保存する範囲:\n{string.Join("\n", approval.SavePatterns!)}");
        }
        var operation = approval.Method == "item/fileChange/requestApproval" ? "ファイル変更" : "コマンド実行";
        return operation + (details.Count == 0 ? "" : "\n" + string.Join("\n", details));
    }

    private async void Cancel_Click(object sender, RoutedEventArgs e)
    {
        var activeRun = SelectedActiveRun();
        var runId = activeRun?.RunId;
        var chatId = activeRun?.ChatId;
        CancelButton.IsEnabled = false;
        StatusText.Text = runId is null ? "キャンセル要求中 | 開始待ち" : "キャンセル要求中";
        if (chatId is not null)
        {
            _cancellingRunChatIds.Add(chatId);
            UpdateCommandButtonState();
        }
        try
        {
            if (runId is not null)
            {
                using var timeout = new CancellationTokenSource(TimeSpan.FromSeconds(20));
                await _client.CancelRunAsync(runId, timeout.Token);
                activeRun?.Cancellation.Cancel();
            }
        }
        catch (Exception ex)
        {
            StatusText.Text = $"cancel warning | {ShortError(ex)}";
        }
        finally
        {
            if (chatId is not null)
            {
                _cancellingRunChatIds.Remove(chatId);
            }
            UpdateCommandButtonState();
        }
    }

    private async void FilesRoot_Click(object sender, RoutedEventArgs e) => await RefreshFilesAsync("");

    private async void FilesUp_Click(object sender, RoutedEventArgs e)
    {
        if (_currentDirectoryPath.Length == 0)
        {
            return;
        }
        var parent = Path.GetDirectoryName(_currentDirectoryPath.Replace('/', Path.DirectorySeparatorChar))?.Replace('\\', '/') ?? "";
        await RefreshFilesAsync(parent == "." ? "" : parent);
    }

    private async void FilesTreeItem_Expanded(object sender, RoutedEventArgs e)
    {
        if (e.OriginalSource is not TreeViewItem { DataContext: FileTreeItem item } ||
            item.IsPlaceholder ||
            _selectedProject is not ProjectDto project)
        {
            return;
        }

        await EnsureFileTreeItemLoadedAsync(project, item);
    }

    private async void FilesTree_SelectedItemChanged(object sender, RoutedPropertyChangedEventArgs<object> e)
    {
        if (_selectedProject is not ProjectDto project || _fileTreeProjectId != project.Id ||
            e.NewValue is not FileTreeItem item || item.IsPlaceholder)
        {
            return;
        }

        if (item.IsDirectory)
        {
            ResetFileSelection(item.Path);
            return;
        }

        var generation = _fileTreeGeneration;
        var slash = item.Path.LastIndexOf('/');
        _currentDirectoryPath = slash < 0 ? "" : item.Path[..slash];
        _currentFilePath = item.Path;
        FilePathText.Text = item.Path;
        UpdateCommandButtonState();
        ClearFilePreview();
        try
        {
            if (item.ViewerKind == "markdown")
            {
                SetFileWrapControl(enabled: false, isChecked: true);
                var content = await _client.ReadFileAsync(project.Id, item.Path);
                if (!IsCurrentSelection()) return;
                _currentFilePreviewRevision = content?.Revision ?? "";
                FileMarkdownPreview.Markdown = content?.Content ?? "";
                FileMarkdownPreview.Visibility = Visibility.Visible;
            }
            else if (item.ViewerKind == "csv")
            {
                var content = await _client.ReadFileAsync(project.Id, item.Path);
                if (!IsCurrentSelection()) return;
                ShowCsvPreview(content?.Content ?? "");
            }
            else if (item.ViewerKind == "text")
            {
                SetFileWrapControl(enabled: true, isChecked: _wrapFileText);
                var content = await _client.ReadFileAsync(project.Id, item.Path);
                if (!IsCurrentSelection()) return;
                FileContentBox.Text = content?.Content ?? "";
                FileContentBox.Visibility = Visibility.Visible;
            }
            else if (IsImageViewerKind(item.ViewerKind))
            {
                SetFileWrapControl(enabled: false, isChecked: false);
                var imageContent = await _client.ReadImageAsync(project.Id, item.Path);
                if (!IsCurrentSelection()) return;
                FileImagePreview.Source = LoadImageSource(imageContent)
                    ?? throw new InvalidOperationException("画像をプレビューできませんでした。");
                FileImagePanel.Visibility = Visibility.Visible;
            }
            else
            {
                SetFileWrapControl(enabled: false, isChecked: false);
                FileContentBox.Text = PreviewUnavailableText(item.ViewerKind);
                FileContentBox.Visibility = Visibility.Visible;
            }
        }
        catch (Exception ex)
        {
            if (IsCurrentSelection())
            {
                FileContentBox.Text = ShortError(ex);
                FileContentBox.Visibility = Visibility.Visible;
                StatusText.Text = $"file preview error | {ShortError(ex)}";
            }
        }

        bool IsCurrentSelection() => IsCurrentFileTree(project.Id, generation) && _currentFilePath == item.Path &&
            ReferenceEquals(FilesTree.SelectedItem, item);
    }

    private void ShowCsvPreview(string content)
    {
        const int maxRows = 200;
        const int maxColumns = 40;
        using var parser = new Microsoft.VisualBasic.FileIO.TextFieldParser(new StringReader(content))
        {
            HasFieldsEnclosedInQuotes = true,
            TrimWhiteSpace = false,
        };
        parser.SetDelimiters(",");
        var rows = new List<string[]>();
        var columns = 0;
        var truncated = false;
        while (rows.Count < maxRows && !parser.EndOfData)
        {
            var fields = parser.ReadFields() ?? [];
            truncated |= fields.Length > maxColumns;
            rows.Add(fields.Take(maxColumns).ToArray());
            columns = Math.Max(columns, Math.Min(fields.Length, maxColumns));
        }
        truncated |= !parser.EndOfData;
        FileCsvGrid.Columns.Clear();
        for (var col = 0; col < columns; col++)
            FileCsvGrid.Columns.Add(new DataGridTextColumn { Header = (col + 1).ToString(),
                Binding = new System.Windows.Data.Binding($"[{col}]"), MaxWidth = 420 });
        FileCsvGrid.ItemsSource = rows.Select(row => Enumerable.Range(0, columns)
            .Select(col => col < row.Length ? row[col] : "").ToArray()).ToArray();
        FileCsvStatus.Text = rows.Count == 0 ? "CSVにデータがありません。"
            : truncated ? "先頭200行・40列までを表示しています。" : $"{rows.Count} 行 × {columns} 列";
        FileCsvPanel.Visibility = Visibility.Visible;
    }

    private void FilesTree_PreviewKeyDown(object sender, System.Windows.Input.KeyEventArgs e)
    {
        if (Keyboard.Modifiers != ModifierKeys.Control)
        {
            return;
        }

        if (e.Key == Key.C)
        {
            e.Handled = true;
            CopySelectedFileTreeItemToClipboard();
        }
        else if (e.Key == Key.V)
        {
            e.Handled = true;
            _ = PasteFileDropListIntoFileBrowserAsync();
        }
    }

    private void FilesCopy_Click(object sender, RoutedEventArgs e) => CopySelectedFileTreeItemToClipboard();

    private void FilesPaste_Click(object sender, RoutedEventArgs e) => _ = PasteFileDropListIntoFileBrowserAsync();

    private void FileTreeItem_PreviewMouseRightButtonDown(object sender, MouseButtonEventArgs e)
    {
        if (sender is FrameworkElement element &&
            element.DataContext is FileTreeItem { IsPlaceholder: false } &&
            FindVisualAncestor<TreeViewItem>(element) is TreeViewItem treeItem)
        {
            treeItem.IsSelected = true;
            treeItem.Focus();
        }
    }

    private void CopyFileNameMenu_Click(object sender, RoutedEventArgs e)
    {
        if (GetFileTreeItemFromMenu(sender) is not FileTreeItem item)
        {
            return;
        }

        CopyFileTreeTextToClipboard(item.Name, $"file name copied | {item.Name}");
    }

    private void CopyFilePathMenu_Click(object sender, RoutedEventArgs e)
    {
        if (_selectedProject is not ProjectDto project ||
            GetFileTreeItemFromMenu(sender) is not FileTreeItem item)
        {
            return;
        }

        var path = JoinWslPath(project.Path, item.Path);
        CopyFileTreeTextToClipboard(path, $"file path copied | {path}");
    }

    private static FileTreeItem? GetFileTreeItemFromMenu(object sender) =>
        sender is MenuItem { Tag: FileTreeItem { IsPlaceholder: false } item } ? item : null;

    private void CopyFileTreeTextToClipboard(string text, string successStatus)
    {
        try
        {
            System.Windows.Clipboard.SetText(text);
            StatusText.Text = successStatus;
        }
        catch (Exception ex)
        {
            StatusText.Text = $"clipboard error | {ShortError(ex)}";
        }
    }

    private void CopySelectedFileTreeItemToClipboard()
    {
        if (_selectedProject is not ProjectDto project ||
            FilesTree.SelectedItem is not FileTreeItem item ||
            item.IsPlaceholder)
        {
            StatusText.Text = "file copy | select a file or directory";
            return;
        }

        var sourcePath = ToWindowsPath(JoinWslPath(project.Path, item.Path));
        if (!File.Exists(sourcePath) && !Directory.Exists(sourcePath))
        {
            StatusText.Text = $"file copy error | not found | {item.Path}";
            return;
        }

        try
        {
            var paths = new System.Collections.Specialized.StringCollection { sourcePath };
            System.Windows.Clipboard.SetFileDropList(paths);
            StatusText.Text = $"file copied | {item.Path}";
        }
        catch (Exception ex)
        {
            StatusText.Text = $"file copy error | {ShortError(ex)}";
        }
    }

    private async Task PasteFileDropListIntoFileBrowserAsync()
    {
        if (_selectedProject is not ProjectDto project)
        {
            return;
        }

        try
        {
            if (!System.Windows.Clipboard.ContainsFileDropList())
            {
                StatusText.Text = "file paste | Explorerでファイルまたはフォルダーをコピーしてください";
                return;
            }

            var sourcePaths = System.Windows.Clipboard.GetFileDropList().Cast<string>().ToArray();
            if (sourcePaths.Length == 0)
            {
                return;
            }

            var targetRelativePath = FilePasteTargetRelativePath();
            var projectDirectory = ToWindowsPath(project.Path);
            var targetDirectory = ToWindowsPath(JoinWslPath(project.Path, targetRelativePath));
            if (!Directory.Exists(targetDirectory) || !IsWindowsPathWithinDirectory(targetDirectory, projectDirectory))
            {
                StatusText.Text = $"file paste error | invalid destination | {targetRelativePath}";
                return;
            }

            var copies = new List<(string Source, string Destination)>();
            foreach (var sourcePath in sourcePaths)
            {
                if (!File.Exists(sourcePath) && !Directory.Exists(sourcePath))
                {
                    StatusText.Text = $"file paste error | source not found | {sourcePath}";
                    return;
                }

                var sourceName = Path.GetFileName(sourcePath.TrimEnd(Path.DirectorySeparatorChar, Path.AltDirectorySeparatorChar));
                if (string.IsNullOrWhiteSpace(sourceName))
                {
                    StatusText.Text = $"file paste error | unsupported source | {sourcePath}";
                    return;
                }

                var destinationPath = Path.Combine(targetDirectory, sourceName);
                if (File.Exists(destinationPath) || Directory.Exists(destinationPath) ||
                    copies.Any(copy => copy.Destination.Equals(destinationPath, StringComparison.OrdinalIgnoreCase)))
                {
                    StatusText.Text = $"file paste stopped | already exists | {sourceName}";
                    return;
                }
                if (Directory.Exists(sourcePath) && IsWindowsPathWithinDirectory(destinationPath, sourcePath))
                {
                    StatusText.Text = $"file paste stopped | destination is inside source | {sourceName}";
                    return;
                }
                copies.Add((sourcePath, destinationPath));
            }

            BeginActivity($"ファイルを貼り付け中... | {targetRelativePath}");
            try
            {
                await Task.Run(() =>
                {
                    foreach (var copy in copies)
                    {
                        if (Directory.Exists(copy.Source))
                        {
                            CopyDirectory(copy.Source, copy.Destination);
                        }
                        else
                        {
                            File.Copy(copy.Source, copy.Destination, overwrite: false);
                        }
                    }
                });
            }
            finally
            {
                EndActivity();
            }

            await RefreshFilesAsync(targetRelativePath);
            StatusText.Text = $"file pasted | {copies.Count} item(s) | {targetRelativePath}";
        }
        catch (Exception ex)
        {
            StatusText.Text = $"file paste error | {ShortError(ex)}";
        }
    }

    private string FilePasteTargetRelativePath()
    {
        if (FilesTree.SelectedItem is not FileTreeItem item || item.IsPlaceholder)
        {
            return _currentDirectoryPath;
        }
        if (item.IsDirectory)
        {
            return item.Path;
        }

        var parent = Path.GetDirectoryName(item.Path.Replace('/', Path.DirectorySeparatorChar))?.Replace('\\', '/');
        return parent is null or "." ? "" : parent;
    }

    private static bool IsWindowsPathWithinDirectory(string candidatePath, string directoryPath)
    {
        var candidateFullPath = Path.TrimEndingDirectorySeparator(Path.GetFullPath(candidatePath));
        var directoryFullPath = Path.TrimEndingDirectorySeparator(Path.GetFullPath(directoryPath));
        return candidateFullPath.Equals(directoryFullPath, StringComparison.OrdinalIgnoreCase) ||
               candidateFullPath.StartsWith(directoryFullPath + Path.DirectorySeparatorChar, StringComparison.OrdinalIgnoreCase);
    }

    private static void CopyDirectory(string sourceDirectory, string destinationDirectory)
    {
        if ((File.GetAttributes(sourceDirectory) & FileAttributes.ReparsePoint) != 0)
        {
            throw new InvalidOperationException($"リンクされたディレクトリは貼り付けできません: {sourceDirectory}");
        }

        Directory.CreateDirectory(destinationDirectory);
        foreach (var filePath in Directory.EnumerateFiles(sourceDirectory))
        {
            File.Copy(filePath, Path.Combine(destinationDirectory, Path.GetFileName(filePath)), overwrite: false);
        }
        foreach (var directoryPath in Directory.EnumerateDirectories(sourceDirectory))
        {
            CopyDirectory(directoryPath, Path.Combine(destinationDirectory, Path.GetFileName(directoryPath)));
        }
    }

    private async void MarkdownViewer_LinkClicked(object sender, MarkdownLinkClickedEventArgs e)
    {
        await OpenMarkdownLinkAsync(sender, e.Target);
    }

    private void MarkdownViewer_ImageClicked(object sender, MarkdownImageClickedEventArgs e)
    {
        ShowExpandedImage(e.Source, e.Title);
    }

    private async void AttachmentImage_Loaded(object sender, RoutedEventArgs e)
    {
        if (sender is not System.Windows.Controls.Image { DataContext: MessageAttachmentDto attachment } image || image.Parent is not Grid container)
            return;
        var status = container.Children.OfType<TextBlock>().FirstOrDefault();
        image.Source = null;
        image.Tag = null;
        if (status is not null)
        {
            status.Text = "画像を読み込み中…";
            status.Visibility = Visibility.Visible;
        }
        try
        {
            var path = AttachmentImagePath.Resolve(attachment, AttachmentDirectory(), _wslDistroName);
            var source = await Task.Run(() => ReadAttachmentImage(path, 480));
            if (!image.IsLoaded || !ReferenceEquals(image.DataContext, attachment)) return;
            image.Source = source;
            image.Tag = path;
            if (status is not null) status.Visibility = Visibility.Collapsed;
        }
        catch (Exception ex)
        {
            if (!image.IsLoaded || !ReferenceEquals(image.DataContext, attachment)) return;
            if (status is not null) status.Text = "画像を表示できません（元のファイルを確認してください）";
            WritePerformanceLog("attachment-thumbnail-error", $"type={LogText(ex.GetType().Name)} message={LogText(ex.Message)}");
        }
    }

    private void AttachmentImage_DataContextChanged(object sender, DependencyPropertyChangedEventArgs e)
    {
        if (sender is System.Windows.Controls.Image { IsLoaded: true } image)
            AttachmentImage_Loaded(image, new RoutedEventArgs());
    }

    private async void AttachmentImage_MouseLeftButtonUp(object sender, MouseButtonEventArgs e)
    {
        if (sender is not System.Windows.Controls.Image { Tag: string path } image || image.Source is null) return;
        e.Handled = true;
        try
        {
            var source = await Task.Run(() => ReadAttachmentImage(path, 1920));
            ShowExpandedImage(source, (image.DataContext as MessageAttachmentDto)?.Name ?? "画像");
        }
        catch (Exception ex)
        {
            StatusText.Text = $"画像を開けません: {ShortError(ex)}";
            WritePerformanceLog("attachment-expand-error", $"type={LogText(ex.GetType().Name)} message={LogText(ex.Message)}");
        }
    }

    private static BitmapImage ReadAttachmentImage(string path, int decodeWidth)
    {
        using var stream = File.OpenRead(path);
        var image = new BitmapImage();
        image.BeginInit();
        image.CacheOption = BitmapCacheOption.OnLoad;
        image.DecodePixelWidth = decodeWidth;
        image.StreamSource = stream;
        image.EndInit();
        image.Freeze();
        return image;
    }

    private void ShowExpandedImage(ImageSource source, string title)
    {
        var close = new Button { Content = "閉じる", IsCancel = true, HorizontalAlignment = System.Windows.HorizontalAlignment.Right, MinWidth = 80, Margin = new Thickness(8) };
        var panel = new DockPanel();
        DockPanel.SetDock(close, Dock.Bottom);
        panel.Children.Add(close);
        panel.Children.Add(new System.Windows.Controls.Image { Source = source, Stretch = Stretch.Uniform, Margin = new Thickness(8) });
        var dialog = new Window
        {
            Owner = this, Title = string.IsNullOrWhiteSpace(title) ? "画像" : title,
            Width = Math.Min(1100, SystemParameters.WorkArea.Width * 0.9),
            Height = Math.Min(850, SystemParameters.WorkArea.Height * 0.9),
            WindowStartupLocation = WindowStartupLocation.CenterOwner, Content = panel
        };
        close.Click += (_, _) => dialog.Close();
        dialog.ShowDialog();
    }

    private void MarkdownViewer_ImageRequested(object sender, MarkdownImageRequestedEventArgs e)
    {
        var target = e.Target.Trim();
        if (target.StartsWith("data:image/", StringComparison.OrdinalIgnoreCase))
        {
            var separator = target.IndexOf(',');
            if (separator > 0 && target[..separator].EndsWith(";base64", StringComparison.OrdinalIgnoreCase))
            {
                try
                {
                    e.Source = LoadImageSource(Convert.FromBase64String(target[(separator + 1)..]));
                }
                catch (FormatException)
                {
                    // Invalid inline image data is rendered as the normal fallback.
                }
            }
            return;
        }
        if (_selectedProject is not ProjectDto project)
        {
            return;
        }

        if (Uri.TryCreate(target, UriKind.Absolute, out var uri) && uri.IsFile
            && target.StartsWith("file://", StringComparison.OrdinalIgnoreCase) && string.IsNullOrEmpty(uri.Host))
        {
            target = uri.AbsolutePath;
        }

        if (target.Length == 0 || HasUriScheme(target))
        {
            return;
        }

        var localTarget = target;
        if (ReferenceEquals(sender, FileMarkdownPreview) && !IsAbsoluteLocalPath(localTarget))
        {
            var separatorIndex = _currentFilePath.LastIndexOf('/');
            if (separatorIndex >= 0)
            {
                localTarget = $"{_currentFilePath[..separatorIndex]}/{localTarget}";
            }
        }

        if (!TryNormalizeProjectRelativePath(project.Path, localTarget, out var relativePath) ||
            !IsImagePath(relativePath))
        {
            return;
        }

        e.LinkTarget = relativePath;
        e.SourceTask = LoadMarkdownImageAsync(project.Id, relativePath);
    }

    private async Task<ImageSource?> LoadMarkdownImageAsync(string projectId, string relativePath)
    {
        try
        {
            var bytes = await _client.ReadImageAsync(projectId, relativePath);
            return LoadImageSource(bytes);
        }
        catch
        {
            return null;
        }
    }

    private async Task OpenMarkdownLinkAsync(object sender, string target)
    {
        var cleanTarget = target.Trim();
        if (cleanTarget.Length == 0)
        {
            return;
        }

        if (Uri.TryCreate(cleanTarget, UriKind.Absolute, out var uri) && uri.IsFile)
        {
            cleanTarget = FileUriToLocalPath(uri);
        }
        else if (HasUriScheme(cleanTarget))
        {
            StartShell(cleanTarget, "");
            return;
        }

        if (_selectedProject is not ProjectDto project)
        {
            StatusText.Text = "file link ignored | project not selected";
            return;
        }

        if (!TryResolveMarkdownLocalPath(sender, project.Path, cleanTarget, out var resolvedWslPath, out var directWindowsPath))
        {
            StatusText.Text = $"file link invalid | {cleanTarget}";
            return;
        }

        if (directWindowsPath is null && TryGetProjectRelativeWslPath(project.Path, resolvedWslPath, out var relativePath))
        {
            await SelectFileTabPathAsync(project, relativePath);
            return;
        }

        var windowsPath = directWindowsPath ?? ToWindowsPath(resolvedWslPath);
        if (File.Exists(windowsPath))
        {
            OpenExplorer(windowsPath, selectTarget: true);
            return;
        }
        if (Directory.Exists(windowsPath))
        {
            OpenExplorer(windowsPath, selectTarget: false);
            return;
        }
        StatusText.Text = $"file link not found | {cleanTarget}";
    }

    private bool TryResolveMarkdownLocalPath(
        object sender,
        string projectPath,
        string target,
        out string resolvedWslPath,
        out string? directWindowsPath)
    {
        resolvedWslPath = "";
        directWindowsPath = null;
        var localTarget = CleanMarkdownLocalTarget(target);
        if (localTarget.Length == 0)
        {
            return false;
        }

        if (Regex.IsMatch(localTarget, @"^[A-Za-z]:[\\/]", RegexOptions.CultureInvariant) ||
            localTarget.StartsWith("\\\\", StringComparison.Ordinal))
        {
            var converted = WindowsPathToWslPath(localTarget);
            if (!converted.StartsWith("//", StringComparison.Ordinal) && converted.StartsWith("/", StringComparison.Ordinal))
            {
                return TryNormalizeWslPath("/", converted, out resolvedWslPath);
            }
            directWindowsPath = localTarget;
            return true;
        }

        var basePath = projectPath;
        if (ReferenceEquals(sender, FileMarkdownPreview))
        {
            var separatorIndex = _currentFilePath.LastIndexOf('/');
            if (separatorIndex >= 0)
            {
                basePath = JoinWslPath(projectPath, _currentFilePath[..separatorIndex]);
            }
        }
        return TryNormalizeWslPath(basePath, localTarget.Replace('\\', '/'), out resolvedWslPath);
    }

    private static string CleanMarkdownLocalTarget(string target)
    {
        var localTarget = target.Split('#', 2)[0].Trim();
        try
        {
            localTarget = Uri.UnescapeDataString(localTarget);
        }
        catch (UriFormatException)
        {
            return "";
        }
        return Regex.Replace(localTarget, @":\d+(?::\d+)?$", "", RegexOptions.CultureInvariant);
    }

    private static string FileUriToLocalPath(Uri uri)
    {
        if (uri.IsUnc)
        {
            return uri.LocalPath;
        }
        var path = Uri.UnescapeDataString(uri.AbsolutePath);
        return Regex.IsMatch(path, @"^/[A-Za-z]:/", RegexOptions.CultureInvariant)
            ? path[1..].Replace('/', '\\')
            : path;
    }

    private static bool TryNormalizeWslPath(string basePath, string target, out string normalizedPath)
    {
        normalizedPath = "";
        if (!basePath.StartsWith("/", StringComparison.Ordinal))
        {
            return false;
        }
        var combined = target.StartsWith("/", StringComparison.Ordinal)
            ? target
            : $"{basePath.TrimEnd('/')}/{target}";
        var parts = new List<string>();
        foreach (var part in combined.Split('/', StringSplitOptions.RemoveEmptyEntries))
        {
            if (part == ".")
            {
                continue;
            }
            if (part == "..")
            {
                if (parts.Count > 0)
                {
                    parts.RemoveAt(parts.Count - 1);
                }
                continue;
            }
            parts.Add(part);
        }
        normalizedPath = "/" + string.Join('/', parts);
        return true;
    }

    private static bool TryGetProjectRelativeWslPath(string projectPath, string candidatePath, out string relativePath)
    {
        relativePath = "";
        if (!TryNormalizeWslPath("/", projectPath, out var normalizedProjectPath) ||
            !TryNormalizeWslPath("/", candidatePath, out var normalizedCandidatePath))
        {
            return false;
        }
        var projectPrefix = normalizedProjectPath.TrimEnd('/') + "/";
        if (normalizedCandidatePath.Equals(normalizedProjectPath, StringComparison.Ordinal))
        {
            return true;
        }
        if (!normalizedCandidatePath.StartsWith(projectPrefix, StringComparison.Ordinal))
        {
            return false;
        }
        relativePath = normalizedCandidatePath[projectPrefix.Length..];
        return true;
    }

    private async Task SelectFileTabPathAsync(ProjectDto project, string relativePath)
    {
        if (relativePath.Length == 0)
        {
            FilesTab.IsSelected = true;
            await RefreshFilesAsync("");
            return;
        }

        FilesTab.IsSelected = true;
        await RefreshFilesAsync("");
        await UpdateFileTreeLayoutAsync(FilesTree);

        var parts = relativePath.Split('/', StringSplitOptions.RemoveEmptyEntries);
        if (parts.Length == 0)
        {
            return;
        }

        ItemsControl container = FilesTree;
        ObservableCollection<FileTreeItem> items = _files;
        FileTreeItem? currentItem = null;
        for (var index = 0; index < parts.Length; index++)
        {
            var currentPath = string.Join('/', parts.Take(index + 1));
            currentItem = items.FirstOrDefault(item => item.Path.Equals(currentPath, StringComparison.Ordinal));
            if (currentItem is null)
            {
                StatusText.Text = $"file link not found | {relativePath}";
                return;
            }

            await UpdateFileTreeLayoutAsync(container);
            if (container.ItemContainerGenerator.ContainerFromItem(currentItem) is not TreeViewItem treeItem)
            {
                StatusText.Text = $"file link not visible | {relativePath}";
                return;
            }

            if (index == parts.Length - 1)
            {
                treeItem.IsSelected = true;
                treeItem.Focus();
                treeItem.BringIntoView();
                return;
            }

            if (!currentItem.IsDirectory)
            {
                StatusText.Text = $"file link parent is not directory | {relativePath}";
                return;
            }

            await EnsureFileTreeItemLoadedAsync(project, currentItem);
            treeItem.SetCurrentValue(TreeViewItem.IsExpandedProperty, true);
            await UpdateFileTreeLayoutAsync(treeItem);
            container = treeItem;
            items = currentItem.Children;
        }
    }

    private async Task UpdateFileTreeLayoutAsync(ItemsControl container)
    {
        await Dispatcher.InvokeAsync(container.UpdateLayout, DispatcherPriority.Loaded);
    }

    private async Task EnsureFileTreeItemLoadedAsync(ProjectDto project, FileTreeItem item)
    {
        var generation = _fileTreeGeneration;
        if (!IsCurrentFileTree(project.Id, generation) || item.IsLoaded || item.IsLoading || !item.IsDirectory)
        {
            return;
        }

        item.BeginLoading();
        BeginActivity($"ファイルを読み込み中... | {item.Path}");
        try
        {
            var listing = await _client.ListFilesAsync(project.Id, item.Path);
            if (listing?.Entries is not null && IsCurrentFileTree(project.Id, generation))
            {
                ApplyFileTreeListing(item.Children, listing);
                item.SetDirectoryRevision(listing.Revision);
            }
        }
        catch (Exception ex)
        {
            if (IsCurrentFileTree(project.Id, generation))
                StatusText.Text = $"file list error | {ShortError(ex)}";
        }
        finally
        {
            item.EndLoading();
            EndActivity();
        }
    }

    private static bool IsImageViewerKind(string viewerKind) =>
        viewerKind is "png" or "jpeg" or "image";

    private async void FilePreviewRefreshTimer_Tick(object? sender, EventArgs e)
    {
        if (_isClosing || _isRestartingDaemon || _isRefreshingFilePreview || !_isDaemonHttpReady ||
            !ReferenceEquals(MainTabs.SelectedItem, FilesTab) ||
            _selectedProject is not ProjectDto project ||
            FilesTree.SelectedItem is not FileTreeItem { ViewerKind: "markdown" } item ||
            item.Path != _currentFilePath)
        {
            return;
        }

        _isRefreshingFilePreview = true;
        var projectId = project.Id;
        var generation = _fileTreeGeneration;
        var path = item.Path;
        try
        {
            using var timeout = new CancellationTokenSource(FilePreviewRefreshTimeout);
            var metadata = await _client.ReadFileMetadataAsync(projectId, path, timeout.Token);
            if (!IsCurrentMarkdownPreview(projectId, generation, item) || metadata is null || metadata.Revision == _currentFilePreviewRevision)
            {
                return;
            }

            var content = await _client.ReadFileAsync(projectId, path, timeout.Token);
            if (!IsCurrentMarkdownPreview(projectId, generation, item) || content is null)
            {
                return;
            }
            _currentFilePreviewRevision = content.Revision;
            FileMarkdownPreview.UpdateMarkdownPreservingScroll(content.Content);
            FileMarkdownPreview.Visibility = Visibility.Visible;
        }
        catch (OperationCanceledException)
        {
            WritePerformanceLog("file-preview-refresh-timeout", $"projectId={LogText(projectId)} path={LogText(path)}");
        }
        catch (Exception ex)
        {
            WritePerformanceLog(
                "file-preview-refresh-error",
                $"projectId={LogText(projectId)} path={LogText(path)} type={LogText(ex.GetType().FullName ?? ex.GetType().Name)} message={LogText(ex.ToString())}");
        }
        finally
        {
            _isRefreshingFilePreview = false;
        }
    }

    private bool IsCurrentMarkdownPreview(string projectId, int generation, FileTreeItem item) =>
        IsCurrentFileTree(projectId, generation) &&
        _currentFilePath == item.Path &&
        ReferenceEquals(MainTabs.SelectedItem, FilesTab) &&
        ReferenceEquals(FilesTree.SelectedItem, item);

    private static string PreviewUnavailableText(string viewerKind) =>
        viewerKind switch
        {
            "pdf" => "PDFはプレビュー対象外です。",
            "word" => "Word文書はプレビュー対象外です。",
            "excel" => "Excelファイルはプレビュー対象外です。",
            "binary" => "バイナリファイルはプレビュー対象外です。",
            "too_large" => "大きなテキストファイルはプレビュー対象外です。",
            _ => "このファイル種別はプレビュー対象外です。"
        };

    private void ClearFilePreview()
    {
        _currentFilePreviewRevision = "";
        FileContentBox.Text = "";
        FileContentBox.Visibility = Visibility.Collapsed;
        FileMarkdownPreview.Markdown = "";
        FileMarkdownPreview.Visibility = Visibility.Collapsed;
        FileImagePanel.Visibility = Visibility.Collapsed;
        FileImagePreview.Source = null;
        FileCsvPanel.Visibility = Visibility.Collapsed;
        FileCsvGrid.ItemsSource = null;
        FileCsvGrid.Columns.Clear();
        SetFileWrapControl(enabled: false, isChecked: false);
    }

    private void SetFileWrapControl(bool enabled, bool isChecked)
    {
        FileWrapCheckBox.IsEnabled = enabled;
        FileWrapCheckBox.IsChecked = isChecked;
    }

    private void FileContentBox_PreviewMouseWheel(object sender, MouseWheelEventArgs e)
    {
        if (sender is not DependencyObject preview
            || FindVisualChild<ScrollViewer>(preview, _ => true) is not ScrollViewer scrollViewer)
        {
            return;
        }

        e.Handled = true;
        scrollViewer.ScrollToVerticalOffset(scrollViewer.VerticalOffset - e.Delta);
    }

    private void OpenFileInCode_Click(object sender, RoutedEventArgs e)
    {
        if (_selectedProject is ProjectDto project && _currentFilePath.Length > 0)
        {
            StartShell("code", CodeWslArguments(project.Path, _currentFilePath, gotoFile: true));
        }
    }

    private void OpenFileExternal_Click(object sender, RoutedEventArgs e)
    {
        if (_selectedProject is ProjectDto project && _currentFilePath.Length > 0)
        {
            var targetPath = ToWindowsPath(JoinWslPath(project.Path, _currentFilePath));
            try
            {
                Process.Start(new ProcessStartInfo
                {
                    FileName = targetPath,
                    WorkingDirectory = Path.GetDirectoryName(targetPath) ?? "",
                    Verb = "open",
                    UseShellExecute = true
                });
                WritePerformanceLog("file-opened", $"targetPath={LogText(targetPath)}");
            }
            catch (Exception ex)
            {
                WritePerformanceLog(
                    "file-open-error",
                    $"targetPath={LogText(targetPath)} type={LogText(ex.GetType().FullName ?? ex.GetType().Name)} message={LogText(ex.ToString())}");
                StatusText.Text = $"file open error | {ShortError(ex)}";
            }
        }
    }

    private void OpenFileInExplorer_Click(object sender, RoutedEventArgs e)
    {
        if (_selectedProject is not ProjectDto project ||
            FilesTree.SelectedItem is not FileTreeItem { IsPlaceholder: false } item)
        {
            return;
        }

        var targetPath = ToWindowsPath(JoinWslPath(project.Path, item.Path));
        OpenExplorer(targetPath, selectTarget: !item.IsDirectory);
    }

    private void OpenProjectExplorer_Click(object sender, RoutedEventArgs e)
    {
        if (_selectedProject is ProjectDto project)
        {
            StartShell(ToWindowsPath(project.Path), "");
        }
    }

    private void OpenProjectCode_Click(object sender, RoutedEventArgs e)
    {
        if (_selectedProject is ProjectDto project)
        {
            StartShell("code", CodeArguments(project.Path, "", gotoFile: false));
        }
    }

    private static void StartShell(string fileName, string arguments)
    {
        Process.Start(new ProcessStartInfo { FileName = fileName, Arguments = arguments, UseShellExecute = true });
    }

    private void OpenExplorer(string targetPath, bool selectTarget)
    {
        var explorerPath = Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.Windows), "explorer.exe");
        var arguments = selectTarget
            ? $"/select,\"{targetPath}\""
            : $"\"{targetPath}\"";
        try
        {
            Process.Start(new ProcessStartInfo
            {
                FileName = explorerPath,
                Arguments = arguments,
                UseShellExecute = true
            });
            WritePerformanceLog(
                "explorer-opened",
                $"selectTarget={selectTarget} targetPath={LogText(targetPath)}");
        }
        catch (Exception ex)
        {
            WritePerformanceLog(
                "explorer-open-error",
                $"selectTarget={selectTarget} targetPath={LogText(targetPath)} type={LogText(ex.GetType().Name)} message={LogText(ex.Message)}");
            StatusText.Text = $"Explorer open error | {ShortError(ex)}";
        }
    }

    private string ToUncPath(string projectPath, string relativePath)
    {
        var full = JoinWslPath(projectPath, relativePath).Replace('/', '\\');
        if (InstallationProfile.IsWindowsOnly)
            return full;
        return $"\\\\wsl.localhost\\{_wslDistroName}{full}";
    }

    private string CodeArguments(string projectPath, string relativePath, bool gotoFile)
    {
        var target = JoinWslPath(projectPath, relativePath);
        if (IsNativeWslPath(projectPath))
        {
            var command = gotoFile ? "--goto " : "";
            return $"--remote wsl+{_wslDistroName} {command}\"{EscapeArgument(target)}\"";
        }

        var windowsPath = ToWindowsPath(target);
        var windowsCommand = gotoFile ? "--goto " : "";
        return $"{windowsCommand}\"{EscapeArgument(windowsPath)}\"";
    }

    private string CodeWslArguments(string projectPath, string relativePath, bool gotoFile)
    {
        var command = gotoFile ? "--goto " : "";
        return $"--remote wsl+{_wslDistroName} {command}\"{EscapeArgument(JoinWslPath(projectPath, relativePath))}\"";
    }

    private static string JoinWslPath(string projectPath, string relativePath)
    {
        return string.IsNullOrEmpty(relativePath)
            ? projectPath.TrimEnd('/')
            : $"{projectPath.TrimEnd('/')}/{relativePath}";
    }

    private static bool IsNativeWslPath(string path)
    {
        return path.StartsWith('/') && !IsMntDrivePath(path);
    }

    private static bool IsMntDrivePath(string path)
    {
        return path.Length >= 7 &&
               path.StartsWith("/mnt/", StringComparison.Ordinal) &&
               char.IsAsciiLetter(path[5]) &&
               path[6] == '/';
    }

    private string ToWindowsPath(string wslPath)
    {
        if (InstallationProfile.IsWindowsOnly)
            return wslPath.Replace('/', '\\');
        if (IsMntDrivePath(wslPath))
        {
            var drive = char.ToUpperInvariant(wslPath[5]);
            return $"{drive}:\\{wslPath[7..].Replace('/', '\\')}";
        }
        return ToUncPath(wslPath, "");
    }

    private static bool HasUriScheme(string target)
    {
        if (Regex.IsMatch(target, @"^[A-Za-z]:[\\/]", RegexOptions.CultureInvariant))
        {
            return false;
        }
        return Regex.IsMatch(target, @"^[A-Za-z][A-Za-z0-9+.-]*:", RegexOptions.CultureInvariant);
    }

    private static bool IsAbsoluteLocalPath(string target)
    {
        return target.StartsWith("/", StringComparison.Ordinal) ||
               Regex.IsMatch(target, @"^[A-Za-z]:[\\/]", RegexOptions.CultureInvariant) ||
               target.StartsWith("\\\\", StringComparison.Ordinal);
    }

    private static bool TryNormalizeProjectRelativePath(string projectPath, string target, out string relativePath)
    {
        relativePath = "";
        var localTarget = target.Split('#', 2)[0].Trim();
        if (localTarget.Length == 0)
        {
            return false;
        }

        try
        {
            localTarget = Uri.UnescapeDataString(localTarget);
        }
        catch
        {
        }
        localTarget = localTarget.Replace('\\', '/');
        localTarget = Regex.Replace(
            localTarget,
            @":\d+(?::\d+)?$",
            "",
            RegexOptions.CultureInvariant);
        if (localTarget.Length == 0)
        {
            return false;
        }

        var projectFullPath = Path.GetFullPath(projectPath).TrimEnd(Path.DirectorySeparatorChar, Path.AltDirectorySeparatorChar);
        string candidateFullPath;
        if (localTarget.StartsWith("/", StringComparison.Ordinal))
        {
            candidateFullPath = Path.GetFullPath(localTarget);
        }
        else
        {
            candidateFullPath = Path.GetFullPath(Path.Combine(projectFullPath, localTarget.Replace('/', Path.DirectorySeparatorChar)));
        }

        if (!IsPathWithinDirectory(candidateFullPath, projectFullPath))
        {
            return false;
        }

        var relative = Path.GetRelativePath(projectFullPath, candidateFullPath).Replace('\\', '/');
        relativePath = relative == "." ? "" : relative;
        return !relativePath.StartsWith("../", StringComparison.Ordinal) && relativePath != "..";
    }

    private static bool IsPathWithinDirectory(string candidateFullPath, string directoryFullPath)
    {
        return candidateFullPath.Equals(directoryFullPath, StringComparison.Ordinal) ||
               candidateFullPath.StartsWith(directoryFullPath + Path.DirectorySeparatorChar, StringComparison.Ordinal);
    }

    private static bool IsImagePath(string path)
    {
        return Path.GetExtension(path).ToLowerInvariant() is ".png" or ".jpg" or ".jpeg" or ".gif" or ".webp" or ".bmp";
    }


    private static BitmapImage? LoadImageSource(byte[] content)
    {
        try
        {
            using var stream = new MemoryStream(content, writable: false);
            var image = new BitmapImage();
            image.BeginInit();
            image.CacheOption = BitmapCacheOption.OnLoad;
            image.StreamSource = stream;
            image.EndInit();
            image.Freeze();
            return image;
        }
        catch
        {
            return null;
        }
    }

    private static string EscapeArgument(string value)
    {
        return value.Replace("\"", "\\\"");
    }

    private void InitializeCommandButtonIcons()
    {
        var explorerPath = Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.Windows), "explorer.exe");
        SetButtonIcon(OpenProjectExplorerButton, explorerPath, "Explorer");
        SetButtonIcon(OpenFileInExplorerButton, explorerPath, "Explorer");
        SetButtonIcon(OpenFileInCodeButton, FindCodeExecutablePath(), "");
        SetButtonIcon(OpenProjectCodeButton, FindCodeExecutablePath(), "VS Code");
    }

    private static void SetButtonIcon(Button button, string? executablePath, string label)
    {
        if (string.IsNullOrWhiteSpace(executablePath) || !File.Exists(executablePath))
        {
            button.Content = string.IsNullOrWhiteSpace(label) ? "VS" : label;
            return;
        }

        var icon = TryLoadIconSource(executablePath);
        if (icon is null)
        {
            button.Content = label;
            return;
        }

        button.Content = new StackPanel
        {
            Orientation = Orientation.Horizontal,
            Children =
            {
                new System.Windows.Controls.Image
                {
                    Source = icon,
                    Width = 16,
                    Height = 16,
                    Margin = string.IsNullOrWhiteSpace(label) ? new Thickness(0) : new Thickness(0, 0, 5, 0),
                    VerticalAlignment = VerticalAlignment.Center
                },
            }
        };
        if (!string.IsNullOrWhiteSpace(label) && button.Content is StackPanel stack)
        {
            stack.Children.Add(new TextBlock
            {
                Text = label,
                VerticalAlignment = VerticalAlignment.Center
            });
        }
    }

    private static ImageSource? TryLoadIconSource(string executablePath)
    {
        try
        {
            using var icon = DrawingIcon.ExtractAssociatedIcon(executablePath);
            if (icon is null)
            {
                return null;
            }

            return Imaging.CreateBitmapSourceFromHIcon(
                icon.Handle,
                Int32Rect.Empty,
                BitmapSizeOptions.FromWidthAndHeight(16, 16));
        }
        catch
        {
            return null;
        }
    }

    private static string? FindCodeExecutablePath()
    {
        if (Registry.GetValue(@"HKEY_CURRENT_USER\Software\Microsoft\Windows\CurrentVersion\App Paths\Code.exe", "", null) is string userPath &&
            File.Exists(userPath))
        {
            return userPath;
        }

        if (Registry.GetValue(@"HKEY_LOCAL_MACHINE\Software\Microsoft\Windows\CurrentVersion\App Paths\Code.exe", "", null) is string machinePath &&
            File.Exists(machinePath))
        {
            return machinePath;
        }

        var candidates = new[]
        {
            Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData), "Programs", "Microsoft VS Code", "Code.exe"),
            Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.ProgramFiles), "Microsoft VS Code", "Code.exe"),
            Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.ProgramFilesX86), "Microsoft VS Code", "Code.exe")
        };

        return candidates.FirstOrDefault(File.Exists);
    }

    private static T? FindVisualChild<T>(DependencyObject parent, Func<T, bool> predicate) where T : DependencyObject
    {
        for (var i = 0; i < VisualTreeHelper.GetChildrenCount(parent); i++)
        {
            var child = VisualTreeHelper.GetChild(parent, i);
            if (child is T typed && predicate(typed))
            {
                return typed;
            }

            var match = FindVisualChild(child, predicate);
            if (match is not null)
            {
                return match;
            }
        }
        return null;
    }

    private static ProjectTreeItem? ProjectItemFromOriginalSource(object originalSource)
    {
        if (originalSource is not DependencyObject source)
        {
            return null;
        }

        var container = FindVisualAncestor<TreeViewItem>(source);
        return container?.DataContext as ProjectTreeItem;
    }

    private static ChatTreeItem? ChatItemFromOriginalSource(object originalSource)
    {
        if (originalSource is not DependencyObject source)
        {
            return null;
        }

        var container = FindVisualAncestor<TreeViewItem>(source);
        return container?.DataContext as ChatTreeItem;
    }

    private ProjectTreeItem? ProjectDropTargetFromOriginalSource(object originalSource)
    {
        if (originalSource is not DependencyObject source)
        {
            return null;
        }

        var current = source;
        while (current is not null)
        {
            if (current is TreeViewItem { DataContext: ProjectTreeItem projectItem })
            {
                return projectItem;
            }
            if (current is TreeViewItem { DataContext: ChatTreeItem chatItem })
            {
                return FindProjectItem(chatItem.Project.Id);
            }
            current = ParentElement(current);
        }
        return null;
    }

    private static T? FindVisualAncestor<T>(DependencyObject source) where T : DependencyObject
    {
        var current = source;
        while (current is not null)
        {
            if (current is T typed)
            {
                return typed;
            }
            current = ParentElement(current);
        }
        return null;
    }

    private static DependencyObject? ParentElement(DependencyObject element)
    {
        if (element is Visual || element is System.Windows.Media.Media3D.Visual3D)
        {
            return VisualTreeHelper.GetParent(element);
        }
        if (element is ContentElement contentElement)
        {
            return ContentOperations.GetParent(contentElement)
                ?? (contentElement as FrameworkContentElement)?.Parent;
        }
        return LogicalTreeHelper.GetParent(element);
    }

    private string? Prompt(string title, string initialValue)
    {
        var dialog = new Window
        {
            Owner = this,
            Title = title,
            Width = 520,
            Height = 140,
            WindowStartupLocation = WindowStartupLocation.CenterOwner,
            ResizeMode = ResizeMode.NoResize
        };
        var panel = new DockPanel { Margin = new Thickness(12) };
        var buttons = new StackPanel { Orientation = Orientation.Horizontal, HorizontalAlignment = System.Windows.HorizontalAlignment.Right };
        var input = new TextBox { Text = initialValue, Margin = new Thickness(0, 0, 0, 12) };
        var ok = new Button { Content = "OK", IsDefault = true, MinWidth = 80, Margin = new Thickness(0, 0, 8, 0) };
        var cancel = new Button { Content = "キャンセル", IsCancel = true, MinWidth = 80 };
        ok.Click += (_, _) => { dialog.DialogResult = true; dialog.Close(); };
        buttons.Children.Add(ok);
        buttons.Children.Add(cancel);
        DockPanel.SetDock(buttons, Dock.Bottom);
        panel.Children.Add(buttons);
        panel.Children.Add(input);
        dialog.Content = panel;
        input.SelectAll();
        return dialog.ShowDialog() == true ? input.Text : null;
    }

    private sealed class UiPhaseScope : IDisposable
    {
        private readonly MainWindow _owner;
        private readonly string _phase;
        private readonly string _previous;
        private readonly Stopwatch _stopwatch = Stopwatch.StartNew();
        private bool _disposed;

        public UiPhaseScope(MainWindow owner, string phase, string previous)
        {
            _owner = owner;
            _phase = phase;
            _previous = previous;
        }

        public void Dispose()
        {
            if (_disposed)
            {
                return;
            }

            _disposed = true;
            _stopwatch.Stop();
            _owner.LeaveUiPhase(_phase, _previous, _stopwatch.Elapsed);
        }
    }

    private sealed class PerformanceLogRateState(long windowStartedAtMs)
    {
        public long WindowStartedAtMs { get; set; } = windowStartedAtMs;
        public int WrittenCount { get; set; }
        public int SuppressedCount { get; set; }
        public string LastDetails { get; set; } = "";
        public long LastDetailsAtMs { get; set; } = -1;
    }
}

public sealed record UiState(
    IReadOnlyList<string> ExpandedProjectIds,
    IReadOnlyList<string>? ProjectOrderIds = null,
    WindowPlacementState? Window = null,
    string? TextSize = null,
    bool WrapFileText = false,
    double? TreePaneWidth = null,
    string? CodexHomeMode = null,
    string? SelectedProjectId = null,
    string? SelectedChatId = null,
    string? SelectedTab = null,
    Dictionary<string, List<string>>? ChatOrderIdsByProject = null,
    Dictionary<string, string>? SelectedTabsByChat = null,
    Dictionary<string, string>? ComposerDraftsByChat = null,
    Dictionary<string, string>? NewChatComposerDraftsByProject = null,
    bool CloudSyncEnabled = false,
    string? CloudSyncIdentity = null,
    string? ComposerSendKey = null,
    IReadOnlyList<string>? CollapsedSubagentParentIds = null);

public sealed record WindowPlacementState(
    double Left,
    double Top,
    double Width,
    double Height,
    bool IsMaximized = false);

public enum ProjectDropPlacementKind
{
    Before,
    After
}

public sealed class StreamingTextState(string runId, string chatId)
{
    public string RunId { get; } = runId;

    public string ChatId { get; } = chatId;

    public StringBuilder Pending { get; } = new();

    public string? MessageKind { get; set; }
}

public sealed class ReasoningProgressState(string runId, string chatId)
{
    public string MessageId { get; } = $"local-reasoning-progress-{Guid.NewGuid():N}";
    public string? CreatedAt { get; set; }
    public string RunId { get; } = runId;

    public string ChatId { get; } = chatId;

    public string Method { get; set; } = "";

    public StringBuilder Pending { get; } = new();

    public StringBuilder Displayed { get; } = new();
}

public sealed class RunProgressEntry(DateTimeOffset timestamp, string content, string? category = null)
{
    public string? Category { get; } = category;

    public string DisplayText { get; } = $"{timestamp:HH:mm:ss}  {content}";
}

public sealed class SubtractConverter : IValueConverter
{
    public object Convert(object value, Type targetType, object parameter, CultureInfo culture)
    {
        var source = value is double number ? number : 0;
        var subtract = parameter is string text && double.TryParse(text, NumberStyles.Float, CultureInfo.InvariantCulture, out var parsed)
            ? parsed
            : 0;
        return Math.Max(0, source - subtract);
    }

    public object ConvertBack(object value, Type targetType, object parameter, CultureInfo culture) =>
        Binding.DoNothing;
}

public sealed class ScaleConverter : IValueConverter
{
    public object Convert(object value, Type targetType, object parameter, CultureInfo culture)
    {
        var source = value is double number ? number : 0;
        var scale = parameter is string text && double.TryParse(text, NumberStyles.Float, CultureInfo.InvariantCulture, out var parsed)
            ? parsed
            : 1;
        return Math.Max(0, source * scale);
    }

    public object ConvertBack(object value, Type targetType, object parameter, CultureInfo culture) =>
        Binding.DoNothing;
}
