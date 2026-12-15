// Windows desktop installer for the portable package. The package itself
// remains movable, and installation never writes to the machine registry.
using System;
using System.Diagnostics;
using System.Drawing;
using System.IO;
using System.IO.Compression;
using System.Linq;
using System.Reflection;
using System.Security.Cryptography;
using System.Text.RegularExpressions;
using System.Threading.Tasks;
using System.Windows.Forms;

sealed class WindowsSetup : Form {
    const string Product = "DLSS Studio";
    const string Launcher = Product + ".exe";
    const string Sha256 = "PAYLOAD_SHA256";
    const long RequiredBytes = PAYLOAD_SIZE;
    static readonly Regex DeviceName = new Regex(@"^(CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9]) *(?:\.|$)",
        RegexOptions.IgnoreCase | RegexOptions.CultureInvariant);
    readonly TextBox folder = new TextBox { Width = 432, AccessibleName = "安装位置" };
    readonly Button browse = new Button { Text = "浏览", Size = new Size(56, 30) };
    readonly Button install = new Button { Text = "安装", Size = new Size(106, 34) };
    readonly CheckBox desktop = new CheckBox { Text = "创建桌面快捷方式", AutoSize = true };
    readonly CheckBox launch = new CheckBox { Text = "安装完成后启动", AutoSize = true, Checked = true };
    readonly ProgressBar progress = new ProgressBar { Size = new Size(500, 8) };
    readonly Label status = new Label { Size = new Size(380, 48) };
    bool running;

    WindowsSetup() {
        Text = "安装 " + Product;
        StartPosition = FormStartPosition.CenterScreen;
        Icon = Icon.ExtractAssociatedIcon(Application.ExecutablePath);
        FormBorderStyle = FormBorderStyle.FixedDialog;
        MaximizeBox = false;
        Font = new Font("Microsoft YaHei UI", 10);
        AutoScaleDimensions = new SizeF(96, 96);
        AutoScaleMode = AutoScaleMode.Dpi;
        ClientSize = new Size(548, 302);
        var title = new Label { Text = Product, AutoSize = true, Font = new Font(Font.FontFamily, 17, FontStyle.Bold) };
        var subtitle = new Label { Text = "安装到当前账户并添加到开始菜单，无需管理员权限。", AutoSize = true };
        var label = new Label { Text = "安装位置", AutoSize = true };
        folder.Text = Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData), "Programs", Product);
        status.Text = String.Format("解压后约 {0:F1} GB，请使用新目录或空目录。", RequiredBytes / 1e9);
        Add(title, 24, 16);
        Add(subtitle, 24, 56);
        Add(label, 24, 93);
        Add(folder, 24, 120);
        Add(browse, 468, 118);
        Add(desktop, 24, 164);
        Add(launch, 234, 164);
        Add(progress, 24, 209);
        Add(status, 24, 241);
        Add(install, 418, 235);
        AcceptButton = install;
        FormClosing += (s, e) => { if (running) e.Cancel = true; };
        browse.Click += (s, e) => {
            using (var picker = new FolderBrowserDialog { Description = "选择放置 DLSS Studio 文件夹的位置" }) {
                if (picker.ShowDialog(this) == DialogResult.OK) {
                    string path = picker.SelectedPath;
                    folder.Text = String.Equals(Path.GetFileName(path), Product, StringComparison.OrdinalIgnoreCase)
                        ? path : Path.Combine(path, Product);
                }
            }
        };
        install.Click += (s, e) => Install();
    }

    void Add(Control child, int x, int y) {
        child.Location = new Point(x, y);
        Controls.Add(child);
    }

    static string Destination(string path) {
        if (String.IsNullOrWhiteSpace(path) || !Regex.IsMatch(path, @"^([A-Za-z]:[\\/]|\\\\[^\\?.][^\\]*\\[^\\]+\\)"))
            throw new IOException("请选择完整的安装路径。");
        string target = Path.GetFullPath(path).TrimEnd('\\');
        if (String.IsNullOrEmpty(Path.GetDirectoryName(target)) || File.Exists(target))
            throw new IOException("请选择有效的安装文件夹。");
        if (Directory.Exists(target) && ((File.GetAttributes(target) & FileAttributes.ReparsePoint) != 0
            || Directory.EnumerateFileSystemEntries(target).Any()))
            throw new IOException("目标目录非空或是链接，请更换目录。已有工作台请使用更新包升级。");
        return target;
    }

    static string EntryName(ZipArchiveEntry entry, string root, string staging) {
        string[] parts = entry.FullName.Split('/');
        if (parts.Length < 2 || parts[0] != root || parts.Any(p => p.Length == 0 || p.TrimEnd(' ', '.') != p ||
                DeviceName.IsMatch(p) || p.IndexOfAny(Path.GetInvalidFileNameChars()) >= 0))
            throw new InvalidDataException("安装包包含无效路径。");
        string path = Path.GetFullPath(Path.Combine(staging, Path.Combine(parts.Skip(1).ToArray())));
        if (!path.StartsWith(staging + "\\", StringComparison.OrdinalIgnoreCase))
            throw new InvalidDataException("安装路径越界。");
        return path;
    }

    static void Extract(string target, Action<int> report) {
        if (target[1] == ':' && new DriveInfo(Path.GetPathRoot(target)).AvailableFreeSpace < RequiredBytes)
            throw new IOException("磁盘空间不足，请更换安装位置或清理磁盘空间。");
        using (var stream = Assembly.GetExecutingAssembly().GetManifestResourceStream("portable.zip")) {
            using (var sha = SHA256.Create()) {
                if (BitConverter.ToString(sha.ComputeHash(stream)).Replace("-", "").ToLowerInvariant() != Sha256)
                    throw new InvalidDataException("安装包校验失败，请重新下载。");
            }
            stream.Position = 0;
            report(5);
            string parent = Path.GetDirectoryName(target);
            string staging = Path.Combine(parent, ".dlss-" + Guid.NewGuid().ToString("N"));
            Directory.CreateDirectory(staging);
            try {
                using (var zip = new ZipArchive(stream, ZipArchiveMode.Read)) {
                    string root = zip.Entries.First().FullName.Split('/')[0];
                    long total = 0;
                    int last = 5;
                    foreach (var entry in zip.Entries) {
                        string path = EntryName(entry, root, staging);
                        Directory.CreateDirectory(Path.GetDirectoryName(path));
                        using (var input = entry.Open())
                        using (var output = new FileStream(path, FileMode.CreateNew, FileAccess.Write, FileShare.None)) {
                            input.CopyTo(output);
                            if (output.Length != entry.Length) throw new InvalidDataException("文件解压不完整。");
                            total += output.Length;
                        }
                        int percent = (int)(5 + 94 * total / RequiredBytes);
                        if (percent != last) { report(percent); last = percent; }
                    }
                    if (total != RequiredBytes || !File.Exists(Path.Combine(staging, Launcher)))
                        throw new InvalidDataException("安装内容不完整。");
                }
                Destination(target);
                if (Directory.Exists(target)) Directory.Delete(target, false);
                Directory.Move(staging, target);
            } catch {
                // Only our generated staging directory is disposable, never the selected target.
                if (Directory.Exists(staging) && (File.GetAttributes(staging) & FileAttributes.ReparsePoint) == 0)
                    Directory.Delete(staging, true);
                throw;
            }
        }
        report(100);
    }

    static void Shortcut(string target, Environment.SpecialFolder folder) {
        string directory = Environment.GetFolderPath(folder, Environment.SpecialFolderOption.Create);
        if (String.IsNullOrEmpty(directory)) throw new IOException("未找到快捷方式目录。");
        string path = Path.Combine(directory, Product + ".lnk");
        for (int i = 2; File.Exists(path); ++i)
            path = Path.Combine(directory, Product + " (" + i + ").lnk");
        dynamic shell = Activator.CreateInstance(Type.GetTypeFromProgID("WScript.Shell", true));
        dynamic link = shell.CreateShortcut(path);
        link.TargetPath = Path.Combine(target, Launcher);
        link.WorkingDirectory = target;
        link.Save();
    }

    async void Install() {
        if (running) return;
        running = true;
        folder.Enabled = browse.Enabled = desktop.Enabled = launch.Enabled = install.Enabled = false;
        string target;
        try {
            target = Destination(folder.Text.Trim());
            status.Text = "正在校验安装包…";
            await Task.Run(() => Extract(target, percent => Invoke((Action)(() => {
                progress.Value = percent;
                status.Text = "正在安装  " + percent + "%";
            }))));
        } catch (Exception error) {
            running = false;
            folder.Enabled = browse.Enabled = desktop.Enabled = launch.Enabled = install.Enabled = true;
            progress.Value = 0;
            status.Text = "安装未完成，请检查目录和磁盘空间。";
            MessageBox.Show(this, error.Message, "安装未完成", MessageBoxButtons.OK, MessageBoxIcon.Warning);
            return;
        }
        status.Text = "安装完成";
        try {
            Shortcut(target, Environment.SpecialFolder.Programs);
            if (desktop.Checked) Shortcut(target, Environment.SpecialFolder.DesktopDirectory);
            if (launch.Checked)
                Process.Start(new ProcessStartInfo(Path.Combine(target, Launcher)) { WorkingDirectory = target, UseShellExecute = false });
            else MessageBox.Show(this, "已安装到 " + target, "安装完成");
        } catch (Exception error) {
            MessageBox.Show(this, error.Message + "\n可直接打开 " + Path.Combine(target, Launcher), "安装已完成");
        }
        running = false;
        Close();
    }

    [STAThread]
    static int Main(string[] args) {
        AppContext.SetSwitch("Switch.System.IO.UseLegacyPathHandling", false);
        AppContext.SetSwitch("Switch.System.IO.BlockLongPaths", false);
        if (args.Length != 0) {
            if (args.Length != 2 || args[0] != "--install-test") return 2;
            try {
                Extract(Destination(args[1]), percent => {});
                return 0;
            } catch (Exception error) {
                byte[] message = System.Text.Encoding.UTF8.GetBytes(error.Message + Environment.NewLine);
                Console.OpenStandardError().Write(message, 0, message.Length);
                return 1;
            }
        }
        Application.EnableVisualStyles();
        Application.SetCompatibleTextRenderingDefault(false);
        Application.Run(new WindowsSetup());
        return 0;
    }
}
