namespace Xuzuo.Desktop;

/// <summary>Per-user update behavior stored beside the existing interface preferences.</summary>
internal interface IUpdatePreferences
{
    bool AutoCheck { get; }
    Version? SkippedVersion { get; }
    UpdateReminder? Reminder { get; }
    void SetAutoCheck(bool enabled);
    void SetSkippedVersion(Version? version);
    void SetReminder(Version version, DateTimeOffset after);
}

internal sealed record UpdateReminder(Version Version, DateTimeOffset After);

internal sealed class RegistryUpdatePreferences : IUpdatePreferences
{
    private const string AutoCheckValue = "UpdateAutoCheck";
    private const string SkippedVersionValue = "UpdateSkippedVersion";
    private const string ReminderVersionValue = "UpdateReminderVersion";
    private const string ReminderAfterValue = "UpdateReminderAfter";

    public bool AutoCheck => UserPreferences.ReadSetting(AutoCheckValue) is not "0";

    public Version? SkippedVersion => ReleaseUpdateClient.ParseVersion(UserPreferences.ReadSetting(SkippedVersionValue));

    public UpdateReminder? Reminder =>
        ReleaseUpdateClient.ParseVersion(UserPreferences.ReadSetting(ReminderVersionValue)) is { } version &&
        DateTimeOffset.TryParse(UserPreferences.ReadSetting(ReminderAfterValue), out var after)
            ? new UpdateReminder(version, after)
            : null;

    public void SetAutoCheck(bool enabled) => UserPreferences.WriteSetting(AutoCheckValue, enabled ? "1" : "0");

    public void SetSkippedVersion(Version? version)
    {
        if (version is null)
            UserPreferences.DeleteSetting(SkippedVersionValue);
        else
            UserPreferences.WriteSetting(SkippedVersionValue, version.ToString());
    }

    public void SetReminder(Version version, DateTimeOffset after)
    {
        UserPreferences.WriteSetting(ReminderVersionValue, version.ToString());
        UserPreferences.WriteSetting(ReminderAfterValue, after.ToUniversalTime().ToString("O"));
    }
}

/// <summary>In-memory preferences used by tests so they never touch the registry.</summary>
internal sealed class MemoryUpdatePreferences(bool autoCheck = true) : IUpdatePreferences
{
    public bool AutoCheck { get; private set; } = autoCheck;
    public Version? SkippedVersion { get; private set; }
    public UpdateReminder? Reminder { get; private set; }

    public void SetAutoCheck(bool enabled) => AutoCheck = enabled;

    public void SetSkippedVersion(Version? version) => SkippedVersion = version;

    public void SetReminder(Version version, DateTimeOffset after) => Reminder = new(version, after);
}
