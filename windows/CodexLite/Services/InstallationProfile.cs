using System.Diagnostics;
using System.IO;
using System.Text;
using Microsoft.Win32;

namespace CodexLite.Services;

internal static class InstallationProfile
{
    public static bool IsIsolatedTrial { get; } =
        File.Exists(Path.Combine(AppContext.BaseDirectory, "isolated-trial"));

    public static bool IsWindowsOnly => WindowsOnly.Value;
    private static readonly bool HasWindowsOnlyMarker = File.Exists(Path.Combine(AppContext.BaseDirectory, "windows-only"));
    private static readonly Lazy<bool> WindowsOnly = new(() =>
        SelectWindowsOnly(Environment.GetCommandLineArgs().Contains("--wsl", StringComparer.OrdinalIgnoreCase),
            HasWindowsOnlyMarker, HasWslDistribution));

    public static string WindowsStateDirectory => Path.Combine(
        Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData),
        IsWindowsOnly ? IsIsolatedTrial && !HasWindowsOnlyMarker ? "CodexLiteNativeTrialWindows" : "CodexLiteWindows"
            : IsIsolatedTrial ? "CodexLiteNativeTrial" : "CodexLite");

    internal static bool SelectWindowsOnly(bool forceWsl, bool forceWindows, Func<bool> hasWslDistribution) =>
        !forceWsl && (forceWindows || !hasWslDistribution());

    private static bool HasWslDistribution()
    {
        // The Windows inbox wsl.exe may be an installer stub. Do not run it
        // on a machine/user without a registered default distribution.
        using var registration = Registry.CurrentUser.OpenSubKey(@"Software\Microsoft\Windows\CurrentVersion\Lxss");
        if (registration?.GetValue("DefaultDistribution") is not string defaultId || !Guid.TryParse(defaultId, out _))
            return false;
        using var distribution = registration.OpenSubKey(defaultId);
        if (distribution?.GetValue("DistributionName") is not string { Length: > 0 })
            throw new InvalidOperationException("既定のWSLディストリビューションの登録が見つかりません。");
        var executable = Path.Combine(Environment.SystemDirectory, "wsl.exe");
        if (!File.Exists(executable))
            throw new FileNotFoundException("既定のWSL環境は設定済みですが、wsl.exe が見つかりません。", executable);
        var start = new ProcessStartInfo(executable)
        {
            UseShellExecute = false, CreateNoWindow = true,
            RedirectStandardOutput = true, RedirectStandardError = true,
        };
        start.ArgumentList.Add("--status");
        // Ask WSL for UTF-8 when supported; older versions can emit UTF-16LE.
        start.Environment["WSL_UTF8"] = "1";
        using var process = Process.Start(start) ?? throw new InvalidOperationException("WSLの確認を開始できませんでした。");
        using var stdout = new MemoryStream();
        using var stderr = new MemoryStream();
        var read = Task.WhenAll(process.StandardOutput.BaseStream.CopyToAsync(stdout), process.StandardError.BaseStream.CopyToAsync(stderr));
        if (!process.WaitForExit(5000) || !read.Wait(1000))
        {
            if (!process.HasExited) process.Kill();
            throw new TimeoutException("WSLの確認がタイムアウトしました（wsl --status）。");
        }
        CheckWslStatus(process.ExitCode, Decode(stdout.ToArray()), Decode(stderr.ToArray()));
        return true;
    }

    internal static string Decode(byte[] output)
    {
        var encoding = output.Contains((byte)0) ? Encoding.Unicode : Encoding.UTF8;
        return encoding.GetString(output).Trim('\uFEFF', '\0', ' ', '\t', '\r', '\n');
    }

    internal static void CheckWslStatus(int exitCode, string output, string error)
    {
        if (exitCode == 0) return;
        var diagnostic = $"{output}\n{error}".Trim();
        throw new InvalidOperationException($"WSLの状態を確認できませんでした（wsl --status、終了コード {exitCode}）。{diagnostic}");
    }
}
