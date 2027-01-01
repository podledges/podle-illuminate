using System;
using System.IO;
using System.Threading;
using PodleIlluminate;

// No window, registry or live-session name. The test installs fake cmdlets and a
// stand-in server into a throwaway copy of the package before this executable runs.
internal static class Harness
{
    public static int Main(string[] args)
    {
        string home = args[0];
        using var signal = Instance.Acquire(new DirectoryInfo(home).Name);
        if (signal == null) return 2;
        using var session = new Session(home);
        session.Start();
        while (!session.Finished)
        {
            if (signal.WaitOne(40)) File.WriteAllText(Path.Combine(home, "opened"), "");
            if (File.Exists(Path.Combine(home, "shutdown"))) { session.EndSession(); break; }
            if (File.Exists(Path.Combine(home, "quit"))) session.RequestStop();
        }
        foreach (var marker in new[] { "declined", "owned", "dongle", "port", "unconfirmed", "restored" })
            if (session.Has(marker)) Console.WriteLine(marker);
        return session.Finished && session.Clean ? 0 : 1;
    }
}
