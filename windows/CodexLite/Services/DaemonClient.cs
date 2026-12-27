using System.Diagnostics;
using System.Globalization;
using System.IO;
using System.Net;
using System.Net.Http;
using System.Net.Http.Json;
using System.Text;
using System.Text.Json;
using CodexLite.Models;

namespace CodexLite.Services;

public sealed class DaemonRequestException : InvalidOperationException
{
    private DaemonRequestException(HttpStatusCode statusCode, string code, string message, string responseBody)
        : base(message)
    {
        StatusCode = statusCode;
        Code = code;
        ResponseBody = responseBody;
    }

    public HttpStatusCode StatusCode { get; }
    public string Code { get; }
    public string ResponseBody { get; }

    public static DaemonRequestException FromResponse(HttpStatusCode statusCode, string responseBody)
    {
        var code = "daemon_request_failed";
        var message = responseBody;
        try
        {
            using var document = JsonDocument.Parse(responseBody);
            if (document.RootElement.TryGetProperty("error", out var error)
                && error.ValueKind == JsonValueKind.Object)
            {
                if (error.TryGetProperty("code", out var codeElement) && codeElement.ValueKind == JsonValueKind.String)
                {
                    code = codeElement.GetString() ?? code;
                }
                if (error.TryGetProperty("message", out var messageElement) && messageElement.ValueKind == JsonValueKind.String)
                {
                    message = messageElement.GetString() ?? message;
                }
            }
        }
        catch (JsonException)
        {
        }
        catch (InvalidOperationException)
        {
        }
        return new DaemonRequestException(statusCode, code, message, responseBody);
    }
}

public sealed class DaemonClient
{
    private static readonly TimeSpan DaemonReadyTimeout = TimeSpan.FromSeconds(180);
    private static readonly JsonSerializerOptions JsonOptions = new(JsonSerializerDefaults.Web);
    private HttpClient _http = CreateHttpClient();
    private readonly StringBuilder _daemonErrors = new();
    private Process? _daemonProcess;
    private Task<bool>? _daemonSharedDetach;
    private volatile bool _isClosing;
    private readonly SemaphoreSlim _daemonLifecycle = new(1, 1);

    public event Action<string>? StatusChanged;

    public string CodexHomeMode { get; set; } = "auto";
    public bool HasEndpoint => _http.BaseAddress is not null;

    public async Task<WslEnvironment> ResolveDefaultWslEnvironmentAsync(CancellationToken cancellationToken = default)
    {
        var startInfo = new ProcessStartInfo
        {
            FileName = "wsl.exe",
            UseShellExecute = false,
            RedirectStandardOutput = true,
            RedirectStandardError = true,
            CreateNoWindow = true
        };
        startInfo.ArgumentList.Add("--");
        startInfo.ArgumentList.Add("bash");
        // Do not use a login shell here. User startup files may run ssh-add and block on passphrase input.
        startInfo.ArgumentList.Add("-c");
        startInfo.ArgumentList.Add("printf '%s\\n%s\\n' \"$WSL_DISTRO_NAME\" \"$HOME\"");
        using var process = Process.Start(startInfo) ?? throw new InvalidOperationException("failed to inspect the default WSL environment");
        var distroName = (await process.StandardOutput.ReadLineAsync(cancellationToken))?.Trim();
        var homePath = (await process.StandardOutput.ReadLineAsync(cancellationToken))?.Trim();
        await process.WaitForExitAsync(cancellationToken);
        if (process.ExitCode != 0 || string.IsNullOrWhiteSpace(distroName) || string.IsNullOrWhiteSpace(homePath))
        {
            var error = await process.StandardError.ReadToEndAsync(cancellationToken);
            throw new InvalidOperationException($"既定のWSL環境を取得できませんでした。{error}");
        }
        return new WslEnvironment(distroName, homePath);
    }

    public async Task<HealthDto?> TryHealthAsync(CancellationToken cancellationToken = default)
    {
        try
        {
            return await _http.GetFromJsonAsync<HealthDto>("/health", JsonOptions, cancellationToken);
        }
        catch
        {
            return null;
        }
    }

    public async Task<HealthDto?> ProbeHealthAsync(CancellationToken cancellationToken = default)
    {
        var baseAddress = _http.BaseAddress;
        if (baseAddress is null)
        {
            return null;
        }

        try
        {
            using var client = CreateHttpClient();
            client.BaseAddress = baseAddress;
            return await client.GetFromJsonAsync<HealthDto>("/health", JsonOptions, cancellationToken);
        }
        catch
        {
            return null;
        }
    }

    public Task<SendReadinessDto?> PrepareSendAsync(string model, CancellationToken cancellationToken = default) =>
        PostAsync<SendReadinessDto>("/send/prepare", new { model }, cancellationToken);

    public async Task EnsureDaemonAsync(string distroName, CancellationToken cancellationToken = default)
    {
        await _daemonLifecycle.WaitAsync(cancellationToken);
        try
        {
            await EnsureDaemonCoreAsync(distroName, cancellationToken);
        }
        finally
        {
            _daemonLifecycle.Release();
        }
    }

    private async Task EnsureDaemonCoreAsync(string distroName, CancellationToken cancellationToken = default)
    {
        if (_isClosing)
            throw new OperationCanceledException("Codex Liteは終了処理中です。");
        if (_http.BaseAddress is not null && await TryHealthAsync(cancellationToken) is not null)
        {
            return;
        }
        cancellationToken.ThrowIfCancellationRequested();
        if (_http.BaseAddress is not null)
        {
            ResetHttpClient();
        }
        var previousProcess = _daemonProcess;
        _daemonProcess = null;
        await StopDaemonProcessAsync(previousProcess);
        if (_isClosing)
            throw new OperationCanceledException("Codex Liteは終了処理中です。");
        DaemonReady ready;
        _daemonProcess = StartDaemonProcess(distroName);
        try
        {
            ready = await ReadDaemonReadyAsync(_daemonProcess, cancellationToken);
        }
        catch
        {
            await StopDaemonProcessAsync(_daemonProcess);
            _daemonProcess = null;
            throw;
        }
        _daemonSharedDetach = ObserveDaemonSharedDetachAsync(_daemonProcess);
        _http.BaseAddress = new Uri($"http://{ready.Host}:{ready.Port}");

        var deadline = DateTimeOffset.UtcNow + TimeSpan.FromSeconds(20);
        while (DateTimeOffset.UtcNow < deadline)
        {
            using var attemptTimeout = new CancellationTokenSource(TimeSpan.FromSeconds(1));
            using var linked = CancellationTokenSource.CreateLinkedTokenSource(cancellationToken, attemptTimeout.Token);
            if (await TryHealthAsync(linked.Token) is not null)
            {
                return;
            }
            await Task.Delay(200, cancellationToken);
        }

        throw new InvalidOperationException("daemon did not become healthy within 20 seconds");
    }

    public async Task<bool> EnsureHealthyOrRestartAsync(string distroName, CancellationToken healthCheckCancellationToken = default)
    {
        await _daemonLifecycle.WaitAsync(healthCheckCancellationToken);
        try
        {
            if (_isClosing)
                return false;
            if (await ProbeHealthAsync(healthCheckCancellationToken) is not null)
            {
                return false;
            }
            healthCheckCancellationToken.ThrowIfCancellationRequested();

            var previousProcess = _daemonProcess;
            _daemonProcess = null;
            await StopDaemonProcessAsync(previousProcess);
            ResetHttpClient();
            await EnsureDaemonCoreAsync(distroName, healthCheckCancellationToken);
            return true;
        }
        finally
        {
            _daemonLifecycle.Release();
        }
    }

    public async Task ShutdownDaemonAsync(bool closingWindow = false)
    {
        if (closingWindow)
            _isClosing = true;
        await _daemonLifecycle.WaitAsync();
        try
        {
            var process = _daemonProcess;
            // Closing this launcher's stdin releases only this desktop's lease.
            if (process is not null)
            {
                if (!process.HasExited)
                {
                    await process.StandardInput.DisposeAsync();
                    // The owner can outlive its launcher lease only if another desktop
                    // keeps it alive. Otherwise wait for the owner/attached launcher to exit.
                    if (_daemonSharedDetach is null || !await _daemonSharedDetach)
                        await process.WaitForExitAsync();
                }
                process.Dispose();
            }
            _daemonProcess = null;
            _daemonSharedDetach = null;
            ResetHttpClient();
        }
        finally
        {
            _daemonLifecycle.Release();
        }
    }

    private static HttpClient CreateHttpClient() => new() { Timeout = TimeSpan.FromSeconds(35) };

    private void ResetHttpClient()
    {
        _http.Dispose();
        _http = CreateHttpClient();
    }

    private Process StartDaemonProcess(string distroName)
    {
        lock (_daemonErrors)
        {
            _daemonErrors.Clear();
        }
        var startInfo = InstallationProfile.IsWindowsOnly ? WindowsDaemonStartInfo() : WslDaemonStartInfo(distroName);
        var process = Process.Start(startInfo) ?? throw new InvalidOperationException("failed to start daemon process");
        process.ErrorDataReceived += (_, e) =>
        {
            if (e.Data is not null)
            {
                lock (_daemonErrors)
                {
                    _daemonErrors.AppendLine(e.Data);
                }
                PublishStatusForDaemonLine(e.Data);
                Debug.WriteLine(e.Data);
            }
        };
        process.BeginErrorReadLine();
        return process;
    }

    private static ProcessStartInfo WindowsDaemonStartInfo()
    {
        var directory = AppContext.BaseDirectory;
        var executable = Path.Combine(directory, "windows-python", "python.exe");
        if (!File.Exists(executable))
            throw new FileNotFoundException("Windows用の同梱Pythonが見つかりません。", executable);
        var state = Path.Combine(InstallationProfile.WindowsStateDirectory, "state");
        var info = new ProcessStartInfo
        {
            FileName = executable,
            WorkingDirectory = Path.Combine(directory, "daemon"),
            UseShellExecute = false, CreateNoWindow = true,
            RedirectStandardInput = true, RedirectStandardOutput = true, RedirectStandardError = true,
            StandardOutputEncoding = Encoding.UTF8, StandardErrorEncoding = Encoding.UTF8,
        };
        foreach (var key in info.Environment.Keys.Where(key => key.StartsWith("CODEX_LITE_", StringComparison.OrdinalIgnoreCase)).ToArray())
            info.Environment.Remove(key);
        foreach (var arg in new[] { "-s", "-E", "-X", "utf8", "-m", "codex_lite_daemon.main" })
            info.ArgumentList.Add(arg);
        info.Environment["CODEX_LITE_CONFIG"] = Path.Combine(state, "config.toml");
        info.Environment["CODEX_LITE_APP_DATA_DIR"] = state;
        info.Environment["CODEX_LITE_DATABASE"] = Path.Combine(state, "codex-lite.db");
        info.Environment["CODEX_LITE_RUN_LOG_DIR"] = Path.Combine(state, "runs");
        info.Environment["CODEX_LITE_CODEX_HOME"] = Path.Combine(state, "codex-local-metadata");
        info.Environment["CODEX_LITE_CODEX_SQLITE_HOME"] = Path.Combine(state, "codex-local-metadata", "sqlite");
        info.Environment["CODEX_LITE_WINDOWS_RUNTIME_CONFIG"] = Path.Combine(directory, "windows-only-runtime.json");
        info.Environment["CODEX_LITE_RUNNER"] = "app-server";
        info.Environment["CODEX_LITE_HOST"] = "127.0.0.1";
        info.Environment["CODEX_LITE_PORT"] = "0";
        info.Environment["CODEX_LITE_WSL_DISTRO"] = "";
        return info;
    }

    private ProcessStartInfo WslDaemonStartInfo(string distroName)
    {
        var windowsHome = Environment.GetFolderPath(Environment.SpecialFolder.UserProfile);
        var appDirectory = AppContext.BaseDirectory.TrimEnd(Path.DirectorySeparatorChar, Path.AltDirectorySeparatorChar);
        var daemonRunnerPath = Path.Combine(appDirectory, "run-daemon.sh");
        var daemonRootPath = Path.Combine(appDirectory, "daemon");
        if (!File.Exists(daemonRunnerPath))
        {
            throw new FileNotFoundException("bundled daemon runner was not found", daemonRunnerPath);
        }
        if (!Directory.Exists(daemonRootPath))
        {
            throw new DirectoryNotFoundException($"bundled daemon directory was not found: {daemonRootPath}");
        }

        var daemonRunnerWslPath = WindowsPathToWslPath(daemonRunnerPath, distroName);
        var daemonRootWslPath = WindowsPathToWslPath(daemonRootPath, distroName);
        var nativeConfigPath = WindowsPathToWslPath(Path.Combine(appDirectory, "windows-runtime.json"), distroName);
        var launchOptions = $"CODEX_LITE_PORT=0 CODEX_LITE_DAEMON_DIR={ShellQuote(daemonRootWslPath)} CODEX_LITE_WINDOWS_RUNTIME_CONFIG={ShellQuote(nativeConfigPath)} ";
        var command = InstallationProfile.IsIsolatedTrial
            ? "trial_home=\"$HOME/.local/share/codex-lite-native-trial/home\"; mkdir -p -- \"$trial_home\" || exit; "
                + "exec env -i HOME=\"$trial_home\" USER=\"$USER\" PATH=\"$PATH\" WSL_INTEROP=\"$WSL_INTEROP\" WSL_DISTRO_NAME=\"$WSL_DISTRO_NAME\" "
                + launchOptions + $"bash {ShellQuote(daemonRunnerWslPath)}"
            : CodexHomeExport(windowsHome)
                + launchOptions + $"exec bash {ShellQuote(daemonRunnerWslPath)}";
        var startInfo = new ProcessStartInfo
        {
            FileName = "wsl.exe",
            UseShellExecute = false,
            RedirectStandardInput = true,
            RedirectStandardOutput = true,
            RedirectStandardError = true,
            StandardOutputEncoding = Encoding.UTF8,
            StandardErrorEncoding = Encoding.UTF8,
            CreateNoWindow = true
        };
        startInfo.ArgumentList.Add("-d");
        startInfo.ArgumentList.Add(distroName);
        // The default WSL shell would expand $trial_home before the inner Bash assigns it.
        startInfo.ArgumentList.Add(InstallationProfile.IsIsolatedTrial ? "--exec" : "--");
        startInfo.ArgumentList.Add("bash");
        // The daemon itself must start without login-shell side effects. Codex child process env is captured separately.
        startInfo.ArgumentList.Add("-c");
        startInfo.ArgumentList.Add(command);

        return startInfo;
    }

    private string CodexHomeExport(string windowsHome)
    {
        var mode = CodexHomeMode is "windows" or "wsl" ? CodexHomeMode : "auto";
        if (string.IsNullOrWhiteSpace(windowsHome))
        {
            return "";
        }

        var windowsCodexHome = Path.Combine(windowsHome, ".codex");
        var useWindows = mode == "windows" || (mode == "auto" && Directory.Exists(windowsCodexHome));
        return useWindows
            ? $"CODEX_LITE_CODEX_HOME=$(wslpath -u {ShellQuote(windowsCodexHome)}); export CODEX_LITE_CODEX_HOME; "
            : "";
    }

    private static string ShellQuote(string value) => $"'{value.Replace("'", "'\\''")}'";

    private static string WindowsPathToWslPath(string path, string distroName)
    {
        var normalized = Path.GetFullPath(path).Replace('\\', '/');
        var wslLocalhostPrefix = $"//wsl.localhost/{distroName}/";
        var wslLegacyPrefix = $"//wsl$/{distroName}/";
        if (normalized.StartsWith(wslLocalhostPrefix, StringComparison.OrdinalIgnoreCase))
        {
            return "/" + normalized[wslLocalhostPrefix.Length..];
        }
        if (normalized.StartsWith(wslLegacyPrefix, StringComparison.OrdinalIgnoreCase))
        {
            return "/" + normalized[wslLegacyPrefix.Length..];
        }
        if (normalized.Length >= 3 && char.IsAsciiLetter(normalized[0]) && normalized[1] == ':' && normalized[2] == '/')
        {
            return $"/mnt/{char.ToLowerInvariant(normalized[0])}/{normalized[3..]}";
        }
        throw new InvalidOperationException($"cannot convert daemon path to WSL path: {path}");
    }

    private async Task<DaemonReady> ReadDaemonReadyAsync(Process process, CancellationToken cancellationToken)
    {
        using var timeout = new CancellationTokenSource(DaemonReadyTimeout);
        using var linked = CancellationTokenSource.CreateLinkedTokenSource(cancellationToken, timeout.Token);
        var timedOut = false;
        try
        {
            while (!linked.IsCancellationRequested)
            {
                var line = await process.StandardOutput.ReadLineAsync(linked.Token);
                if (line is null)
                {
                    break;
                }

                if (TryParseReady(line, out var ready))
                {
                    return ready;
                }

                lock (_daemonErrors)
                {
                    _daemonErrors.AppendLine(line);
                }
                PublishStatusForDaemonLine(line);
            }
        }
        catch (OperationCanceledException) when (timeout.IsCancellationRequested && !cancellationToken.IsCancellationRequested)
        {
            timedOut = true;
        }

        lock (_daemonErrors)
        {
            throw new InvalidOperationException(DaemonStartupError.Format(timedOut, DaemonReadyTimeout, _daemonErrors.ToString()));
        }
    }

    private static async Task<bool> ObserveDaemonSharedDetachAsync(Process process)
    {
        try
        {
            while (await process.StandardOutput.ReadLineAsync() is { } line)
            {
                if (line == "codex-lite-daemon:lease-released-shared")
                    return true;
            }
        }
        catch (ObjectDisposedException)
        {
        }
        catch (IOException)
        {
        }
        return false;
    }

    private void PublishStatusForDaemonLine(string line)
    {
        var status = DaemonStatusFromLine(line);
        if (status is not null)
        {
            StatusChanged?.Invoke(status);
        }
    }

    private static string? DaemonStatusFromLine(string line)
    {
        if (line.Contains("codex-lite-daemon-setup:start", StringComparison.Ordinal))
        {
            return "初期設定中...";
        }
        if (line.Contains("codex-lite-daemon-setup:finish", StringComparison.Ordinal))
        {
            return "デーモンを起動中...";
        }
        return IsPipSetupLine(line) ? "初期設定中..." : null;
    }

    private static bool IsPipSetupLine(string line)
    {
        return line.Contains("Requirement already satisfied", StringComparison.OrdinalIgnoreCase)
            || line.Contains("Collecting ", StringComparison.OrdinalIgnoreCase)
            || line.Contains("Installing ", StringComparison.OrdinalIgnoreCase)
            || line.Contains("Building wheel", StringComparison.OrdinalIgnoreCase)
            || line.Contains("Building wheels", StringComparison.OrdinalIgnoreCase)
            || line.Contains("Preparing metadata", StringComparison.OrdinalIgnoreCase)
            || line.Contains("Getting requirements", StringComparison.OrdinalIgnoreCase)
            || line.Contains("Successfully installed", StringComparison.OrdinalIgnoreCase)
            || line.Contains("Processing ", StringComparison.OrdinalIgnoreCase);
    }

    private static async Task StopDaemonProcessAsync(Process? process)
    {
        if (process is null || process.HasExited)
        {
            return;
        }

        try
        {
            await process.StandardInput.DisposeAsync();
            using var timeout = new CancellationTokenSource(TimeSpan.FromSeconds(5));
            await process.WaitForExitAsync(timeout.Token);
        }
        catch (OperationCanceledException)
        {
            // The owner remains alive while another desktop holds a lease.
            // Never kill its process tree (including other desktops' runs).
            Debug.WriteLine("Daemon client stdin closed; shared daemon or graceful shutdown is still active.");
        }
        finally
        {
            process.Dispose();
        }
    }

    private static bool TryParseReady(string line, out DaemonReady ready)
    {
        try
        {
            var message = JsonSerializer.Deserialize<DaemonReadyMessage>(line, JsonOptions);
            if (message?.Event == "ready" && !string.IsNullOrWhiteSpace(message.Host) && message.Port > 0)
            {
                ready = new DaemonReady(message.Host, message.Port);
                return true;
            }
        }
        catch (JsonException)
        {
        }

        ready = default;
        return false;
    }

    public Task<List<ProjectDto>?> ListProjectsAsync(CancellationToken cancellationToken = default) =>
        _http.GetFromJsonAsync<List<ProjectDto>>("/projects", JsonOptions, cancellationToken);

    public Task<List<ProjectCandidateDto>?> ListProjectCandidatesAsync(CancellationToken cancellationToken = default) =>
        _http.GetFromJsonAsync<List<ProjectCandidateDto>>("/project-candidates", JsonOptions, cancellationToken);

    public async Task<UsageCapacityDto?> GetUsageCapacityAsync(string provider, CancellationToken cancellationToken = default)
    {
        using var response = await _http.GetAsync($"/usage/capacity?provider={Uri.EscapeDataString(provider)}", cancellationToken);
        if (!response.IsSuccessStatusCode)
        {
            throw DaemonRequestException.FromResponse(response.StatusCode, await response.Content.ReadAsStringAsync(cancellationToken));
        }
        return await response.Content.ReadFromJsonAsync<UsageCapacityDto>(JsonOptions, cancellationToken);
    }

    public Task<OpenCodeUsageDto?> GetOpenCodeUsageAsync(string projectId, CancellationToken cancellationToken = default) =>
        _http.GetFromJsonAsync<OpenCodeUsageDto>($"/projects/{Uri.EscapeDataString(projectId)}/usage/opencode", JsonOptions, cancellationToken);

    public Task<List<ProjectDto>?> ImportProjectCandidatesAsync(IEnumerable<string> paths, CancellationToken cancellationToken = default) =>
        PostAsync<List<ProjectDto>>("/project-candidates/import", new { paths }, cancellationToken);

    public Task SetRemoteSyncPriorityAsync(string? selectedProjectId, string? selectedChatId, IEnumerable<string> projectOrder, IReadOnlyDictionary<string, IEnumerable<string>> chatOrder, CancellationToken cancellationToken = default) =>
        PostAsync<object>("/remote/v1/sync-priority", new { selectedProjectId, selectedChatId, projectOrder, chatOrder }, cancellationToken);

    public Task<ProjectDto?> CreateProjectAsync(string path, string? name, CancellationToken cancellationToken = default) =>
        PostAsync<ProjectDto>("/projects", new { path, name }, cancellationToken);

    public Task<ProjectDto?> RenameProjectAsync(string projectId, string name, CancellationToken cancellationToken = default) =>
        PatchAsync<ProjectDto>($"/projects/{projectId}", new { name }, cancellationToken);

    public Task<ProjectDto?> RelocateProjectAsync(string projectId, string parentPath, string directoryName, CancellationToken cancellationToken = default) =>
        PostAsync<ProjectDto>($"/projects/{projectId}/relocate", new { parentPath, directoryName }, cancellationToken);

    public async Task DeleteProjectAsync(string projectId, CancellationToken cancellationToken = default)
    {
        using var response = await _http.DeleteAsync($"/projects/{projectId}", cancellationToken);
        if (!response.IsSuccessStatusCode)
        {
            throw new InvalidOperationException(await response.Content.ReadAsStringAsync(cancellationToken));
        }
    }

    public Task<List<ChatDto>?> ListChatsAsync(string projectId, bool sync = false, CancellationToken cancellationToken = default) =>
        _http.GetFromJsonAsync<List<ChatDto>>($"/projects/{projectId}/chats?sync={sync.ToString().ToLowerInvariant()}&includeHistoryStatus=true", JsonOptions, cancellationToken);

    public Task<ChatDto?> CreateChatAsync(string projectId, string title, CancellationToken cancellationToken = default) =>
        PostAsync<ChatDto>($"/projects/{projectId}/chats", new { title }, cancellationToken);

    public Task<ChatDto?> CreateChatAsync(string projectId, string title, string permissionProfile, string approvalPolicy, string model, string reasoningEffort, string approvalsReviewer = "user", CancellationToken cancellationToken = default, bool windowsExecution = false, string? windowsModel = null, string? windowsEffort = null) =>
        PostAsync<ChatDto>($"/projects/{projectId}/chats", new { title, permissionProfile, approvalPolicy, approvalsReviewer, model, reasoningEffort, windowsExecution, windowsModel, windowsEffort }, cancellationToken);

    public Task<ChatDto?> RenameChatAsync(string projectId, string chatId, string title, CancellationToken cancellationToken = default) =>
        PatchAsync<ChatDto>($"/projects/{projectId}/chats/{chatId}", new { title }, cancellationToken);

    public Task<ChatDto?> ArchiveChatAsync(string projectId, string chatId, CancellationToken cancellationToken = default) =>
        PostAsync<ChatDto>($"/projects/{projectId}/chats/{chatId}/archive", new { }, cancellationToken);

    public Task<MessagePostResult?> StartHandoffPreviewAsync(string projectId, string chatId, string requestId, CancellationToken cancellationToken = default) =>
        PostAsync<MessagePostResult>($"/projects/{projectId}/chats/{chatId}/handoff/preview", new { requestId }, cancellationToken);

    public async Task<HandoffPreviewDto?> GetHandoffPreviewAsync(string projectId, string chatId, CancellationToken cancellationToken = default)
    {
        using var response = await _http.GetAsync($"/projects/{projectId}/chats/{chatId}/handoff/preview", cancellationToken);
        if (!response.IsSuccessStatusCode)
        {
            throw DaemonRequestException.FromResponse(response.StatusCode, await response.Content.ReadAsStringAsync(cancellationToken));
        }
        return await response.Content.ReadFromJsonAsync<HandoffPreviewDto>(JsonOptions, cancellationToken);
    }

    public Task<MessagePostResult?> ConfirmHandoffAsync(string projectId, string chatId, string previewRunId, string action, string requestId, CancellationToken cancellationToken = default) =>
        PostAsync<MessagePostResult>($"/projects/{projectId}/chats/{chatId}/handoff/confirm", new { previewRunId, action, requestId }, cancellationToken);

    public Task<ChatHistorySizeDto?> GetChatHistorySizeAsync(string projectId, string chatId, CancellationToken cancellationToken = default) =>
        _http.GetFromJsonAsync<ChatHistorySizeDto>($"/projects/{projectId}/chats/{chatId}/history-size", JsonOptions, cancellationToken);

    public Task<List<ArchivedHistoryDto>?> ListArchivedHistoriesAsync(string projectId, CancellationToken cancellationToken = default) =>
        _http.GetFromJsonAsync<List<ArchivedHistoryDto>>($"/projects/{projectId}/archived-histories", JsonOptions, cancellationToken);

    public Task<DeletedHistoryDto?> DeleteArchivedHistoryAsync(string projectId, string chatId, CancellationToken cancellationToken = default) =>
        ChangeStoredHistoryAsync<DeletedHistoryDto>($"/projects/{projectId}/archived-histories/{chatId}/delete", cancellationToken);

    public Task RestoreArchivedHistoryAsync(string projectId, string chatId, CancellationToken cancellationToken = default) =>
        ChangeStoredHistoryAsync<ChatDto>($"/projects/{projectId}/archived-histories/{chatId}/restore", cancellationToken);

    public Task<DeletedHistoryDto?> DeleteChatPermanentlyAsync(string projectId, string chatId, CancellationToken cancellationToken = default) =>
        ChangeStoredHistoryAsync<DeletedHistoryDto>($"/projects/{projectId}/chats/{chatId}/permanent-delete", cancellationToken);

    public Task<ChatSubagentTargetsDto?> GetChatSubagentTargetsAsync(string projectId, string chatId, CancellationToken cancellationToken = default) =>
        _http.GetFromJsonAsync<ChatSubagentTargetsDto>($"/projects/{Uri.EscapeDataString(projectId)}/chats/{Uri.EscapeDataString(chatId)}/subagents", JsonOptions, cancellationToken);

    public Task<ChatSubagentChangeDto?> ChangeChatSubagentsAsync(string projectId, string chatId, bool delete, IReadOnlyList<string> expectedIds, CancellationToken cancellationToken = default) =>
        ChangeStoredHistoryAsync<ChatSubagentChangeDto>(
            $"/projects/{Uri.EscapeDataString(projectId)}/chats/{Uri.EscapeDataString(chatId)}/subagents/{(delete ? "delete" : "archive")}", cancellationToken, new { expectedIds });

    private async Task<T?> ChangeStoredHistoryAsync<T>(string path, CancellationToken cancellationToken, object? body = null)
    {
        // One chat may contain several native threads, each with its own delete deadline.
        using var client = new HttpClient { BaseAddress = _http.BaseAddress, Timeout = TimeSpan.FromMinutes(8) };
        return await PostAsync<T>(path, body ?? new { }, cancellationToken, client);
    }

    public Task<AppSettingsDto?> GetChatSettingsAsync(string projectId, string chatId, CancellationToken cancellationToken = default) =>
        _http.GetFromJsonAsync<AppSettingsDto>($"/projects/{projectId}/chats/{chatId}/settings", JsonOptions, cancellationToken);

    public Task<AppSettingsDto?> UpdateChatSettingsAsync(string projectId, string chatId, string permissionProfile, string approvalPolicy, string model, string reasoningEffort, string approvalsReviewer = "user", CancellationToken cancellationToken = default) =>
        PatchAsync<AppSettingsDto>($"/projects/{projectId}/chats/{chatId}/settings", new { permissionProfile, approvalPolicy, approvalsReviewer, model, reasoningEffort }, cancellationToken);

    public Task<WindowsExecutionDto?> UpdateWindowsExecutionAsync(string projectId, string chatId, bool enabled, string model, string reasoningEffort) =>
        PatchAsync<WindowsExecutionDto>($"/projects/{projectId}/chats/{chatId}/windows-execution", new { enabled, model, reasoningEffort }, CancellationToken.None);

    public Task<List<AutomationDto>?> ListAutomationsAsync(string projectId, string chatId, CancellationToken cancellationToken = default) =>
        _http.GetFromJsonAsync<List<AutomationDto>>($"/projects/{projectId}/chats/{chatId}/automations", JsonOptions, cancellationToken);

    public Task<AutomationDto?> CreateAutomationAsync(string projectId, string chatId, string name, string prompt, string scheduleKind, int scheduleValue, bool enabled, AutomationWindowInput window, string executionEnvironment, CancellationToken cancellationToken = default) =>
        PostAsync<AutomationDto>($"/projects/{projectId}/chats/{chatId}/automations",
            AutomationEditPayload(name, prompt, scheduleKind, scheduleValue, enabled, window, executionEnvironment), cancellationToken);

    public Task<AutomationDto?> UpdateAutomationAsync(string projectId, string chatId, string automationId, bool enabled, CancellationToken cancellationToken = default) =>
        PatchAsync<AutomationDto>($"/projects/{projectId}/chats/{chatId}/automations/{automationId}", new { enabled }, cancellationToken);

    public Task<AutomationDto?> UpdateAutomationAsync(string projectId, string chatId, string automationId, string name, string prompt, string scheduleKind, int scheduleValue, bool enabled, AutomationWindowInput window, string executionEnvironment, CancellationToken cancellationToken = default) =>
        PatchAsync<AutomationDto>($"/projects/{projectId}/chats/{chatId}/automations/{automationId}",
            AutomationEditPayload(name, prompt, scheduleKind, scheduleValue, enabled, window, executionEnvironment), cancellationToken);

    private static object AutomationEditPayload(string name, string prompt, string scheduleKind, int scheduleValue,
        bool enabled, AutomationWindowInput window, string executionEnvironment) =>
        new { name, prompt, schedule_kind = scheduleKind, interval_minutes = scheduleValue, enabled,
            weekdays = window.Weekdays, start_minute = window.StartMinute, end_minute = window.EndMinute,
            execution_environment = executionEnvironment };

    public Task<AutomationRunResultDto?> RunAutomationNowAsync(string projectId, string chatId, string automationId, CancellationToken cancellationToken = default) =>
        PostAsync<AutomationRunResultDto>($"/projects/{projectId}/chats/{chatId}/automations/{automationId}/run", new { }, cancellationToken);

    public async Task DeleteAutomationAsync(string projectId, string chatId, string automationId, CancellationToken cancellationToken = default)
    {
        using var response = await _http.DeleteAsync($"/projects/{projectId}/chats/{chatId}/automations/{automationId}", cancellationToken);
        if (!response.IsSuccessStatusCode)
        {
            throw new InvalidOperationException(await response.Content.ReadAsStringAsync(cancellationToken));
        }
    }

    public async Task DeleteChatAsync(string projectId, string chatId, CancellationToken cancellationToken = default)
    {
        using var response = await _http.DeleteAsync($"/projects/{projectId}/chats/{chatId}", cancellationToken);
        if (!response.IsSuccessStatusCode)
        {
            throw new InvalidOperationException(await response.Content.ReadAsStringAsync(cancellationToken));
        }
    }

    public Task<List<MessageDto>?> ListMessagesAsync(string projectId, string chatId, CancellationToken cancellationToken = default) =>
        _http.GetFromJsonAsync<List<MessageDto>>($"/projects/{projectId}/chats/{chatId}/messages", JsonOptions, cancellationToken);

    public Task<List<string>?> ListInputHistoryAsync(string projectId, string chatId, CancellationToken cancellationToken = default) =>
        _http.GetFromJsonAsync<List<string>>($"/projects/{projectId}/chats/{chatId}/input-history", JsonOptions, cancellationToken);

    public Task<MessagePageDto?> ListMessagePageAsync(string projectId, string chatId, int limit, string? beforeCreatedAt = null, string? beforeId = null, CancellationToken cancellationToken = default)
    {
        var path = $"/projects/{projectId}/chats/{chatId}/messages/page?limit={limit}";
        if (!string.IsNullOrWhiteSpace(beforeCreatedAt))
        {
            path += $"&before_created_at={Uri.EscapeDataString(beforeCreatedAt)}";
        }
        if (!string.IsNullOrWhiteSpace(beforeId))
        {
            path += $"&before_id={Uri.EscapeDataString(beforeId)}";
        }
        return _http.GetFromJsonAsync<MessagePageDto>(path, JsonOptions, cancellationToken);
    }

    public Task<MessagePostResult?> SendMessageAsync(string projectId, string chatId, string content, IReadOnlyList<MessageAttachmentDto>? attachments = null, CancellationToken cancellationToken = default, string? requestId = null, string? followupRunId = null, string? model = null, string? reasoningEffort = null) =>
        PostAsync<MessagePostResult>($"/projects/{projectId}/chats/{chatId}/messages", new { content, requestId, followupRunId, model, reasoningEffort, attachments = NormalizeAttachmentPaths(attachments) }, cancellationToken);

    public Task<MessagePostResult?> GetSubmissionReceiptAsync(string projectId, string chatId, string requestId, CancellationToken cancellationToken = default) =>
        _http.GetFromJsonAsync<MessagePostResult>($"/projects/{projectId}/chats/{chatId}/submissions/{Uri.EscapeDataString(requestId)}", JsonOptions, cancellationToken);

    public Task<RunDto?> CancelRunAsync(string runId, CancellationToken cancellationToken = default) =>
        PostAsync<RunDto>($"/runs/{runId}/cancel", new { }, cancellationToken);

    public Task<AppRestartPreparationDto?> PrepareRunsForAppRestartAsync(CancellationToken cancellationToken = default) =>
        PostAsync<AppRestartPreparationDto>("/runs/prepare-app-restart", new { }, cancellationToken);

    public Task<AppRestartResumeDto?> ResumeRunsAfterAppRestartAsync(CancellationToken cancellationToken = default) =>
        PostAsync<AppRestartResumeDto>("/runs/resume-after-app-restart", new { }, cancellationToken);

    public Task<RunDto?> GetRunAsync(string runId, CancellationToken cancellationToken = default) =>
        _http.GetFromJsonAsync<RunDto>($"/runs/{runId}", JsonOptions, cancellationToken);

    public Task<MessageDto?> GetRunConclusionAsync(string runId, CancellationToken cancellationToken = default) =>
        _http.GetFromJsonAsync<MessageDto>($"/runs/{runId}/conclusion", JsonOptions, cancellationToken);

    public async Task<IReadOnlyList<MessageDto>> ListRunConclusionsAsync(string runId, CancellationToken cancellationToken = default) =>
        await _http.GetFromJsonAsync<List<MessageDto>>($"/runs/{runId}/conclusions", JsonOptions, cancellationToken) ?? [];

    public Task<RemoteCatalogRevisionDto?> GetRemoteCatalogRevisionAsync(CancellationToken cancellationToken = default) =>
        _http.GetFromJsonAsync<RemoteCatalogRevisionDto>("/remote/v1/catalog-revision", JsonOptions, cancellationToken);

    public Task<RemoteCatalogRevisionDto?> WaitRemoteCatalogRevisionAsync(long afterRevision, CancellationToken cancellationToken = default) =>
        _http.GetFromJsonAsync<RemoteCatalogRevisionDto>($"/remote/v1/catalog-revision/wait?after={afterRevision.ToString(CultureInfo.InvariantCulture)}", JsonOptions, cancellationToken);

    public async Task<IReadOnlyList<RunDto>> ListActiveRunsAsync(string? projectId = null, string? chatId = null, CancellationToken cancellationToken = default)
    {
        var path = "/runs";
        if (!string.IsNullOrWhiteSpace(projectId) && !string.IsNullOrWhiteSpace(chatId))
        {
            path += $"?project_id={Uri.EscapeDataString(projectId)}&chat_id={Uri.EscapeDataString(chatId)}";
        }
        return await _http.GetFromJsonAsync<List<RunDto>>(path, JsonOptions, cancellationToken) ?? [];
    }

    public Task<RunDto?> ResolveRunApprovalAsync(string runId, string requestId, string decision, CancellationToken cancellationToken = default) =>
        PostAsync<RunDto>($"/runs/{runId}/approval", new { requestId, decision }, cancellationToken);

    private static IReadOnlyList<MessageAttachmentDto> NormalizeAttachmentPaths(IReadOnlyList<MessageAttachmentDto>? attachments)
    {
        return (attachments ?? Array.Empty<MessageAttachmentDto>())
            .Select(attachment => attachment with { Path = AttachmentPathToWsl(attachment.Path) })
            .ToArray();
    }

    private static string AttachmentPathToWsl(string path)
    {
        if (InstallationProfile.IsWindowsOnly)
            return path;
        var normalized = (path ?? "").Replace('\\', '/');
        const string wslLocalhostPrefix = "//wsl.localhost/";
        const string wslLegacyPrefix = "//wsl$/";
        if (normalized.StartsWith(wslLocalhostPrefix, StringComparison.OrdinalIgnoreCase))
        {
            return StripWslUncDistro(normalized[wslLocalhostPrefix.Length..]);
        }
        if (normalized.StartsWith(wslLegacyPrefix, StringComparison.OrdinalIgnoreCase))
        {
            return StripWslUncDistro(normalized[wslLegacyPrefix.Length..]);
        }
        if (normalized.Length >= 3 && char.IsAsciiLetter(normalized[0]) && normalized[1] == ':' && normalized[2] == '/')
        {
            return $"/mnt/{char.ToLowerInvariant(normalized[0])}/{normalized[3..]}";
        }
        return normalized;
    }

    private static string StripWslUncDistro(string distroAndPath)
    {
        var slashIndex = distroAndPath.IndexOf('/');
        return slashIndex < 0 ? "/" : "/" + distroAndPath[(slashIndex + 1)..];
    }

    public Task<FileListDto?> ListFilesAsync(string projectId, string path, CancellationToken cancellationToken = default) =>
        _http.GetFromJsonAsync<FileListDto>($"/projects/{projectId}/files?path={Uri.EscapeDataString(path)}", JsonOptions, cancellationToken);

    public async Task<FileListDto?> CheckFileListAsync(string projectId, string path, string revision, CancellationToken cancellationToken)
    {
        using var response = await _http.GetAsync($"/projects/{projectId}/files?path={Uri.EscapeDataString(path)}&known_revision={Uri.EscapeDataString(revision)}", cancellationToken);
        if (response.StatusCode == HttpStatusCode.NotFound)
        {
            return new FileListDto(path, "missing", revision == "missing" ? null : []);
        }
        response.EnsureSuccessStatusCode();
        return await response.Content.ReadFromJsonAsync<FileListDto>(JsonOptions, cancellationToken);
    }

    public Task<FileContentDto?> ReadFileAsync(string projectId, string path, CancellationToken cancellationToken = default) =>
        _http.GetFromJsonAsync<FileContentDto>($"/projects/{projectId}/files/content?path={Uri.EscapeDataString(path)}", JsonOptions, cancellationToken);

    public Task<FileMetadataDto?> ReadFileMetadataAsync(string projectId, string path, CancellationToken cancellationToken = default) =>
        _http.GetFromJsonAsync<FileMetadataDto>($"/projects/{projectId}/files/metadata?path={Uri.EscapeDataString(path)}", JsonOptions, cancellationToken);

    public Task<byte[]> ReadImageAsync(string projectId, string path, CancellationToken cancellationToken = default) =>
        _http.GetByteArrayAsync($"/projects/{projectId}/files/image?path={Uri.EscapeDataString(path)}", cancellationToken);

    public Task<string> GetDiagnosticsJsonAsync(CancellationToken cancellationToken = default) =>
        _http.GetStringAsync("/diagnostics", cancellationToken);

    public Task<AppSettingsDto?> GetSettingsAsync(CancellationToken cancellationToken = default) =>
        _http.GetFromJsonAsync<AppSettingsDto>("/settings", JsonOptions, cancellationToken);

    public Task<WindowsProvidersDto?> GetWindowsProvidersAsync() =>
        _http.GetFromJsonAsync<WindowsProvidersDto>("/models/windows/providers", JsonOptions);

    public async Task<ModelListDto?> GetWindowsModelsAsync(string provider)
    {
        using var response = await _http.GetAsync($"/models/windows?provider={Uri.EscapeDataString(provider)}");
        if (!response.IsSuccessStatusCode)
            throw DaemonRequestException.FromResponse(response.StatusCode, await response.Content.ReadAsStringAsync());
        return await response.Content.ReadFromJsonAsync<ModelListDto>(JsonOptions);
    }

    public Task<ModelListDto?> GetModelsAsync(CancellationToken cancellationToken = default) =>
        _http.GetFromJsonAsync<ModelListDto>("/models", JsonOptions, cancellationToken);

    public Task<AppSettingsDto?> UpdateSettingsAsync(string permissionProfile, string approvalPolicy, string model, string reasoningEffort = "", string approvalsReviewer = "user", CancellationToken cancellationToken = default) =>
        PatchAsync<AppSettingsDto>("/settings", new { permissionProfile, approvalPolicy, approvalsReviewer, model, reasoningEffort }, cancellationToken);

    public async IAsyncEnumerable<SseEvent> StreamRunEventsAsync(string runId, long? afterSequence = null, [System.Runtime.CompilerServices.EnumeratorCancellation] CancellationToken cancellationToken = default)
    {
        var path = afterSequence is null ? $"/runs/{runId}/events" : $"/runs/{runId}/events?after={afterSequence.Value}";
        using var response = await _http.GetAsync(path, HttpCompletionOption.ResponseHeadersRead, cancellationToken);
        response.EnsureSuccessStatusCode();
        await using var stream = await response.Content.ReadAsStreamAsync(cancellationToken);
        using var reader = new StreamReader(stream, Encoding.UTF8);
        string? eventName = null;
        string? data = null;
        long eventSequence = 0;
        while (!cancellationToken.IsCancellationRequested)
        {
            var line = await reader.ReadLineAsync(cancellationToken);
            if (line is null)
            {
                break;
            }
            if (string.IsNullOrEmpty(line))
            {
                if (eventName is not null && data is not null)
                {
                    yield return new SseEvent(eventName, data, eventSequence);
                }
                eventName = null;
                data = null;
                eventSequence = 0;
                continue;
            }
            if (line.StartsWith("id: ", StringComparison.Ordinal))
            {
                long.TryParse(line[4..], NumberStyles.Integer, CultureInfo.InvariantCulture, out eventSequence);
            }
            else if (line.StartsWith("event: ", StringComparison.Ordinal))
            {
                eventName = line[7..];
            }
            else if (line.StartsWith("data: ", StringComparison.Ordinal))
            {
                data = line[6..];
            }
        }
    }

    private async Task<T?> PostAsync<T>(string path, object body, CancellationToken cancellationToken, HttpClient? client = null)
    {
        using var response = await (client ?? _http).PostAsJsonAsync(path, body, JsonOptions, cancellationToken);
        if (!response.IsSuccessStatusCode)
        {
            var text = await response.Content.ReadAsStringAsync(cancellationToken);
            throw DaemonRequestException.FromResponse(response.StatusCode, text);
        }
        return await response.Content.ReadFromJsonAsync<T>(JsonOptions, cancellationToken);
    }

    private async Task<T?> PatchAsync<T>(string path, object body, CancellationToken cancellationToken)
    {
        using var response = await _http.PatchAsJsonAsync(path, body, JsonOptions, cancellationToken);
        if (!response.IsSuccessStatusCode)
        {
            var text = await response.Content.ReadAsStringAsync(cancellationToken);
            throw new InvalidOperationException(text);
        }
        return await response.Content.ReadFromJsonAsync<T>(JsonOptions, cancellationToken);
    }
}

public sealed record WslEnvironment(string DistroName, string HomePath);

internal readonly record struct DaemonReady(string Host, int Port);

internal sealed record DaemonReadyMessage(string Event, string Host, int Port);
