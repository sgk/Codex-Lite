using System.Text;
using CodexLite.Services;

static void Check(bool condition, string message)
{
    if (!condition) throw new Exception(message);
}

static bool UnexpectedProbe() => throw new Exception("Explicit mode must not probe WSL.");

Check(InstallationProfile.SelectWindowsOnly(false, false, () => false), "No default distribution selects Windows.");
Check(!InstallationProfile.SelectWindowsOnly(false, false, () => true), "Registered WSL selects WSL.");
Check(InstallationProfile.SelectWindowsOnly(false, true, UnexpectedProbe), "Marker selects Windows.");
Check(!InstallationProfile.SelectWindowsOnly(true, true, UnexpectedProbe), "Explicit --wsl takes precedence.");
Check(InstallationProfile.Decode(Encoding.Unicode.GetBytes("\ufeff既定\r\n")) == "既定", "UTF-16 status output.");
Check(InstallationProfile.Decode(Encoding.UTF8.GetBytes("既定\r\n")) == "既定", "UTF-8 status output.");
InstallationProfile.CheckWslStatus(0, "", "");
try
{
    InstallationProfile.SelectWindowsOnly(false, false, () =>
    {
        InstallationProfile.CheckWslStatus(1, "", "WSL error");
        return true;
    });
    throw new Exception("A broken WSL must not silently switch profiles.");
}
catch (InvalidOperationException ex) when (ex.Message.Contains("WSL error")) { }

Console.WriteLine("PASS: WSL autodetection and explicit overrides.");
