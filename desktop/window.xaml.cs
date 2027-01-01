using System;
using System.ComponentModel;
using System.Diagnostics;
using System.IO;
using System.Linq;
using System.Runtime.InteropServices;
using System.Windows;
using System.Windows.Controls;
using System.Windows.Controls.Primitives;
using System.Windows.Interop;
using System.Windows.Media;
using System.Windows.Media.Imaging;
using System.Windows.Threading;
using Microsoft.Web.WebView2.Core;
using Forms = System.Windows.Forms;

namespace PodleIlluminate;

public partial class Shell : Window
{
    [DllImport("dwmapi.dll")]
    private static extern int DwmSetWindowAttribute(IntPtr window, int key, ref int value, int size);
    [DllImport("user32.dll")]
    private static extern bool SetForegroundWindow(IntPtr window);
    [DllImport("user32.dll", CharSet = CharSet.Unicode)]
    private static extern bool ShutdownBlockReasonCreate(IntPtr window, string reason);
    [DllImport("user32.dll")]
    private static extern bool ShutdownBlockReasonDestroy(IntPtr window);

    private readonly Session session;
    private readonly Forms.NotifyIcon tray;
    private readonly DispatcherTimer monitor = new() { Interval = TimeSpan.FromMilliseconds(300) };
    private readonly Stopwatch stopping = new();
    private bool navigating, failed, exiting, handingBack, notice;
    private string siteError;

    internal Shell(Session session)
    {
        this.session = session;
        InitializeComponent();
        // WPF otherwise stretches the first (16 px) ICO frame, even on high-DPI screens.
        var frames = new IconBitmapDecoder(new Uri("pack://application:,,,/illuminate.ico"),
            BitmapCreateOptions.None, BitmapCacheOption.OnLoad).Frames;
        Mark.Source = frames.OrderByDescending(frame => frame.PixelWidth).First();
        Width = Math.Min(Width, SystemParameters.WorkArea.Width);
        Height = Math.Min(Height, SystemParameters.WorkArea.Height);
        tray = new Forms.NotifyIcon {
            Icon = System.Drawing.Icon.ExtractAssociatedIcon(Forms.Application.ExecutablePath),
            Text = "PodleIlluminate - Starting", Visible = true
        };
        var menu = (ContextMenu)FindResource("TrayMenu");
        tray.MouseClick += (_, e) => {
            if (e.Button == Forms.MouseButtons.Left) Open();
            if (e.Button != Forms.MouseButtons.Right) return;
            menu.Placement = PlacementMode.MousePoint;
            menu.IsOpen = true;
        };
        menu.Opened += (_, _) => {
            if (PresentationSource.FromVisual(menu) is HwndSource popup) SetForegroundWindow(popup.Handle);
        };
        monitor.Tick += (_, _) => Observe();
        Loaded += Start;
        Closed += (_, _) => { monitor.Stop(); tray.Dispose(); Site.Dispose(); };
    }

    protected override void OnSourceInitialized(EventArgs e)
    {
        base.OnSourceInitialized(e);
        var handle = new WindowInteropHelper(this).Handle;
        int dark = 1, acrylic = 3;
        DwmSetWindowAttribute(handle, 20, ref dark, sizeof(int));
        if (SystemParameters.HighContrast || DwmSetWindowAttribute(handle, 38, ref acrylic, sizeof(int)) != 0)
            Background = new SolidColorBrush(Color.FromRgb(20, 20, 22));
        else
            HwndSource.FromHwnd(handle).CompositionTarget.BackgroundColor = Colors.Transparent;
    }

    public void Open()
    {
        if (exiting) return;
        Show();
        if (WindowState == WindowState.Minimized) WindowState = WindowState.Normal;
        Activate();
        SetForegroundWindow(new WindowInteropHelper(this).Handle);
    }

    private void OpenWindow(object sender, RoutedEventArgs e) => Open();

    private async void Start(object sender, RoutedEventArgs e)
    {
        Loaded -= Start;
        try
        {
            var environment = await CoreWebView2Environment.CreateAsync(null, Path.Combine(session.Local, "webview"));
            if (exiting) return;
            await Site.EnsureCoreWebView2Async(environment);
            if (exiting) return;
            Site.CoreWebView2.Settings.AreHostObjectsAllowed = false;
            Site.CoreWebView2.Settings.IsWebMessageEnabled = false;
            Site.CoreWebView2.NewWindowRequested += (_, args) => args.Handled = true;
            Site.NavigationStarting += (_, args) => args.Cancel = !args.Uri.StartsWith(session.Url, StringComparison.Ordinal);
            Site.NavigationCompleted += (_, args) => {
                if (stopping.IsRunning || handingBack || failed || exiting) return;
                if (!args.IsSuccess)
                {
                    if (args.WebErrorStatus != CoreWebView2WebErrorStatus.OperationCanceled) SiteFailed();
                    return;
                }
                if (!notice) Title = tray.Text = "PodleIlluminate - " + (session.DryRun ? "Dry run" : "Running");
            };
            Site.CoreWebView2.ProcessFailed += (_, args) => {
                if (args.ProcessFailedKind == CoreWebView2ProcessFailedKind.BrowserProcessExited) SiteFailed();
                else if (args.ProcessFailedKind == CoreWebView2ProcessFailedKind.RenderProcessExited) Site.CoreWebView2.Reload();
            };
        }
        catch (Exception error)
        {
            session.Log(error.ToString());
            if (!exiting) Fail("The control window couldn’t open", "Repair Microsoft Edge WebView2 Runtime and try again. The lights haven’t changed.");
            return;
        }
        try
        {
            if (!notice) State("Checking the lights…", session.DryRun ? "Dry run. No hardware will change." : "Checking the dongle and your saved profile.");
            session.Start();
            monitor.Start();
        }
        catch (Exception error)
        {
            session.Log(error.ToString());
            Fail("PodleIlluminate couldn’t start", "Open the log for details, then run setup again.");
        }
    }

    private void SiteFailed()
    {
        if (exiting || failed || stopping.IsRunning) return;
        siteError = "The control window lost its connection";
        Quit(this, null);
    }

    private void State(string heading, string detail)
    {
        if (StatusPane.Visibility == Visibility.Visible && Heading.Text == heading && Detail.Text == detail) return;
        Site.Visibility = Visibility.Hidden;
        StatusPane.Visibility = Visibility.Visible;
        Heading.Text = heading;
        Detail.Text = detail;
        Title = "PodleIlluminate";
        string tip = "PodleIlluminate - " + heading;
        tray.Text = tip.Substring(0, Math.Min(63, tip.Length));
        session.Log(heading + " " + detail);
    }

    private void Fail(string heading, string detail)
    {
        failed = true;
        ClearNotice();
        monitor.Stop();
        State(heading, detail);
        QuitButton.Visibility = Visibility.Visible;
        QuitButton.Content = "_Close";
        Open();
    }

    private void Observe()
    {
        if (session.Finished)
        {
            monitor.Stop();
            session.EndServer();
            if (session.Has("unconfirmed") || (session.Has("consent") && !session.Has("declined") && !session.Has("restored")))
                Fail("Check L-Connect now", "Windows didn’t confirm that L-Connect came back. Open L-Connect 3 and verify the fan and pump speeds before relying on them.");
            else if (session.Has("owned"))
                Fail("The lights are already in use", "A lights.ps1 or sign-in run is active. Stop it and wait for L-Connect to return, then reopen PodleIlluminate. Nothing changed.");
            else if (session.Has("declined"))
                Fail("Windows didn’t grant permission", "L-Connect is still in charge. Reopen PodleIlluminate and choose Yes at the Windows prompt to switch over.");
            else if (session.Has("dongle"))
                Fail("No wireless dongle found", "Check the Lian Li USB dongle and reopen PodleIlluminate. L-Connect hasn’t changed.");
            else if (session.Has("port"))
                Fail("Port 8877 is busy", "Close the other control site and reopen PodleIlluminate. L-Connect hasn’t changed.");
            else if (session.Has("preflight"))
                Fail("Couldn’t load your lights", "Check your saved profile and L-Connect bindings. Open the log for details. Nothing changed.");
            else if (stopping.IsRunning && session.Clean && siteError == null) Exit();
            else Fail(siteError ?? "The control site stopped", session.Has("restored")
                ? "L-Connect is back in charge. Open the log for details before trying again."
                : "Open the log for details and check your setup before trying again.");
            return;
        }
        if (stopping.Elapsed.TotalSeconds >= 10) session.EndServer();
        if (session.Has("restoring") || stopping.IsRunning)
        {
            handingBack = true;
            ClearNotice();
            State(session.DryRun ? "Stopping the dry run…" : "Handing back to L-Connect…",
                session.DryRun ? "Closing the control site." : "Waiting for the fan and pump controls to return.");
        }
        else if (navigating || notice) return;
        else if (session.Has("running"))
        {
            navigating = true;
            ShowSite();
            Site.Source = new Uri(session.Url);
        }
        else if (session.Has("starting")) State("Starting the lights…", "Applying your saved profile before opening the controls.");
        else if (session.Has("handoff")) State("Pausing L-Connect…", "Waiting for L-Connect to release the lights.");
        else if (session.Has("consent")) State("Waiting for Windows…", "Choose Yes to let the helper pause L-Connect. Only the helper needs permission.");
    }

    private void ShowSite()
    {
        // Remove the status pane from layout. Otherwise WPF can retain its pixels
        // over a successfully navigated native WebView until the next resize.
        Site.Visibility = Visibility.Visible;
        StatusPane.Visibility = Visibility.Collapsed;
        Site.UpdateLayout();
    }

    private void OpenLog(object sender, RoutedEventArgs e)
    {
        try { Process.Start(Path.Combine(Environment.SystemDirectory, "notepad.exe"), $"\"{session.LogFile}\""); }
        catch (Win32Exception) { MessageBox.Show(this, session.LogFile, "Log location"); }
    }

    protected override void OnClosing(CancelEventArgs e)
    {
        base.OnClosing(e);
        if (exiting || failed) { exiting = true; return; }
        e.Cancel = true;
        if (stopping.IsRunning || handingBack) return;
        if (notice || File.Exists(Path.Combine(session.Local, "tray-notice"))) { HideToTray(this, null); return; }
        notice = true;
        State("Closing keeps the lights running", "PodleIlluminate keeps running in the system tray. Right-click the fan icon and choose Quit to give control back to L-Connect.");
        Actions.Visibility = Visibility.Collapsed;
        Dismiss.Visibility = Visibility.Visible;
        Dismiss.Focus();
    }

    private void ClearNotice()
    {
        if (!notice) return;
        notice = false;
        Actions.Visibility = Visibility.Visible;
        Dismiss.Visibility = Visibility.Collapsed;
    }

    private void HideToTray(object sender, RoutedEventArgs e)
    {
        Hide();
        if (!notice) return;
        ClearNotice();
        try { File.WriteAllText(Path.Combine(session.Local, "tray-notice"), ""); }
        catch (Exception error) { session.Log(error.Message); }
        if (navigating)
        {
            ShowSite();
            Title = tray.Text = "PodleIlluminate - " + (session.DryRun ? "Dry run" : "Running");
        }
        else State("Starting PodleIlluminate…", "Getting the control window ready.");
    }

    private void Quit(object sender, RoutedEventArgs e)
    {
        if (failed || session.Finished && !monitor.IsEnabled) { Exit(); return; }
        if (stopping.IsRunning) return;
        Open();
        stopping.Start();
        QuitButton.Visibility = Visibility.Collapsed;
        session.RequestStop();
        Observe();
    }

    internal void EndSession()
    {
        exiting = true;
        var handle = new WindowInteropHelper(this).Handle;
        ShutdownBlockReasonCreate(handle, "Handing the lights back to L-Connect");
        try { session.EndSession(); }
        finally { ShutdownBlockReasonDestroy(handle); }
    }

    private void Exit()
    {
        exiting = true;
        Close();
    }
}
