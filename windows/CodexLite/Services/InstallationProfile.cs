using System.IO;

namespace CodexLite.Services;

internal static class InstallationProfile
{
    public static bool IsIsolatedTrial { get; } =
        File.Exists(Path.Combine(AppContext.BaseDirectory, "isolated-trial"));

    public static bool IsWindowsOnly { get; } =
        !Environment.GetCommandLineArgs().Contains("--wsl", StringComparer.OrdinalIgnoreCase)
        && File.Exists(Path.Combine(AppContext.BaseDirectory, "windows-only"));

    public static string WindowsStateDirectory { get; } = Path.Combine(
        Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData),
        IsWindowsOnly ? "CodexLiteWindows" : IsIsolatedTrial ? "CodexLiteNativeTrial" : "CodexLite");
}
