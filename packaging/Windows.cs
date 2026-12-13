using System;
using System.Diagnostics;
using System.IO;
using System.IO.Compression;
using System.Reflection;
using System.Windows.Forms;

class TripAssistant
{
    [STAThread]
    static int Main(string[] args)
    {
        bool check = args.Length == 1 && args[0] == "--check";
        try {
            var home = Path.Combine(Environment.GetFolderPath(
                Environment.SpecialFolder.LocalApplicationData), "PersonalTripAssistant");
            Directory.CreateDirectory(home);
            var assembly = Assembly.GetExecutingAssembly();
            var runtime = Path.Combine(home, "app-" + assembly.ManifestModule.ModuleVersionId.ToString("N").Substring(0, 12));
            if (!Directory.Exists(runtime)) {
                var stage = runtime + ".tmp-" + Process.GetCurrentProcess().Id;
                var splash = new Form { Text = "个人出行助手", Width = 380, Height = 110,
                    StartPosition = FormStartPosition.CenterScreen, ControlBox = false };
                splash.Controls.Add(new Label { Text = "首次启动，正在准备本地环境，请稍候…", AutoSize = true, Left = 34, Top = 30 });
                if (!check) { splash.Show(); splash.Refresh(); }
                using (var file = assembly.GetManifestResourceStream("runtime.zip"))
                using (var archive = new ZipArchive(file)) {
                    archive.ExtractToDirectory(stage);
                }
                Directory.Move(stage, runtime);
                splash.Dispose();
            }
            var data = Directory.CreateDirectory(Path.Combine(home, "data")).FullName;
            Directory.CreateDirectory(Path.Combine(data, ".streamlit"));
            File.Copy(Path.Combine(runtime, "config.toml"), Path.Combine(data, ".streamlit", "config.toml"), true);
            var start = new ProcessStartInfo(Path.Combine(runtime, "python.exe"),
                check ? "-I -X utf8 -m trip_assistant.launcher --no-browser" : "-I -X utf8 -m trip_assistant.desktop");
            start.WorkingDirectory = data;
            start.UseShellExecute = false;
            start.CreateNoWindow = true;
            start.EnvironmentVariables["PYTHONUTF8"] = "1";
            start.EnvironmentVariables["TRIP_DESKTOP"] = "1";
            var child = Process.Start(start);
            if (check) return child.Id;
            child.WaitForExit();
            if (child.ExitCode != 0) throw new Exception("应用未能启动，请重新下载完整安装包。");
            return 0;
        } catch (Exception error) {
            if (check) return 1;
            MessageBox.Show(error.Message, "个人出行助手");
            return 1;
        }
    }
}
