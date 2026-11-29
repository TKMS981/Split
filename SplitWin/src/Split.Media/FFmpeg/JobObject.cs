using System.Runtime.InteropServices;

namespace Split.Media.FFmpeg;

/// <summary>
/// 起動した ffmpeg を入れる Job Object。アプリが落ちても（ハンドルが閉じられると）中のプロセスも終わる
/// （JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE）。アプリにつき 1 つ。メモリと CPU は制限しない（書き出しは両方を使う）。
/// </summary>
internal static partial class JobObject
{
    private const int JobObjectExtendedLimitInformation = 9;
    private const uint LimitKillOnJobClose = 0x2000;

    private static readonly Lazy<nint> Handle = new(Create, LazyThreadSafetyMode.ExecutionAndPublication);

    /// <summary>プロセスを入れる。入れられなければ false（呼び出し側はそのプロセスを終わらせる）。</summary>
    public static bool Assign(nint process) => Handle.Value != 0 && AssignProcessToJobObject(Handle.Value, process);

    /// <summary>プロセスがこの Job に入っているか（テスト用）。</summary>
    public static bool Contains(nint process) =>
        Handle.Value != 0 && IsProcessInJob(process, Handle.Value, out int result) && result != 0;

    private static unsafe nint Create()
    {
        nint job = CreateJobObjectW(0, null);
        if (job == 0)
        {
            return 0;
        }

        var limits = new JobExtendedLimits { Basic = new JobBasicLimits { LimitFlags = LimitKillOnJobClose } };
        if (!SetInformationJobObject(job, JobObjectExtendedLimitInformation, &limits, (uint)sizeof(JobExtendedLimits)))
        {
            CloseHandle(job);
            return 0;
        }

        // ハンドルはプロセスの終わりまで閉じない（閉じると中の ffmpeg が終わる）
        return job;
    }

    [StructLayout(LayoutKind.Sequential)]
    private struct JobBasicLimits
    {
        public long PerProcessUserTimeLimit;
        public long PerJobUserTimeLimit;
        public uint LimitFlags;
        public nuint MinimumWorkingSetSize;
        public nuint MaximumWorkingSetSize;
        public uint ActiveProcessLimit;
        public nuint Affinity;
        public uint PriorityClass;
        public uint SchedulingClass;
    }

    [StructLayout(LayoutKind.Sequential)]
    private struct JobExtendedLimits
    {
        public JobBasicLimits Basic;
        public ulong ReadOperationCount;
        public ulong WriteOperationCount;
        public ulong OtherOperationCount;
        public ulong ReadTransferCount;
        public ulong WriteTransferCount;
        public ulong OtherTransferCount;
        public nuint ProcessMemoryLimit;
        public nuint JobMemoryLimit;
        public nuint PeakProcessMemoryUsed;
        public nuint PeakJobMemoryUsed;
    }

    [LibraryImport("kernel32.dll", StringMarshalling = StringMarshalling.Utf16)]
    private static partial nint CreateJobObjectW(nint attributes, string? name);

    [LibraryImport("kernel32.dll")]
    [return: MarshalAs(UnmanagedType.Bool)]
    private static unsafe partial bool SetInformationJobObject(nint job, int infoClass, void* info, uint length);

    [LibraryImport("kernel32.dll")]
    [return: MarshalAs(UnmanagedType.Bool)]
    private static partial bool AssignProcessToJobObject(nint job, nint process);

    [LibraryImport("kernel32.dll")]
    [return: MarshalAs(UnmanagedType.Bool)]
    private static partial bool IsProcessInJob(nint process, nint job, out int result);

    [LibraryImport("kernel32.dll")]
    [return: MarshalAs(UnmanagedType.Bool)]
    private static partial bool CloseHandle(nint handle);
}
