using System.Collections.ObjectModel;
using System.ComponentModel;
using System.Runtime.CompilerServices;
using CodexLite.Models;

namespace CodexLite.ViewModels;

public sealed class ProjectTreeItem : INotifyPropertyChanged
{
    public ProjectTreeItem(ProjectDto project, bool isExpanded = false)
    {
        Project = project;
        EditName = project.Name;
        _isExpanded = isExpanded;
    }

    public ProjectDto Project { get; private set; }

    public string Name => Project.Name;

    public string EditName { get; set; }

    private bool _isEditing;
    private bool _isExpanded;
    private bool _showDropBefore;
    private bool _showDropAfter;
    private bool _isPending;
    private bool _isRunning;

    public bool IsEditing
    {
        get => _isEditing;
        set
        {
            if (_isEditing == value)
            {
                return;
            }
            _isEditing = value;
            OnPropertyChanged();
        }
    }

    public bool IsExpanded
    {
        get => _isExpanded;
        set
        {
            if (_isExpanded == value)
            {
                return;
            }
            _isExpanded = value;
            OnPropertyChanged();
            OnPropertyChanged(nameof(ShowCollapsedRunningIndicator));
        }
    }

    public bool IsRunning
    {
        get => _isRunning;
        set
        {
            if (_isRunning == value)
            {
                return;
            }
            _isRunning = value;
            OnPropertyChanged();
            OnPropertyChanged(nameof(ShowCollapsedRunningIndicator));
        }
    }

    private bool _hasQueuedNewChat;
    public bool HasQueuedNewChat
    {
        get => _hasQueuedNewChat;
        set
        {
            if (_hasQueuedNewChat == value) return;
            _hasQueuedNewChat = value;
            OnPropertyChanged();
            OnPropertyChanged(nameof(ShowCollapsedRunningIndicator));
        }
    }

    public bool ShowCollapsedRunningIndicator => HasQueuedNewChat || (IsRunning && !IsExpanded);

    public bool ShowDropBefore
    {
        get => _showDropBefore;
        set
        {
            if (_showDropBefore == value)
            {
                return;
            }
            _showDropBefore = value;
            OnPropertyChanged();
        }
    }

    public bool ShowDropAfter
    {
        get => _showDropAfter;
        set
        {
            if (_showDropAfter == value)
            {
                return;
            }
            _showDropAfter = value;
            OnPropertyChanged();
        }
    }

    public bool IsPending
    {
        get => _isPending;
        set
        {
            if (_isPending == value)
            {
                return;
            }
            _isPending = value;
            OnPropertyChanged();
            OnPropertyChanged(nameof(IsAvailable));
        }
    }

    public bool IsAvailable => !IsPending;

    public ObservableCollection<ChatTreeItem> Chats { get; } = new();

    public event PropertyChangedEventHandler? PropertyChanged;

    public void SetName(string name)
    {
        Project = Project with { Name = name };
        EditName = name;
        OnPropertyChanged(nameof(Name));
        OnPropertyChanged(nameof(EditName));
    }

    public void SetProject(ProjectDto project)
    {
        Project = project;
        foreach (var chat in Chats)
        {
            chat.SetProject(project);
        }
        EditName = project.Name;
        IsPending = false;
        OnPropertyChanged(nameof(Project));
        OnPropertyChanged(nameof(Name));
        OnPropertyChanged(nameof(EditName));
    }

    public void ResetEditName()
    {
        EditName = Name;
        OnPropertyChanged(nameof(EditName));
    }

    private void OnPropertyChanged([CallerMemberName] string? propertyName = null)
    {
        PropertyChanged?.Invoke(this, new PropertyChangedEventArgs(propertyName));
    }
}

public sealed class ChatTreeItem : INotifyPropertyChanged
{
    public ChatTreeItem(ProjectDto project, ChatDto chat)
    {
        Project = project;
        Chat = chat;
        EditTitle = chat.Title;
    }

    public ProjectDto Project { get; private set; }

    public ChatDto Chat { get; private set; }

    public string Title => DisplayTitle(Chat.Title);

    public string? SubagentParentChatId { get; set; }

    private int _subagentDepth;
    public int SubagentDepth
    {
        get => _subagentDepth;
        set
        {
            if (_subagentDepth == value) return;
            _subagentDepth = value;
            OnPropertyChanged();
            OnPropertyChanged(nameof(TitleMargin));
            OnPropertyChanged(nameof(SubagentToggleMargin));
        }
    }
    public System.Windows.Thickness TitleMargin => new(18 + 18 * Math.Min(SubagentDepth, 6), 0, 6, 0);
    public System.Windows.Thickness SubagentToggleMargin => new(18 * Math.Min(SubagentDepth, 6), 0, 0, 0);

    private bool _hasSubagents;
    public bool HasSubagents
    {
        get => _hasSubagents;
        set { if (_hasSubagents == value) return; _hasSubagents = value; OnPropertyChanged(); }
    }

    private bool _areSubagentsExpanded = true;
    public bool AreSubagentsExpanded
    {
        get => _areSubagentsExpanded;
        set
        {
            if (_areSubagentsExpanded == value) return;
            _areSubagentsExpanded = value;
            OnPropertyChanged();
            OnPropertyChanged(nameof(SubagentToggleLabel));
        }
    }
    public string SubagentToggleLabel => AreSubagentsExpanded ? "サブエージェントを折りたたむ" : "サブエージェントを展開する";

    private bool _isHiddenBySubagentCollapse;
    public bool IsHiddenBySubagentCollapse
    {
        get => _isHiddenBySubagentCollapse;
        set { if (_isHiddenBySubagentCollapse == value) return; _isHiddenBySubagentCollapse = value; OnPropertyChanged(); }
    }

    public string EditTitle { get; set; }

    public bool HasAutomation => Chat.HasAutomation;

    public bool HasEnabledAutomation => Chat.HasEnabledAutomation;

    public bool HasOnlyDisabledAutomations => Chat.HasAutomation && !Chat.HasEnabledAutomation;

    public bool HasHistoryWarning => HistoryWarningText.Length > 0;

    public string HistoryWarningText => Chat.MissingHistoryProvider switch
    {
        "openai" => "OpenAI側の履歴ファイルが見つかりません",
        "openai-api" => "OpenAI API側の履歴ファイルが見つかりません",
        "deepseek" => "DeepSeek側の履歴ファイルが見つかりません",
        _ => "",
    };

    private bool _isEditing;
    private bool _isArchiving;
    private bool _showDropBefore;
    private bool _showDropAfter;
    private bool _hasUnloadedHistory;
    private bool _isRunning;

    public bool IsEditing
    {
        get => _isEditing;
        set
        {
            if (_isEditing == value)
            {
                return;
            }
            _isEditing = value;
            OnPropertyChanged();
        }
    }

    public bool IsArchiving
    {
        get => _isArchiving;
        set
        {
            if (_isArchiving == value)
            {
                return;
            }
            _isArchiving = value;
            OnPropertyChanged();
            OnPropertyChanged(nameof(IsAvailable));
        }
    }

    public bool ShowDropAfter
    {
        get => _showDropAfter;
        set
        {
            if (_showDropAfter == value)
            {
                return;
            }
            _showDropAfter = value;
            OnPropertyChanged();
        }
    }

    public bool IsAvailable => !IsArchiving;

    public bool ShowDropBefore
    {
        get => _showDropBefore;
        set
        {
            if (_showDropBefore == value)
            {
                return;
            }
            _showDropBefore = value;
            OnPropertyChanged();
        }
    }

    public bool HasUnloadedHistory
    {
        get => _hasUnloadedHistory;
        set
        {
            if (_hasUnloadedHistory == value)
            {
                return;
            }
            _hasUnloadedHistory = value;
            OnPropertyChanged();
            OnPropertyChanged(nameof(ShowUnreadIndicator));
        }
    }

    public bool IsRunning
    {
        get => _isRunning;
        set
        {
            if (_isRunning == value)
            {
                return;
            }
            _isRunning = value;
            OnPropertyChanged();
            OnPropertyChanged(nameof(ShowUnreadIndicator));
        }
    }

    public bool ShowUnreadIndicator => HasUnloadedHistory && !IsRunning;

    public event PropertyChangedEventHandler? PropertyChanged;

    public void SetProject(ProjectDto project)
    {
        Project = project;
        OnPropertyChanged(nameof(Project));
    }

    public void SetTitle(string title)
    {
        Chat = Chat with { Title = title };
        EditTitle = title;
        OnPropertyChanged(nameof(Chat));
        OnPropertyChanged(nameof(Title));
        OnPropertyChanged(nameof(EditTitle));
    }

    public void SetChat(ChatDto chat)
    {
        var titleChanged = Chat.Title != chat.Title;
        var automationChanged = Chat.HasAutomation != chat.HasAutomation
            || Chat.HasEnabledAutomation != chat.HasEnabledAutomation;
        var historyWarningChanged = Chat.MissingHistoryProvider != chat.MissingHistoryProvider;
        Chat = chat;
        if (titleChanged)
        {
            EditTitle = chat.Title;
        }
        OnPropertyChanged(nameof(Chat));
        OnPropertyChanged(nameof(Title));
        if (automationChanged)
        {
            OnPropertyChanged(nameof(HasAutomation));
            OnPropertyChanged(nameof(HasEnabledAutomation));
            OnPropertyChanged(nameof(HasOnlyDisabledAutomations));
        }
        if (historyWarningChanged)
        {
            OnPropertyChanged(nameof(HasHistoryWarning));
            OnPropertyChanged(nameof(HistoryWarningText));
        }
        if (titleChanged)
        {
            OnPropertyChanged(nameof(EditTitle));
        }
    }

    public void SetAutomationState(bool hasAutomation, bool hasEnabledAutomation)
    {
        hasEnabledAutomation &= hasAutomation;
        if (Chat.HasAutomation == hasAutomation && Chat.HasEnabledAutomation == hasEnabledAutomation)
        {
            return;
        }
        Chat = Chat with { HasAutomation = hasAutomation, HasEnabledAutomation = hasEnabledAutomation };
        OnPropertyChanged(nameof(Chat));
        OnPropertyChanged(nameof(HasAutomation));
        OnPropertyChanged(nameof(HasEnabledAutomation));
        OnPropertyChanged(nameof(HasOnlyDisabledAutomations));
    }

    public void ResetEditTitle()
    {
        EditTitle = Title;
        OnPropertyChanged(nameof(EditTitle));
    }

    private void OnPropertyChanged([CallerMemberName] string? propertyName = null)
    {
        PropertyChanged?.Invoke(this, new PropertyChangedEventArgs(propertyName));
    }

    private static string DisplayTitle(string? value)
    {
        var text = string.Join(" ", (value ?? "").Split((char[]?)null, StringSplitOptions.RemoveEmptyEntries));
        if (string.IsNullOrWhiteSpace(text))
        {
            return "New Chat";
        }
        return text.Length > 80 ? text[..77].TrimEnd() + "..." : text;
    }
}
