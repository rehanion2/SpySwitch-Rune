using System;
using System.Diagnostics;
using System.IO;
using System.Reflection;
using System.Runtime.InteropServices;
using System.Security.Cryptography;
using System.Text;

[assembly: AssemblyTitle("spyhop")]
[assembly: AssemblyDescription("spyhop")]
[assembly: AssemblyCompany("spyhop")]
[assembly: AssemblyProduct("spyhop")]
[assembly: AssemblyCopyright("spyhop")]
[assembly: AssemblyVersion("2.1.11.0")]
[assembly: AssemblyFileVersion("2.1.11.0")]
[assembly: AssemblyInformationalVersion("2.1.11")]

static class SpyhopLauncher
{
    const string CoreFileName = "spyhop-core-1cecf13e5c91.exe";
    const string CoreSha256 = "1cecf13e5c91c0c614b37bdd8eefb4afa161d316570217394d89aac05ea5e93d";
    const long CoreLength = 25713381L;
    const string CoreResource = "Spyhop.Core.exe";

    [DllImport("user32.dll", CharSet = CharSet.Unicode)]
    static extern int MessageBoxW(IntPtr hWnd, string text, string caption, uint type);

    static string Sha256File(string path)
    {
        using (SHA256 sha = SHA256.Create())
        using (FileStream fs = File.OpenRead(path))
        {
            byte[] hash = sha.ComputeHash(fs);
            StringBuilder sb = new StringBuilder(hash.Length * 2);
            for (int i = 0; i < hash.Length; i++) sb.Append(hash[i].ToString("x2"));
            return sb.ToString();
        }
    }

    static bool FileMatches(string path)
    {
        try
        {
            if (!File.Exists(path) || new FileInfo(path).Length != CoreLength) return false;
            return string.Equals(Sha256File(path), CoreSha256, StringComparison.OrdinalIgnoreCase);
        }
        catch
        {
            return false;
        }
    }

    static void AppendArg(StringBuilder sb, string arg)
    {
        if (arg == null) arg = "";
        bool quote = arg.Length == 0;
        for (int i = 0; i < arg.Length; i++)
        {
            if (arg[i] == ' ' || arg[i] == '\t' || arg[i] == '"') { quote = true; break; }
        }
        if (!quote) { sb.Append(arg); return; }
        sb.Append('"');
        int backslashes = 0;
        for (int i = 0; i < arg.Length; i++)
        {
            char c = arg[i];
            if (c == '\\') { backslashes++; }
            else if (c == '"')
            {
                sb.Append('\\', backslashes * 2 + 1);
                sb.Append('"');
                backslashes = 0;
            }
            else
            {
                if (backslashes > 0) { sb.Append('\\', backslashes); backslashes = 0; }
                sb.Append(c);
            }
        }
        if (backslashes > 0) sb.Append('\\', backslashes * 2);
        sb.Append('"');
    }

    static string JoinArgs(string[] args)
    {
        if (args == null || args.Length == 0) return "";
        StringBuilder sb = new StringBuilder();
        for (int i = 0; i < args.Length; i++)
        {
            if (i > 0) sb.Append(' ');
            AppendArg(sb, args[i]);
        }
        return sb.ToString();
    }

    static void TryLog(string dir, Exception ex)
    {
        try
        {
            string logs = Path.Combine(dir, "logs");
            Directory.CreateDirectory(logs);
            File.AppendAllText(Path.Combine(logs, "launcher_error.log"),
                DateTime.Now.ToString("yyyy-MM-dd HH:mm:ss") + " " + ex.ToString() + Environment.NewLine, Encoding.UTF8);
        }
        catch { }
    }

    static bool IsCliInvocation(string[] args)
    {
        if (args == null || args.Length == 0) return false;
        switch (args[0])
        {
            case "--worker":
            case "--lane":
            case "--hop":
            case "--doctor":
            case "--selftest":
            case "--firewall":
            case "--deploy":
                return true;
            default:
                return false;
        }
    }

    static int Main(string[] args)
    {
        string localAppData = Environment.GetEnvironmentVariable("LOCALAPPDATA");
        if (string.IsNullOrEmpty(localAppData))
            localAppData = Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData);
        string dir = Path.Combine(localAppData, "spyhop");
        try
        {
            Directory.CreateDirectory(dir);
            string corePath = Path.Combine(dir, CoreFileName);
            if (!FileMatches(corePath))
            {
                string tmp = corePath + "." + Process.GetCurrentProcess().Id + ".tmp";
                using (Stream res = Assembly.GetExecutingAssembly().GetManifestResourceStream(CoreResource))
                {
                    if (res == null) throw new InvalidOperationException("The embedded spyhop core is missing.");
                    using (FileStream fs = new FileStream(tmp, FileMode.Create, FileAccess.Write, FileShare.None))
                    {
                        byte[] buffer = new byte[1 << 20];
                        int n;
                        while ((n = res.Read(buffer, 0, buffer.Length)) > 0) fs.Write(buffer, 0, n);
                    }
                }
                if (!FileMatches(tmp))
                {
                    try { File.Delete(tmp); } catch { }
                    throw new InvalidOperationException("The embedded spyhop core failed its integrity check.");
                }
                try
                {
                    if (File.Exists(corePath)) File.Delete(corePath);
                    File.Move(tmp, corePath);
                }
                catch (Exception)
                {
                    // Another copy of this launcher may have finished extracting the same core first.
                    if (!FileMatches(corePath)) throw;
                    try { File.Delete(tmp); } catch { }
                }
            }

            if (Environment.GetEnvironmentVariable("SPYHOP_LAUNCHER_EXTRACT_ONLY") == "1")
            {
                Console.WriteLine(corePath);
                return 0;
            }

            try
            {
                string[] old = Directory.GetFiles(dir, "spyhop-core-*.exe");
                for (int i = 0; i < old.Length; i++)
                {
                    if (!string.Equals(Path.GetFullPath(old[i]), Path.GetFullPath(corePath), StringComparison.OrdinalIgnoreCase))
                    {
                        try { File.Delete(old[i]); } catch { }
                    }
                }
            }
            catch { }

            ProcessStartInfo psi = new ProcessStartInfo();
            psi.FileName = corePath;
            psi.Arguments = JoinArgs(args);
            psi.UseShellExecute = false;
            psi.WorkingDirectory = Environment.CurrentDirectory;
            // Defense in depth: never let PyInstaller parent-process bookkeeping from
            // whoever started the launcher leak into the embedded onefile core.
            string[] inheritedPyi = new string[psi.EnvironmentVariables.Keys.Count];
            psi.EnvironmentVariables.Keys.CopyTo(inheritedPyi, 0);
            for (int i = 0; i < inheritedPyi.Length; i++)
            {
                string key = inheritedPyi[i];
                if (key.StartsWith("_PYI_", StringComparison.OrdinalIgnoreCase) ||
                    string.Equals(key, "_MEIPASS2", StringComparison.OrdinalIgnoreCase))
                {
                    psi.EnvironmentVariables.Remove(key);
                }
            }
            psi.EnvironmentVariables["PYINSTALLER_RESET_ENVIRONMENT"] = "1";
            Process child = Process.Start(psi);
            if (child != null && IsCliInvocation(args))
            {
                child.WaitForExit();
                return child.ExitCode;
            }
            return 0;
        }
        catch (Exception ex)
        {
            TryLog(dir, ex);
            MessageBoxW(IntPtr.Zero,
                "spyhop couldn't start:\n\n" + ex.Message + "\n\nTry downloading spyhop.exe again, or check your antivirus.",
                "spyhop", 0x00000010);
            return 1;
        }
    }
}


