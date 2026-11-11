namespace CodexLite.Services;

internal static class DaemonStartupError
{
    public static string Format(bool timedOut, TimeSpan timeout, string details)
    {
        var reason = timedOut
            ? $"daemon did not report its port within {timeout.TotalSeconds:0} seconds."
            : "daemon exited or closed its output before reporting its port.";
        return $"{reason} {details}";
    }
}
