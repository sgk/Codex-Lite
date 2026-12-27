using System.Collections.Generic;
using System.Globalization;
using System.Windows;
using CodexLite.Services;

namespace CodexLite.Models;

public sealed record HealthDto(
    bool Ok,
    string Version,
    string DatabasePath,
    string? CodexPath,
    string? CodexVersion,
    string CodexHome);

public sealed record SendReadinessDto(bool Ready, string Provider);

public sealed record ProjectDto(
    string Id,
    string Name,
    string Path,
    string CreatedAt,
    string UpdatedAt);

public sealed record ProjectCandidateDto(
    string Path,
    string Name,
    int ThreadCount,
    string? LastUsedAt);

public sealed record UsageCapacityDto(
    UsageWindowDto? FiveHour,
    UsageWindowDto? Weekly,
    string? PlanType,
    string? RateLimitReachedType,
    ResetCreditsDto? ResetCredits,
    string FetchedAt,
    string? Provider = null,
    CodexCreditsDto? CodexCredits = null,
    DeepSeekBalanceDto? DeepSeekBalance = null,
    UsageBreakdownDto? Breakdown = null);

public sealed record UsageBreakdownDto(
    string? CapturedSince,
    UsageBreakdownWindowDto? FiveHour,
    UsageBreakdownWindowDto? Weekly);

public sealed record OpenCodeUsageDto(
    bool Installed, bool? ApiKeyConfigured, string? SelectedModel, OpenCodeUsageRunDto? LastRun, OpenCodeCostWindowsDto? CostWindows);

public sealed record OpenCodeUsageRunDto(string Status, string? Model, string? ObservedAt);

public sealed record OpenCodeCostWindowsDto(OpenCodeCostWindowDto? FiveHour, OpenCodeCostWindowDto? Weekly);

public sealed record OpenCodeCostWindowDto(
    string StartAt, string EndAt, long? TotalTokens, double? EstimatedUsd, bool CostComplete, IReadOnlyList<double> HourlyCumulativeUsd);

public sealed record UsageBreakdownWindowDto(
    string StartAt,
    string ResetsAt,
    long InputTokens,
    long CachedInputTokens,
    long CacheWriteInputTokens,
    long OutputTokens,
    long ReasoningOutputTokens,
    long TotalTokens,
    IReadOnlyList<UsageProjectBreakdownDto> Projects,
    IReadOnlyList<UsageChatBreakdownDto> Chats);

public sealed record UsageProjectBreakdownDto(
    string ProjectId,
    string Name,
    long TotalTokens);

public sealed record UsageChatBreakdownDto(
    string ChatId,
    string ProjectId,
    string ProjectName,
    string Title,
    long TotalTokens);

public sealed record UsageWindowDto(
    double UsedPercent,
    double RemainingPercent,
    int WindowMinutes,
    string? ResetsAt,
    IReadOnlyList<UsageCapacitySampleDto>? History = null);

public sealed record UsageCapacitySampleDto(string ObservedAt, double RemainingPercent);

public sealed record ResetCreditsDto(int AvailableCount);

public sealed record CodexCreditsDto(bool HasCredits, bool Unlimited, string? Balance);

public sealed record DeepSeekBalanceDto(
    string Status,
    bool IsAvailable,
    IReadOnlyList<DeepSeekBalanceInfoDto> BalanceInfos);

public sealed record DeepSeekBalanceInfoDto(
    string Currency,
    string TotalBalance,
    string GrantedBalance,
    string ToppedUpBalance);

public sealed record ChatDto(
    string Id,
    string ProjectId,
    string Title,
    string? CodexSessionId,
    string CreatedAt,
    string UpdatedAt,
    bool CanContinue = true,
    string? ContinueDisabledReason = null,
    bool HasAutomation = false,
    bool HasEnabledAutomation = false,
    string LatestMessageVersion = "",
    string? ParentThreadId = null,
    string? MissingHistoryProvider = null,
    IReadOnlyList<string>? ArchivedChildIds = null);

public sealed record HandoffPreviewDto(string RunId, string Summary);
public sealed record HistoryFileSizeDto(string Provider, long Bytes);
public sealed record ChatHistorySizeDto(long TotalBytes, List<HistoryFileSizeDto> Files);
public sealed record ArchivedHistoryDto(string Id, string Title, string? ArchivedAt, long TotalBytes, List<HistoryFileSizeDto> Files);
public sealed record DeletedHistoryDto(bool Deleted, IReadOnlyList<string>? DeletedChildIds);
public sealed record ChatSubagentTargetsDto(IReadOnlyList<string> ArchivableIds, IReadOnlyList<string> DeletableIds);
public sealed record ChatSubagentChangeDto(IReadOnlyList<string> ChangedIds);

public sealed record AutomationDto(
    string Id,
    string ProjectId,
    string ChatId,
    string Name,
    string Prompt,
    string ScheduleKind,
    int IntervalMinutes,
    bool Enabled,
    bool Running,
    string? NextRunAt,
    string? LastRunAt,
    string? LastError,
    string CreatedAt,
    string UpdatedAt,
    int[] Weekdays,
    int StartMinute,
    int EndMinute,
    string ExecutionEnvironment = "chat")
{
    public string DisplayNextRunAt => Enabled && NextRunAt is null ? "該当する予定なし" : FormatLocalTime(NextRunAt);

    public string DisplayWindow => $"{FormatWeekdays(Weekdays)} {FormatMinute(StartMinute)}〜{FormatMinute(EndMinute)}";
    public string DisplayExecutionEnvironment => ExecutionEnvironment switch
    {
        "wsl" => "WSL",
        "windows" => "Windows",
        _ => "チャットに従う",
    };

    internal static string FormatWeekdays(int[] days) =>
        days.Length == 7 ? "全曜日" : string.Join("・", days.Select(day => "月火水木金土日"[day - 1]));

    internal static string FormatMinute(int minute) => $"{minute / 60:D2}:{minute % 60:D2}";

    public string DisplayLastRunAt => FormatLocalTime(LastRunAt);

    public string DisplayState => Running ? "実行中" : Enabled ? "有効" : "無効";

    public string DisplayEnabled => Enabled ? "有効" : "無効";

    public string DisplaySchedule => ScheduleKind switch
    {
        "hourly_minute" => $"毎時{IntervalMinutes:D2}分",
        "daily_time" => $"毎日{IntervalMinutes / 60:D2}:{IntervalMinutes % 60:D2}",
        _ => $"{IntervalMinutes}分ごと"
    };

    private static string FormatLocalTime(string? value)
    {
        if (string.IsNullOrWhiteSpace(value))
        {
            return "-";
        }
        if (DateTimeOffset.TryParse(
                value,
                CultureInfo.InvariantCulture,
                DateTimeStyles.AssumeUniversal | DateTimeStyles.AdjustToUniversal,
                out var timestamp))
        {
            return timestamp.ToLocalTime().ToString("yyyy-MM-dd HH:mm:ss", CultureInfo.CurrentCulture);
        }
        return value;
    }
}

public sealed record AutomationWindowInput(int[] Weekdays, int StartMinute, int EndMinute);

public sealed record AutomationRunResultDto(
    AutomationDto Automation,
    MessagePostResult? Run);

public sealed record MessageDto(
    string Id,
    string ChatId,
    string Role,
    string Content,
    string? RunId,
    string CreatedAt,
    string Kind,
    IReadOnlyList<MessageAttachmentDto>? Attachments = null,
    string? ActivityDetails = null,
    double SpacerHeight = 0,
    bool SpacerIsLoading = false,
    long? HistorySequence = null)
{
    public string DisplayContent => IsUserMessage ? MessageAttachmentPresentation.Parse(Content, Attachments).Content : Content;

    public IReadOnlyList<MessageAttachmentDto> DisplayAttachments => IsUserMessage
        ? MessageAttachmentPresentation.Parse(Content, Attachments).Attachments : Attachments ?? [];

    public bool IsInlineStatus => Role.Equals("status", StringComparison.OrdinalIgnoreCase);

    public bool IsSpacer => Role.Equals("spacer", StringComparison.OrdinalIgnoreCase);

    public bool IsActivityIndicator => Role.Equals("activity", StringComparison.OrdinalIgnoreCase);

    public string EffectiveKind => Kind;

    public bool IsWorkProgressMessage => EffectiveKind.Equals("work", StringComparison.OrdinalIgnoreCase);

    public bool IsUserMessage => EffectiveKind.Equals("instruction", StringComparison.OrdinalIgnoreCase);

    public bool IsAssistantMessage => Role.Equals("assistant", StringComparison.OrdinalIgnoreCase);

    public bool IsWaitingMessage => EffectiveKind.Equals("waiting", StringComparison.OrdinalIgnoreCase);

    public bool IsConclusionMessage => EffectiveKind.Equals("conclusion", StringComparison.OrdinalIgnoreCase);

    public string MessageKindLabel => EffectiveKind switch
    {
        "instruction" => "指示",
        "work" => "作業内容",
        "waiting" => "待機中",
        "conclusion" => "結論",
        "status" => "作業",
        _ => Role
    };

    public Visibility SpacerVisibility => IsSpacer ? Visibility.Visible : Visibility.Collapsed;

    public Visibility MessageVisibility => IsInlineStatus || IsSpacer || IsActivityIndicator ? Visibility.Collapsed : Visibility.Visible;

    public Visibility InlineStatusVisibility => IsInlineStatus && !IsSpacer && !IsActivityIndicator ? Visibility.Visible : Visibility.Collapsed;

    public Visibility ActivityIndicatorVisibility => IsActivityIndicator ? Visibility.Visible : Visibility.Collapsed;

    public string ActivityDetailText => string.IsNullOrWhiteSpace(ActivityDetails) ? Content : ActivityDetails;

    public string DisplayCreatedAt => FormatLocalTime(CreatedAt);

    public string DisplayCreatedTime => FormatLocalTime(CreatedAt, "HH:mm:ss");

    private static string FormatLocalTime(string value, string format = "yyyy-MM-dd HH:mm:ss")
    {
        if (DateTimeOffset.TryParse(
                value,
                CultureInfo.InvariantCulture,
                DateTimeStyles.AssumeUniversal | DateTimeStyles.AdjustToUniversal,
                out var timestamp))
        {
            return timestamp.ToLocalTime().ToString(format, CultureInfo.CurrentCulture);
        }
        return value;
    }
}

public sealed record MessagePageDto(
    IReadOnlyList<MessageDto> Messages,
    int TotalCount,
    bool HasMoreBefore,
    bool TotalCountIsExact = true);

public sealed record MessageAttachmentDto(
    string Path,
    string Name,
    string Kind,
    string? Uri = null)
{
    public Visibility PathVisibility => IsClipboardAttachmentName(Name) ? Visibility.Collapsed : Visibility.Visible;

    private static bool IsClipboardAttachmentName(string name)
    {
        return name.StartsWith("clipboard-", StringComparison.OrdinalIgnoreCase)
            || name.StartsWith("codex-clipboard-", StringComparison.OrdinalIgnoreCase);
    }
}

public sealed record RunDto(
    string Id,
    string ChatId,
    string? ProjectId,
    string Status,
    int? Pid,
    int? ExitCode,
    string? StartedAt,
    string? FinishedAt,
    string? LogPath,
    string? Error,
    string? ThreadId = null,
    string? TurnId = null,
    string? Provider = null,
    bool WatcherAlive = false,
    string? LastNotificationAt = null,
    string? LastNotificationMethod = null,
    string? LastReconcileAt = null,
    string? LastThreadStatus = null,
    string? LastReconcileError = null,
    string? TerminalReason = null,
    long Revision = 0,
    long EventSequence = 0,
    IReadOnlyList<PendingApprovalDto>? PendingApprovals = null,
    bool Adopted = false,
    string? MessageId = null,
    string? CreatedAt = null);

public sealed record RemoteCatalogRevisionDto(long Revision);

public sealed record PendingApprovalDto(
    string RequestId,
    string Method,
    string? Reason,
    string? Command,
    string? Cwd,
    IReadOnlyList<string>? AvailableDecisions = null,
    IReadOnlyList<string>? SavePatterns = null);

public sealed record MessagePostResult(string MessageId, string RunId, string? CreatedAt = null, string Status = "queued", long EventSequence = 0);

public sealed record AppRestartPreparationDto(int MarkedCount);

public sealed record AppRestartResumeItemDto(string ProjectId, string ChatId, string MessageId, string RunId);

public sealed record AppRestartResumeFailureDto(string ProjectId, string ChatId, string Code);

public sealed record AppRestartResumeDto(
    IReadOnlyList<AppRestartResumeItemDto> Resumed,
    IReadOnlyList<AppRestartResumeFailureDto> Failed,
    int PendingCount);

public sealed record FileEntryDto(
    string Name,
    string Path,
    string Kind,
    long? Size,
    string ModifiedAt,
    string Revision,
    bool? IsText,
    string ViewerKind);

public sealed record FileListDto(string Path, string Revision, IReadOnlyList<FileEntryDto>? Entries);

public sealed record FileContentDto(
    string Path,
    string Kind,
    string Encoding,
    long Size,
    string ModifiedAt,
    string Revision,
    string Content);

public sealed record FileMetadataDto(
    string Path,
    string Kind,
    long Size,
    string ModifiedAt,
    string Revision);

public sealed record ErrorEnvelope(ErrorBody Error);

public sealed record ErrorBody(string Code, string Message, object? Details);

public sealed record SseEvent(string Event, string Data, long Sequence = 0);

public sealed record AppSettingsDto(
    string PermissionProfile,
    string ApprovalPolicy,
    string ApprovalsReviewer,
    string Model,
    string ReasoningEffort,
    IReadOnlyList<string> AvailablePermissionProfiles,
    IReadOnlyList<string> AvailableApprovalPolicies,
    IReadOnlyList<string> AvailableModels,
    IReadOnlyList<string> AvailableReasoningEfforts,
    IReadOnlyList<RecentModelReasoningChoiceDto> RecentModelReasoningChoices,
    bool OpenAiApiConfigured = false,
    bool DeepSeekConfigured = false,
    bool OpenCodeInstalled = false,
    WindowsExecutionDto? WindowsExecution = null);

public sealed record WindowsExecutionDto(bool Enabled, string Model, string ReasoningEffort);
public sealed record WindowsProvidersDto(bool OpenAiApiConfigured);

public sealed record RecentModelReasoningChoiceDto(string Model, string ReasoningEffort);

public sealed record ModelListDto(
    IReadOnlyList<string> AvailableModels,
    IReadOnlyDictionary<string, IReadOnlyList<string>> ReasoningEffortsByModel,
    bool Dynamic,
    bool OpenAiApiConfigured = false,
    bool DeepSeekConfigured = false,
    bool OpenCodeInstalled = false);
