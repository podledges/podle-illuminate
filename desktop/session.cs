using System;
using System.ComponentModel;
using System.Diagnostics;
using System.IO;
using System.Runtime.InteropServices;
using System.Threading;
using Microsoft.Win32.SafeHandles;

namespace PodleIlluminate;

internal static class Instance
{
    [DllImport("user32.dll")]
    private static extern bool AllowSetForegroundWindow(int processId);

    public static EventWaitHandle Acquire(string id)
    {
        var signal = new EventWaitHandle(false, EventResetMode.AutoReset, @"Local\" + id + ".Open", out bool first);
        if (first) return signal;
        AllowSetForegroundWindow(-1);
        signal.Set();
        signal.Dispose();
        return null;
    }
}

// lights.ps1 remains the lifecycle owner. The only member of this job at run time is
// the actual server, never PowerShell or its elevated recovery helper.
internal sealed class Session : IDisposable
{
    [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    private static extern SafeFileHandle CreateJobObject(IntPtr attributes, string name);

    [DllImport("kernel32.dll", SetLastError = true)]
    private static extern bool SetInformationJobObject(SafeFileHandle job, int infoClass,
        ref ExtendedLimit limits, int size);

    // JOBOBJECT_EXTENDED_LIMIT_INFORMATION on x64. Only BasicLimitInformation.LimitFlags is set.
    [StructLayout(LayoutKind.Explicit, Size = 144)]
    private struct ExtendedLimit { [FieldOffset(16)] public uint LimitFlags; }

    private readonly string id = Guid.NewGuid().ToString("N");
    private readonly string channel;
    private readonly string home;
    private readonly SafeFileHandle job;
    private readonly object logLock = new();
    private Process launcher;
    public readonly string Local;
    public readonly bool DryRun;
    public string LogFile => Path.Combine(Local, "desktop.log");
    public string Url => DryRun ? "http://127.0.0.1:18877/" : "http://127.0.0.1:8877/";
    public bool Has(string marker) => File.Exists(Path.Combine(channel, marker));
    public bool Finished => launcher == null || launcher.HasExited;
    public bool Clean => launcher != null && launcher.ExitCode == 0 &&
        (DryRun || !Has("consent") || Has("restored"));

    public Session(string dryHome)
    {
        DryRun = dryHome != null;
        Local = DryRun ? Path.Combine(dryHome, "desktop") : Path.Combine(
            Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData), "PodleIlluminate");
        // Never copy the user's state. The desktop package reads the same data as lights.ps1.
        home = dryHome ?? (string)Microsoft.Win32.Registry.GetValue(
            @"HKEY_CURRENT_USER\Software\PodleIlluminate", "DataHome", null)
            ?? throw new InvalidOperationException("Run PodleIlluminate setup to locate your profiles.");
        channel = Path.Combine(Local, "runs", id);
        Directory.CreateDirectory(channel);
        if (File.Exists(LogFile) && new FileInfo(LogFile).Length >= 1024 * 1024)
        {
            File.Delete(LogFile + ".old");
            File.Move(LogFile, LogFile + ".old");
        }
        job = CreateJobObject(IntPtr.Zero, @"Local\PodleIlluminate." + id);
        var limits = new ExtendedLimit { LimitFlags = 0x2000 }; // JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if (job.IsInvalid || !SetInformationJobObject(job, 9, ref limits, Marshal.SizeOf(limits)))
            throw new Win32Exception(Marshal.GetLastWin32Error());
    }

    public void Log(string message)
    {
        if (message == null) return;
        lock (logLock)
        {
            try
            {
                using var stream = new FileStream(LogFile, FileMode.Append, FileAccess.Write, FileShare.ReadWrite);
                using var writer = new StreamWriter(stream);
                writer.WriteLine($"{DateTime.Now:s} {message}");
            }
            catch (IOException) { }
            catch (UnauthorizedAccessException) { }
        }
    }

    public void Start()
    {
        string root = AppDomain.CurrentDomain.BaseDirectory;
        Log($"Starting {(DryRun ? "dry run" : "live")} from {root} with data in {home}");
        var info = new ProcessStartInfo {
            FileName = Path.Combine(Environment.SystemDirectory, @"WindowsPowerShell\v1.0\powershell.exe"),
            Arguments = "-NoProfile -NonInteractive -ExecutionPolicy Bypass -WindowStyle Hidden " +
                $"-File \"{root}scripts\\lights.ps1\" -NoBrowser -DesktopChannel \"{channel}\" " +
                $"-DesktopPid {Process.GetCurrentProcess().Id}" + (DryRun ? " -DryRun" : ""),
            WorkingDirectory = root, CreateNoWindow = true, UseShellExecute = false,
            RedirectStandardOutput = true, RedirectStandardError = true
        };
        info.EnvironmentVariables["PODLE_HOME"] = home;
        info.EnvironmentVariables["PODLE_DESKTOP_LOG"] = LogFile;
        if (DryRun) info.EnvironmentVariables["PODLE_LCONNECT_DATA"] = Path.Combine(home, "fixture");
        launcher = Process.Start(info) ?? throw new InvalidOperationException("Could not start lights.ps1.");
        launcher.OutputDataReceived += (_, e) => Log(e.Data);
        launcher.ErrorDataReceived += (_, e) => Log(e.Data);
        launcher.BeginOutputReadLine();
        launcher.BeginErrorReadLine();
    }

    public void RequestStop()
    {
        try { File.WriteAllText(Path.Combine(channel, "stop"), ""); }
        catch (Exception e) { Log(e.Message); EndServer(); }
    }

    public void EndServer() => job.Dispose();

    // Windows asks the desktop first (higher shutdown priority). Do not answer while
    // a running server could still hold the dongle. The helper verifies the PID itself.
    public void EndSession()
    {
        if (Finished) return;
        RequestStop();
        if (!launcher.WaitForExit(1200)) EndServer();
        if (!launcher.WaitForExit(70000) || !Clean) Log("Session ending without confirmed handback. Check L-Connect.");
    }

    public void Dispose()
    {
        EndServer();
        if (Finished)
        {
            try { Directory.Delete(channel, true); }
            catch (IOException) { }
            catch (UnauthorizedAccessException) { }
        }
        launcher?.Dispose();
    }
}
