using System;
using System.Diagnostics;
using System.Drawing;
using System.IO;
using System.Net;
using System.Net.Sockets;
using System.Collections.Generic;
using System.Runtime.InteropServices;
using System.Text;
using System.Threading;
using System.Windows.Forms;

[assembly: System.Reflection.AssemblyTitle("ComfyUI")]
[assembly: System.Reflection.AssemblyProduct("ComfyUI Launcher")]
[assembly: System.Reflection.AssemblyVersion("1.2.0.0")]

static class ComfyUILauncher
{
    static int activePort = 8188;
    static string Url { get { return "http://127.0.0.1:" + activePort; } }

    static Process server;
    static NotifyIcon tray;
    static string root;
    static string pyPath;
    static string logPath;
    static string urlFilePath;
    static string updateLogPath;

    const string RunKey = @"Software\Microsoft\Windows\CurrentVersion\Run";
    const string RunName = "LNL ComfyUI";
    static bool quiet;
    static volatile bool stopping;
    static volatile bool busyAction;
    static readonly object logLock = new object();
    static readonly Queue<string> recentLines = new Queue<string>();
    static StreamWriter currentLogWriter;

    // Tự mở cùng Windows (mặc định tắt): khi bật, Windows chạy "ComfyUI.exe --tray" — chỉ bật server, nằm dưới khay, không mở cửa sổ.
    static bool AutoStart
    {
        get
        {
            try { using (var k = Microsoft.Win32.Registry.CurrentUser.OpenSubKey(RunKey)) return k != null && k.GetValue(RunName) != null; }
            catch { return false; }
        }
        set
        {
            try
            {
                using (var k = Microsoft.Win32.Registry.CurrentUser.CreateSubKey(RunKey))
                {
                    if (value) k.SetValue(RunName, "\"" + Application.ExecutablePath + "\" --tray");
                    else if (k.GetValue(RunName) != null) k.DeleteValue(RunName);
                }
            }
            catch (Exception e) { MessageBox.Show("Không đổi được chế độ tự mở: " + e.Message, "ComfyUI"); }
        }
    }

    [STAThread]
    static void Main(string[] args)
    {
        quiet = Array.IndexOf(args, "--tray") >= 0;
        bool first;
        using (var mutex = new Mutex(true, "LNL-ComfyUI-Launcher", out first))
        {
            root = AppDomain.CurrentDomain.BaseDirectory.TrimEnd('\\');
            urlFilePath = Path.Combine(root, "user", "comfyui-url.txt");
            if (!first)
            {
                // Đã chạy rồi: đọc đúng cổng đang chạy và mở lại cửa sổ (trừ khi Windows tự mở lần nữa).
                if (!quiet)
                {
                    LoadSavedPort();
                    OpenWindow();
                }
                return;
            }
            Application.EnableVisualStyles();
            logPath = Path.Combine(root, "user", "comfyui-launcher.log");
            updateLogPath = Path.Combine(root, "user", "comfyui-update.log");
            pyPath = Path.Combine(root, "venv", "Scripts", "python.exe");
            if (!File.Exists(pyPath) || !File.Exists(Path.Combine(root, "main.py")))
            {
                MessageBox.Show("Không tìm thấy ComfyUI cạnh file này.\nĐặt ComfyUI.exe trong thư mục ComfyUI (có main.py và venv).",
                    "ComfyUI", MessageBoxButtons.OK, MessageBoxIcon.Error);
                return;
            }

            tray = new NotifyIcon();
            try { tray.Icon = Icon.ExtractAssociatedIcon(Application.ExecutablePath); } catch { tray.Icon = SystemIcons.Application; }
            SetTrayText("ComfyUI - đang khởi động...");
            tray.Visible = true;

            var menu = new ContextMenuStrip();
            menu.Items.Add("Mở ComfyUI", null, (s, e) => EnsureRunningAndOpen());
            menu.Items.Add("Khởi động lại server", null, (s, e) => RestartServer(false));
            menu.Items.Add("Giải phóng VRAM / RAM", null, (s, e) => FreeMemory());
            menu.Items.Add(new ToolStripSeparator());
            menu.Items.Add("Cập nhật ComfyUI (lưu bản sao lưu)", null, (s, e) => UpdateComfyUI());
            menu.Items.Add("Khôi phục bản trước cập nhật", null, (s, e) => RollbackComfyUI());
            menu.Items.Add(new ToolStripSeparator());
            menu.Items.Add("Mở thư mục model", null, (s, e) => OpenExplorer(Path.Combine(root, "models")));
            menu.Items.Add("Mở thư mục ảnh xuất", null, (s, e) => OpenExplorer(Path.Combine(root, "output")));
            menu.Items.Add("Mở dòng lệnh (venv)", null, (s, e) => OpenTerminal());
            menu.Items.Add("Xem nhật ký server", null, (s, e) => { if (File.Exists(logPath)) Process.Start("notepad.exe", "\"" + logPath + "\""); });
            var auto = new ToolStripMenuItem("Tự mở cùng Windows (chạy ngầm)") { CheckOnClick = true, Checked = AutoStart };
            auto.CheckedChanged += (s, e) => { AutoStart = auto.Checked; auto.Checked = AutoStart; };
            menu.Items.Add(auto);
            menu.Items.Add(new ToolStripSeparator());
            menu.Items.Add("Thoát ComfyUI", null, (s, e) => Quit());
            tray.ContextMenuStrip = menu;
            tray.DoubleClick += (s, e) => EnsureRunningAndOpen();

            bool reuseExisting;
            activePort = PickPort(out reuseExisting);
            SaveActiveUrl();

            if (reuseExisting)
            {
                SetTrayText("ComfyUI - đang chạy (:" + activePort + ")");
                if (!quiet) OpenWindow();
            }
            else
            {
                StartAndWait(!quiet);
                if (!quiet) ShowTip(4000, "Đang khởi động trên cổng " + activePort + ", cửa sổ sẽ tự mở...", ToolTipIcon.Info);
            }

            Application.ApplicationExit += (s, e) => { stopping = true; StopServer(); };
            Application.Run();
        }
    }

    static void SetTrayText(string text)
    {
        try
        {
            if (tray == null) return;
            tray.Text = text.Length > 63 ? text.Substring(0, 63) : text;
        }
        catch { }
    }

    static void ShowTip(int ms, string text, ToolTipIcon icon)
    {
        try
        {
            if (tray == null || string.IsNullOrEmpty(text)) return;
            string safe = text.Length > 240 ? text.Substring(0, 240) : text;
            tray.ShowBalloonTip(ms, "ComfyUI", safe, icon);
        }
        catch { }
    }

    static void OpenExplorer(string dir)
    {
        try
        {
            Directory.CreateDirectory(dir);
            Process.Start("explorer.exe", "\"" + dir + "\"");
        }
        catch { }
    }

    static void OpenTerminal()
    {
        try
        {
            string act = Path.Combine(root, "venv", "Scripts", "activate.bat");
            string cmdArgs = File.Exists(act)
                ? "/k \"title ComfyUI (venv) && call \"" + act + "\"\""
                : "/k \"title ComfyUI\"";
            Process.Start(new ProcessStartInfo("cmd.exe", cmdArgs) { WorkingDirectory = root, UseShellExecute = true });
        }
        catch (Exception e) { MessageBox.Show("Không mở được dòng lệnh: " + e.Message, "ComfyUI"); }
    }

    static void LoadSavedPort()
    {
        try
        {
            if (!File.Exists(urlFilePath)) return;
            string raw = File.ReadAllText(urlFilePath, Encoding.UTF8).Trim();
            Uri u;
            if (Uri.TryCreate(raw, UriKind.Absolute, out u) && u.Port > 0) activePort = u.Port;
        }
        catch { }
    }

    static void SaveActiveUrl()
    {
        try
        {
            Directory.CreateDirectory(Path.GetDirectoryName(urlFilePath));
            File.WriteAllText(urlFilePath, Url, new UTF8Encoding(false));
        }
        catch { }
    }

    static bool IsComfyUpOnPort(int port)
    {
        try
        {
            var req = (HttpWebRequest)WebRequest.Create("http://127.0.0.1:" + port + "/system_stats");
            req.Timeout = 1200;
            using (var res = (HttpWebResponse)req.GetResponse()) return res.StatusCode == HttpStatusCode.OK;
        }
        catch { return false; }
    }

    static bool IsUp() { return IsComfyUpOnPort(activePort); }

    static bool IsPortFree(int port)
    {
        TcpListener l = null;
        try
        {
            l = new TcpListener(IPAddress.Loopback, port);
            l.Start();
            return true;
        }
        catch { return false; }
        finally { if (l != null) try { l.Stop(); } catch { } }
    }

    static int PickPort(out bool reuseExisting)
    {
        if (IsComfyUpOnPort(8188)) { reuseExisting = true; return 8188; }
        if (IsPortFree(8188)) { reuseExisting = false; return 8188; }
        for (int p = 8189; p <= 8198; p++)
        {
            if (IsComfyUpOnPort(p)) { reuseExisting = true; return p; }
        }
        for (int p = 8189; p <= 8198; p++)
        {
            if (IsPortFree(p)) { reuseExisting = false; return p; }
        }
        reuseExisting = false;
        return 8188;
    }

    static string ReadExtraArgs()
    {
        try
        {
            string extraFile = Path.Combine(root, "user", "comfyui-extra-args.txt");
            if (!File.Exists(extraFile)) return "";
            var parts = new List<string>();
            foreach (var raw in File.ReadAllLines(extraFile, Encoding.UTF8))
            {
                string line = raw.Trim();
                if (line.Length == 0 || line.StartsWith("#")) continue;
                parts.Add(line);
            }
            return string.Join(" ", parts);
        }
        catch { return ""; }
    }

    static void StartServer()
    {
        Directory.CreateDirectory(Path.GetDirectoryName(logPath));
        stopping = false;
        lock (logLock)
        {
            recentLines.Clear();
            if (currentLogWriter != null) { try { currentLogWriter.Dispose(); } catch { } currentLogWriter = null; }
            currentLogWriter = new StreamWriter(logPath, false, new UTF8Encoding(false)) { AutoFlush = true };
        }
        string baseArgs = "-s main.py --port " + activePort + " --windows-standalone-build --disable-auto-launch --enable-manager --enable-assets --disable-fast-disk";
        string extra = ReadExtraArgs();
        string allArgs = string.IsNullOrEmpty(extra) ? baseArgs : (baseArgs + " " + extra);
        var psi = new ProcessStartInfo(pyPath, allArgs)
        {
            WorkingDirectory = root,
            UseShellExecute = false,
            CreateNoWindow = true,
            RedirectStandardOutput = true,
            RedirectStandardError = true,
        };
        psi.EnvironmentVariables["PYTHONIOENCODING"] = "utf-8";
        var proc = new Process { StartInfo = psi, EnableRaisingEvents = true };
        DataReceivedEventHandler w = (s, e) =>
        {
            if (e.Data == null) return;
            lock (logLock)
            {
                if (currentLogWriter != null) { try { currentLogWriter.WriteLine(e.Data); } catch { } }
                recentLines.Enqueue(e.Data);
                while (recentLines.Count > 12) recentLines.Dequeue();
            }
        };
        proc.OutputDataReceived += w;
        proc.ErrorDataReceived += w;
        proc.Exited += (s, e) =>
        {
            if (stopping || busyAction) return;
            int code = 0;
            try { code = proc.ExitCode; } catch { }
            SetTrayText("ComfyUI - đã dừng (nhấp đúp bật lại)");
            ShowTip(8000, "Server ComfyUI vừa dừng bất ngờ (mã " + code + "). Nhấp đúp biểu tượng khay để bật lại hoặc chọn Xem nhật ký.", ToolTipIcon.Warning);
        };
        server = proc;
        proc.Start();
        proc.BeginOutputReadLine();
        proc.BeginErrorReadLine();
    }

    static void StartAndWait(bool openWhenReady)
    {
        StartServer();
        var waiter = new Thread(() =>
        {
            for (int i = 0; i < 300; i++)
            {
                if (stopping) return;
                if (server != null && server.HasExited) break;
                if (IsUp())
                {
                    SetTrayText("ComfyUI - đang chạy (:" + activePort + ")");
                    if (openWhenReady) OpenWindow();
                    return;
                }
                Thread.Sleep(1000);
            }
            if (!stopping)
            {
                SetTrayText("ComfyUI - lỗi khởi động");
                ShowTip(8000, "ComfyUI không khởi động được. Bấm chuột phải biểu tượng > Xem nhật ký server.", ToolTipIcon.Error);
            }
        });
        waiter.IsBackground = true;
        waiter.Start();
    }

    static void EnsureRunningAndOpen()
    {
        if (busyAction)
        {
            ShowTip(3000, "Đang xử lý cập nhật/khởi động lại, vui lòng chờ giây lát...", ToolTipIcon.Info);
            return;
        }
        if (IsUp())
        {
            OpenWindow();
            return;
        }
        if (server == null || server.HasExited)
        {
            bool reuse;
            activePort = PickPort(out reuse);
            SaveActiveUrl();
            if (reuse) { SetTrayText("ComfyUI - đang chạy (:" + activePort + ")"); OpenWindow(); return; }
            SetTrayText("ComfyUI - đang bật lại...");
            ShowTip(4000, "Đang bật lại ComfyUI...", ToolTipIcon.Info);
            StartAndWait(true);
        }
        else
        {
            ShowTip(3000, "ComfyUI đang khởi động, cửa sổ sẽ tự mở khi sẵn sàng...", ToolTipIcon.Info);
        }
    }

    static void RestartServer(bool openAfter)
    {
        if (busyAction) return;
        busyAction = true;
        var t = new Thread(() =>
        {
            try
            {
                SetTrayText("ComfyUI - đang khởi động lại...");
                ShowTip(3000, "Đang khởi động lại server ComfyUI...", ToolTipIcon.Info);
                stopping = true;
                StopServer();
                Thread.Sleep(600);
                bool reuse;
                activePort = PickPort(out reuse);
                SaveActiveUrl();
                if (!reuse)
                {
                    StartServer();
                    for (int i = 0; i < 300; i++)
                    {
                        if (server != null && server.HasExited) break;
                        if (IsUp()) break;
                        Thread.Sleep(1000);
                    }
                }
                if (IsUp())
                {
                    SetTrayText("ComfyUI - đang chạy (:" + activePort + ")");
                    ShowTip(4000, "Server ComfyUI đã khởi động lại sẵn sàng.", ToolTipIcon.Info);
                    if (openAfter) OpenWindow();
                }
                else
                {
                    SetTrayText("ComfyUI - lỗi khởi động");
                    ShowTip(8000, "Khởi động lại thất bại. Chọn Xem nhật ký server để kiểm tra.", ToolTipIcon.Error);
                }
            }
            finally { busyAction = false; }
        });
        t.IsBackground = true;
        t.Start();
    }

    static void FreeMemory()
    {
        var t = new Thread(() =>
        {
            try
            {
                if (!IsUp()) { ShowTip(3000, "ComfyUI chưa chạy.", ToolTipIcon.Warning); return; }
                var req = (HttpWebRequest)WebRequest.Create(Url + "/free");
                req.Method = "POST";
                req.ContentType = "application/json";
                req.Timeout = 8000;
                byte[] body = Encoding.UTF8.GetBytes("{\"unload_models\":true,\"free_memory\":true}");
                req.ContentLength = body.Length;
                using (var s = req.GetRequestStream()) s.Write(body, 0, body.Length);
                using (var res = (HttpWebResponse)req.GetResponse())
                {
                    ShowTip(3500, "Đã gỡ model khỏi GPU và giải phóng VRAM / RAM.", ToolTipIcon.Info);
                }
            }
            catch (Exception e) { ShowTip(5000, "Không giải phóng được VRAM: " + e.Message, ToolTipIcon.Error); }
        });
        t.IsBackground = true;
        t.Start();
    }

    static int RunTool(string exe, string args, StringBuilder outBuf, int timeoutMs)
    {
        var psi = new ProcessStartInfo(exe, args)
        {
            WorkingDirectory = root,
            UseShellExecute = false,
            CreateNoWindow = true,
            RedirectStandardOutput = true,
            RedirectStandardError = true,
        };
        psi.EnvironmentVariables["PYTHONIOENCODING"] = "utf-8";
        psi.EnvironmentVariables["GIT_TERMINAL_PROMPT"] = "0";
        using (var p = new Process { StartInfo = psi })
        {
            DataReceivedEventHandler h = (s, e) => { if (e.Data != null) lock (outBuf) outBuf.AppendLine(e.Data); };
            p.OutputDataReceived += h;
            p.ErrorDataReceived += h;
            p.Start();
            p.BeginOutputReadLine();
            p.BeginErrorReadLine();
            if (!p.WaitForExit(timeoutMs))
            {
                try { p.Kill(); } catch { }
                return -1;
            }
            p.WaitForExit();
            return p.ExitCode;
        }
    }

    static string ReadComfyVersion()
    {
        try
        {
            string vf = Path.Combine(root, "comfyui_version.py");
            if (!File.Exists(vf)) return "";
            foreach (var line in File.ReadAllLines(vf, Encoding.UTF8))
            {
                int q1 = line.IndexOf('"');
                int q2 = line.LastIndexOf('"');
                if (line.Contains("__version__") && q1 >= 0 && q2 > q1)
                    return line.Substring(q1 + 1, q2 - q1 - 1);
            }
        }
        catch { }
        return "";
    }

    static int UpgradeRequirements(StringBuilder log)
    {
        // Ưu tiên uv nếu máy có sẵn (nhanh hơn nhiều, giữ nguyên PyTorch CUDA đã cài); không có thì dùng pip trong venv.
        try
        {
            int rc = RunTool("uv", "pip install --python \"" + pyPath + "\" -r requirements.txt -r manager_requirements.txt", log, 600000);
            if (rc == 0) return 0;
        }
        catch { }
        return RunTool(pyPath, "-m pip install -r requirements.txt -r manager_requirements.txt", log, 600000);
    }

    static void UpdateComfyUI()
    {
        if (busyAction)
        {
            ShowTip(3000, "Đang có tác vụ cập nhật/khởi động lại khác đang chạy.", ToolTipIcon.Info);
            return;
        }
        var ans = MessageBox.Show(
            "Tự động tạo nhánh sao lưu (backup/*), kéo bản mới nhất từ Comfy-Org/ComfyUI (upstream/master), nâng cấp gói Python (giữ nguyên PyTorch CUDA) rồi khởi động lại server?",
            "Cập nhật ComfyUI", MessageBoxButtons.YesNo, MessageBoxIcon.Question);
        if (ans != DialogResult.Yes) return;

        busyAction = true;
        var t = new Thread(() =>
        {
            var log = new StringBuilder();
            string stamp = DateTime.Now.ToString("yyyyMMdd-HHmmss");
            string backupBranch = "backup/" + stamp;
            try
            {
                SetTrayText("ComfyUI - đang cập nhật...");
                ShowTip(5000, "Đang tạo bản sao lưu " + backupBranch + " và cập nhật ComfyUI...", ToolTipIcon.Info);

                string snapDir = Path.Combine(root, "user", "snapshots");
                Directory.CreateDirectory(snapDir);
                var pipSnap = new StringBuilder();
                RunTool(pyPath, "-m pip freeze", pipSnap, 60000);
                File.WriteAllText(Path.Combine(snapDir, stamp + "-pip.txt"), pipSnap.ToString(), new UTF8Encoding(false));

                log.AppendLine("=== Update started " + DateTime.Now.ToString("s") + " ===");
                RunTool("git", "branch " + backupBranch + " HEAD", log, 30000);
                log.AppendLine("[BACKUP] " + backupBranch);

                stopping = true;
                StopServer();
                Thread.Sleep(600);

                if (RunTool("git", "fetch upstream --tags", log, 300000) != 0)
                    throw new Exception("Không kết nối được upstream GitHub (kiểm tra mạng).");

                if (RunTool("git", "merge --no-edit upstream/master", log, 180000) != 0)
                {
                    RunTool("git", "merge --abort", log, 30000);
                    throw new Exception("Gộp mã nguồn bị xung đột — đã tự huỷ gộp và giữ nguyên bản cũ.");
                }

                if (UpgradeRequirements(log) != 0)
                    throw new Exception("Nâng cấp gói Python chưa hoàn tất (xem user\\comfyui-update.log).");

                File.WriteAllText(updateLogPath, log.ToString(), new UTF8Encoding(false));
                string ver = ReadComfyVersion();

                bool reuse;
                activePort = PickPort(out reuse);
                SaveActiveUrl();
                if (!reuse) StartServer();
                for (int i = 0; i < 300; i++)
                {
                    if (IsUp()) break;
                    if (server != null && server.HasExited) break;
                    Thread.Sleep(1000);
                }
                SetTrayText("ComfyUI - đang chạy (:" + activePort + ")");
                ShowTip(6000, "Đã cập nhật xong ComfyUI " + (string.IsNullOrEmpty(ver) ? "" : ("v" + ver + " ")) + "(sao lưu: " + backupBranch + ").", ToolTipIcon.Info);
            }
            catch (Exception e)
            {
                log.AppendLine("[ERROR] " + e.Message);
                try { File.WriteAllText(updateLogPath, log.ToString(), new UTF8Encoding(false)); } catch { }
                bool reuse;
                activePort = PickPort(out reuse);
                SaveActiveUrl();
                if (!reuse) StartAndWait(false);
                ShowTip(8000, "Cập nhật lỗi: " + e.Message, ToolTipIcon.Error);
            }
            finally { busyAction = false; }
        });
        t.IsBackground = true;
        t.Start();
    }

    static void RollbackComfyUI()
    {
        if (busyAction) return;
        var buf = new StringBuilder();
        RunTool("git", "for-each-ref --sort=-creatordate --format=%(refname:short) refs/heads/backup/", buf, 15000);
        string latest = "";
        foreach (var raw in buf.ToString().Split(new[] { '\r', '\n' }, StringSplitOptions.RemoveEmptyEntries))
        {
            latest = raw.Trim();
            if (latest.Length > 0) break;
        }
        if (string.IsNullOrEmpty(latest))
        {
            MessageBox.Show("Chưa có bản sao lưu nào.\nMỗi lần bấm 'Cập nhật ComfyUI', hệ thống sẽ tự lưu một nhánh backup/* để khôi phục khi cần.",
                "Khôi phục ComfyUI", MessageBoxButtons.OK, MessageBoxIcon.Information);
            return;
        }
        var ans = MessageBox.Show(
            "Khôi phục ComfyUI về bản sao lưu gần nhất (" + latest + ") và khởi động lại server?",
            "Khôi phục ComfyUI", MessageBoxButtons.YesNo, MessageBoxIcon.Warning);
        if (ans != DialogResult.Yes) return;

        busyAction = true;
        var t = new Thread(() =>
        {
            var log = new StringBuilder();
            try
            {
                SetTrayText("ComfyUI - đang khôi phục...");
                ShowTip(4000, "Đang khôi phục về " + latest + "...", ToolTipIcon.Info);
                stopping = true;
                StopServer();
                Thread.Sleep(600);

                if (RunTool("git", "reset --hard " + latest, log, 60000) != 0)
                    throw new Exception("git reset thất bại.");
                UpgradeRequirements(log);
                File.WriteAllText(updateLogPath, log.ToString(), new UTF8Encoding(false));

                bool reuse;
                activePort = PickPort(out reuse);
                SaveActiveUrl();
                if (!reuse) StartAndWait(false);
                ShowTip(5000, "Đã khôi phục về " + latest + ", đang bật lại server.", ToolTipIcon.Info);
            }
            catch (Exception e)
            {
                ShowTip(8000, "Khôi phục lỗi: " + e.Message, ToolTipIcon.Error);
            }
            finally { busyAction = false; }
        });
        t.IsBackground = true;
        t.Start();
    }

    static void OpenWindow()
    {
        string[] edges = {
            Environment.ExpandEnvironmentVariables(@"%ProgramFiles(x86)%\Microsoft\Edge\Application\msedge.exe"),
            Environment.ExpandEnvironmentVariables(@"%ProgramFiles%\Microsoft\Edge\Application\msedge.exe"),
            Environment.ExpandEnvironmentVariables(@"%ProgramFiles%\Google\Chrome\Application\chrome.exe"),
        };
        foreach (var b in edges)
        {
            if (File.Exists(b))
            {
                Process.Start(b, "--app=" + Url + " --start-maximized");
                // Trình duyệt đang chạy sẵn thì bỏ qua --start-maximized: tự phóng to cửa sổ ComfyUI.
                new Thread(MaximizeSoon) { IsBackground = true }.Start();
                return;
            }
        }
        Process.Start(Url);
    }

    delegate bool EnumProc(IntPtr h, IntPtr p);
    [DllImport("user32.dll")] static extern bool EnumWindows(EnumProc cb, IntPtr p);
    [DllImport("user32.dll", CharSet = CharSet.Unicode)] static extern int GetWindowText(IntPtr h, StringBuilder sb, int n);
    [DllImport("user32.dll")] static extern bool IsWindowVisible(IntPtr h);
    [DllImport("user32.dll")] static extern bool IsZoomed(IntPtr h);
    [DllImport("user32.dll")] static extern bool ShowWindow(IntPtr h, int cmd);
    [DllImport("user32.dll")] static extern bool SetForegroundWindow(IntPtr h);

    static void MaximizeSoon()
    {
        // Chờ tối đa 20 giây cho cửa sổ app hiện ra (tiêu đề có "ComfyUI"), rồi phóng to.
        var seen = new HashSet<IntPtr>();
        for (int i = 0; i < 40; i++)
        {
            Thread.Sleep(500);
            EnumWindows((h, p) =>
            {
                if (!IsWindowVisible(h)) return true;
                var sb = new StringBuilder(512);
                GetWindowText(h, sb, sb.Capacity);
                if (sb.ToString().EndsWith("ComfyUI"))
                {
                    if (seen.Add(h)) { if (!IsZoomed(h)) ShowWindow(h, 3); SetForegroundWindow(h); } // SW_MAXIMIZE, mỗi cửa sổ một lần
                }
                return true;
            }, IntPtr.Zero);
        }
    }

    static void StopServer()
    {
        try
        {
            if (server != null && !server.HasExited)
            {
                // Tắt cả tiến trình con của python.
                Process.Start(new ProcessStartInfo("taskkill", "/PID " + server.Id + " /T /F") { CreateNoWindow = true, UseShellExecute = false }).WaitForExit(5000);
            }
        }
        catch { }
        lock (logLock)
        {
            if (currentLogWriter != null) { try { currentLogWriter.Dispose(); } catch { } currentLogWriter = null; }
        }
    }

    static void Quit()
    {
        stopping = true;
        tray.Visible = false;
        StopServer();
        Application.Exit();
    }
}
