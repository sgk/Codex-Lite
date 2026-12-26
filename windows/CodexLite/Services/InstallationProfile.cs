using System.IO;

namespace CodexLite.Services;

internal static class InstallationProfile
{
    public static bool IsIsolatedTrial { get; } =
        File.Exists(Path.Combine(AppContext.BaseDirectory, "isolated-trial"));

    public static string WindowsStateDirectory { get; } = Path.Combine(
        Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData),
        IsIsolatedTrial ? "CodexLiteNativeTrial" : "CodexLite");
}
