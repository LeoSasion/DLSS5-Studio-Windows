using System;
using System.IO;
using System.Diagnostics;
using System.Drawing;
using System.Security.Cryptography;
using System.Web.Script.Serialization;
using System.Windows.Forms;
using System.Threading.Tasks;

sealed class WindowsUpdate {
    const string Title = "DLSS Studio 更新 · RELEASE_TAG";

    static void Verify(string file, string sha) {
        if(!File.Exists(file))throw new IOException("缺少 " + Path.GetFileName(file) + "，请完整解压更新包并选择工作台目录。");
        using(var stream = File.OpenRead(file))
        using(var hash = SHA256.Create()) {
            if(BitConverter.ToString(hash.ComputeHash(stream)).Replace("-","").ToLowerInvariant()!=sha)
                throw new IOException("文件校验失败，请重新下载或改用完整包。\n" + Path.GetFileName(file));
        }
    }

    static void Install(string folder) {
        string update=AppDomain.CurrentDomain.BaseDirectory;
        string python=Path.Combine(folder,@"runtime\python.exe");
        string script=Path.Combine(update,"install.py");
        string patch=Path.Combine(update,"patch.zip");
        Verify(script,"SCRIPT_SHA");
        Verify(patch,"PATCH_SHA");
        Verify(python,"PYTHON_SHA");
        Verify(Path.Combine(folder,@"runtime\python310.dll"),"DLL_SHA");
        Verify(Path.Combine(folder,@"tools\incremental_update.py"),"TOOLS_SHA");
        string args="-X utf8 -B \""+script+"\" manual \""+patch+"\" PATCH_SHA RELEASE_TAG";
        using(var child=Process.Start(new ProcessStartInfo(python,args){
            WorkingDirectory=folder,UseShellExecute=false,CreateNoWindow=true,RedirectStandardOutput=true
        })){
            var text=child.StandardOutput.ReadToEnd();
            child.WaitForExit();
            if(child.ExitCode!=0 || !text.Contains("RELEASE_TAG")){
                var error=new JavaScriptSerializer().Deserialize<Reply>(text);
                throw new IOException(error!=null && !String.IsNullOrEmpty(error.error) ? error.error :
                    "安装失败。请关闭工作台，确认目标目录后重试。");
            }
        }
    }

    public class Reply { public string error {get;set;} }

    [STAThread] static int Main(string[] args){
        if(args.Length==2 && args[0]=="--update-test"){
            try{ Install(Path.GetFullPath(args[1]));return 0; }catch(Exception){return 1;}
        }
        Application.EnableVisualStyles();
        using(var picker=new FolderBrowserDialog()){
            picker.Description="请先关闭工作台，再选择包含 DLSS Studio.exe 的原目录（preview.13 或更新版本）。";
            picker.ShowNewFolderButton=false;
            picker.SelectedPath=Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData),@"Programs\DLSS Studio");
            if(picker.ShowDialog()!=DialogResult.OK)return 0;
            var folder=picker.SelectedPath;
            if(MessageBox.Show("将更新以下工作台，保留素材、记录和设置。\n"+folder+"\n\n确认已关闭工作台并继续？",
                Title,MessageBoxButtons.OKCancel,MessageBoxIcon.Question)!=DialogResult.OK)return 0;
            using(var form=new Form{Text=Title,StartPosition=FormStartPosition.CenterScreen,ClientSize=new Size(410,90),
                FormBorderStyle=FormBorderStyle.FixedDialog,ControlBox=false}){
                form.Controls.Add(new Label{Text="正在校验运行环境、备份并更新工作台，请稍候…",AutoSize=true,Location=new Point(18,20)});
                form.Controls.Add(new ProgressBar{Style=ProgressBarStyle.Marquee,Location=new Point(18,53),Size=new Size(370,12)});
                form.Shown+=async(s,e)=>{
                    try {
                        await Task.Run(()=>Install(folder));
                        MessageBox.Show(form,"更新完成。请从原目录打开 DLSS Studio.exe。",Title);
                    } catch(Exception ex){MessageBox.Show(form,ex.Message,Title,MessageBoxButtons.OK,MessageBoxIcon.Error);}
                    finally {form.Close();}
                };
                Application.Run(form);
            }
        }
        return 0;
    }
}
