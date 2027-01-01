using System;
using System.IO;
using System.Runtime.InteropServices;
using System.Security.Principal;
using System.Threading;
using System.Windows;

namespace PodleIlluminate;

internal static class Program
{
    [DllImport("shell32.dll", CharSet = CharSet.Unicode, PreserveSig = false)]
    private static extern void SetCurrentProcessExplicitAppUserModelID(string id);
    [DllImport("kernel32.dll", SetLastError = true)]
    private static extern bool SetProcessShutdownParameters(uint level, uint flags);

    [STAThread]
    public static void Main(string[] args)
    {
        try
        {
            var user = new WindowsPrincipal(WindowsIdentity.GetCurrent());
            if (user.IsInRole(WindowsBuiltInRole.Administrator))
                throw new InvalidOperationException("Open PodleIlluminate from Start without administrator privileges.");
            // Unknown or incomplete arguments must never become a live run.
            string dryHome = null;
            if (args.Length != 0)
            {
                if (args.Length != 2 || args[0] != "--dry-run" || !Directory.Exists(args[1]))
                    throw new ArgumentException("For a dry run, specify --dry-run and a separate test folder.");
                dryHome = Path.GetFullPath(args[1]);
            }
            string id = "Podle.Illuminate" + (dryHome == null ? "" : ".DryRun");
            SetCurrentProcessExplicitAppUserModelID(id);
            using var activate = Instance.Acquire(id);
            if (activate == null) return;
            using var installationGuard = new Mutex(false, @"Local\PodleIlluminate.Desktop" + (dryHome == null ? "" : ".DryRun"));
            // Ask us to end the run before the normal-priority launcher and recovery helper.
            if (!SetProcessShutdownParameters(0x380, 0))
                throw new InvalidOperationException("Windows could not arrange safe shutdown. Nothing started.");
            var app = new Application();
            using var session = new Session(dryHome);
            var shell = new Shell(session);
            var listener = ThreadPool.RegisterWaitForSingleObject(activate,
                (_, _) => app.Dispatcher.BeginInvoke(new Action(shell.Open)), null, Timeout.Infinite, false);
            app.SessionEnding += (_, _) => shell.EndSession();
            try { app.Run(shell); }
            finally { listener.Unregister(null); }
        }
        catch (Exception error)
        {
            MessageBox.Show(error.Message, "PodleIlluminate could not start", MessageBoxButton.OK, MessageBoxImage.Error);
        }
    }
}
