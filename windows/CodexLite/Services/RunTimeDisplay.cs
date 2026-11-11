using System.Globalization;

namespace CodexLite.Services;

internal static class RunTimeDisplay
{
    public static string Format(TimeSpan value)
    {
        var seconds = Math.Max(0, (long)value.TotalSeconds);
        var hours = seconds / 3600;
        var minutes = (seconds / 60) % 60;
        var remainder = seconds % 60;
        return hours > 0
            ? string.Create(CultureInfo.InvariantCulture, $"{hours:00}:{minutes:00}:{remainder:00}")
            : string.Create(CultureInfo.InvariantCulture, $"{minutes:00}:{remainder:00}");
    }
}
