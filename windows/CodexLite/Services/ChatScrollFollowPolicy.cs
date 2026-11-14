namespace CodexLite.Services;

internal static class ChatScrollFollowPolicy
{
    // WPF device-independent pixels: allow a small margin at the end.
    internal const double NearEndDistance = 96;

    public static bool IsNearEnd(double offset, double viewportHeight, double extentHeight)
    {
        if (extentHeight <= 0) return true;
        return offset + viewportHeight >= extentHeight - NearEndDistance;
    }
}
