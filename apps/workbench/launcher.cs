using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.Drawing;
using System.Drawing.Drawing2D;
using System.Drawing.Text;
using System.IO;
using System.Net;
using System.Net.NetworkInformation;
using System.Reflection;
using System.Runtime.InteropServices;
using System.Threading;
using System.Threading.Tasks;
using System.Web.Script.Serialization;
using System.Windows.Forms;
using Microsoft.Web.WebView2.Core;
using Microsoft.Web.WebView2.WinForms;
using Microsoft.Win32;

namespace AutoGradeLauncher
{
    static class NativeWin32
    {
        public const int SW_RESTORE = 9;
        public const int SW_SHOW = 5;

        public delegate bool EnumWindowsProc(IntPtr hWnd, IntPtr lParam);

        [DllImport("user32.dll")]
        public static extern bool EnumWindows(EnumWindowsProc lpEnumFunc, IntPtr lParam);

        [DllImport("user32.dll")]
        public static extern bool IsWindowVisible(IntPtr hWnd);

        [DllImport("user32.dll")]
        public static extern bool IsIconic(IntPtr hWnd);

        [DllImport("user32.dll")]
        public static extern bool ShowWindow(IntPtr hWnd, int nCmdShow);

        [DllImport("user32.dll")]
        public static extern bool SetForegroundWindow(IntPtr hWnd);

        [DllImport("user32.dll", CharSet = CharSet.Unicode)]
        public static extern int GetWindowText(IntPtr hWnd, System.Text.StringBuilder lpString, int nMaxCount);

        [DllImport("user32.dll")]
        public static extern int GetWindowTextLength(IntPtr hWnd);

        [DllImport("user32.dll")]
        public static extern bool SetProcessDPIAware();

        [DllImport("user32.dll")]
        public static extern bool SetProcessDpiAwarenessContext(IntPtr value);

        [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
        public static extern bool SetDllDirectory(string lpPathName);

        [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
        public static extern IntPtr LoadLibrary(string lpFileName);

        public static void EnableDpiAwareness()
        {
            try
            {
                // DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = (HANDLE)-4
                if (SetProcessDpiAwarenessContext(new IntPtr(-4)))
                    return;
            }
            catch { }
            try { SetProcessDPIAware(); } catch { }
        }

        public static bool ActivateExistingWorkbenchWindow(string targetTitle)
        {
            IntPtr found = IntPtr.Zero;
            EnumWindows(delegate(IntPtr hWnd, IntPtr lParam)
            {
                if (!IsWindowVisible(hWnd)) return true;
                int len = GetWindowTextLength(hWnd);
                if (len <= 0) return true;
                var sb = new System.Text.StringBuilder(len + 1);
                GetWindowText(hWnd, sb, sb.Capacity);
                string title = sb.ToString();
                if (string.Equals(title, targetTitle, StringComparison.Ordinal) ||
                    title.StartsWith(targetTitle + " ", StringComparison.Ordinal))
                {
                    found = hWnd;
                    return false;
                }
                return true;
            }, IntPtr.Zero);

            if (found != IntPtr.Zero)
            {
                if (IsIconic(found)) ShowWindow(found, SW_RESTORE);
                else ShowWindow(found, SW_SHOW);
                SetForegroundWindow(found);
                return true;
            }
            return false;
        }
    }

    // 现代 Windows Vista/Win10/Win11 原生选文件夹 COM 对话框（在 STA UI 线程直接执行，永不死锁）
    static class NativeFolderPicker
    {
        [ComImport]
        [Guid("DC1C5A9C-E88A-4dde-A5A1-60F82A20AEF7")]
        private class FileOpenDialogRCW { }

        [ComImport]
        [Guid("42f85136-db7e-439c-85f1-e4075d135fc8")]
        [InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
        private interface IFileOpenDialog
        {
            [PreserveSig] int Show(IntPtr parent);
            void SetFileTypes(uint cFileTypes, IntPtr rgFilterSpec);
            void SetFileTypeIndex(uint iFileType);
            void GetFileTypeIndex(out uint piFileType);
            void Advise(IntPtr pfde, out uint pdwCookie);
            void Unadvise(uint dwCookie);
            void SetOptions(uint fos);
            void GetOptions(out uint pfos);
            void SetDefaultFolder(IShellItem psi);
            void SetFolder(IShellItem psi);
            void GetFolder(out IShellItem ppsi);
            void GetCurrentSelection(out IShellItem ppsi);
            void SetFileName([MarshalAs(UnmanagedType.LPWStr)] string pszName);
            void GetFileName([MarshalAs(UnmanagedType.LPWStr)] out string pszName);
            void SetTitle([MarshalAs(UnmanagedType.LPWStr)] string pszTitle);
            void SetOkButtonLabel([MarshalAs(UnmanagedType.LPWStr)] string pszText);
            void SetFileNameLabel([MarshalAs(UnmanagedType.LPWStr)] string pszLabel);
            void GetResult(out IShellItem ppsi);
            void AddPlace(IShellItem psi, int alignment);
            void SetDefaultExtension([MarshalAs(UnmanagedType.LPWStr)] string pszDefaultExtension);
            void Close(int hr);
            void SetClientGuid(ref Guid guid);
            void ClearClientData();
            void SetFilter(IntPtr pFilter);
        }

        [ComImport]
        [Guid("43826D1E-E718-42EE-BC55-A1E261C37BFE")]
        [InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
        private interface IShellItem
        {
            void BindToHandler(IntPtr pbc, ref Guid bhid, ref Guid riid, out IntPtr ppv);
            void GetParent(out IShellItem ppsi);
            void GetDisplayName(uint sigdnName, [MarshalAs(UnmanagedType.LPWStr)] out string ppszName);
            void GetAttributes(uint sfgaoMask, out uint psfgaoAttribs);
            void Compare(IShellItem psi, uint hint, out int piOrder);
        }

        [DllImport("shell32.dll", CharSet = CharSet.Unicode, PreserveSig = true)]
        private static extern int SHCreateItemFromParsingName(
            [MarshalAs(UnmanagedType.LPWStr)] string pszPath,
            IntPtr pbc,
            ref Guid riid,
            [MarshalAs(UnmanagedType.Interface)] out IShellItem ppv);

        private const uint FOS_PICKFOLDERS = 0x00000020;
        private const uint FOS_FORCEFILESYSTEM = 0x00000040;
        private const uint FOS_PATHMUSTEXIST = 0x00000800;
        private const uint SIGDN_FILESYSPATH = 0x80058000;

        public static string PickFolder(IWin32Window owner, string initialDir, string title)
        {
            try
            {
                var dlg = (IFileOpenDialog)new FileOpenDialogRCW();
                try
                {
                    uint opts;
                    dlg.GetOptions(out opts);
                    dlg.SetOptions(opts | FOS_PICKFOLDERS | FOS_FORCEFILESYSTEM | FOS_PATHMUSTEXIST);
                    if (!string.IsNullOrEmpty(title)) dlg.SetTitle(title);

                    if (!string.IsNullOrEmpty(initialDir) && Directory.Exists(initialDir))
                    {
                        Guid iid = typeof(IShellItem).GUID;
                        IShellItem item;
                        if (SHCreateItemFromParsingName(initialDir, IntPtr.Zero, ref iid, out item) == 0 && item != null)
                        {
                            dlg.SetFolder(item);
                            Marshal.ReleaseComObject(item);
                        }
                    }

                    IntPtr hwnd = owner != null ? owner.Handle : IntPtr.Zero;
                    int hr = dlg.Show(hwnd);
                    if (hr == 0)
                    {
                        IShellItem res;
                        dlg.GetResult(out res);
                        if (res != null)
                        {
                            try
                            {
                                string path;
                                res.GetDisplayName(SIGDN_FILESYSPATH, out path);
                                return path ?? "";
                            }
                            finally
                            {
                                Marshal.ReleaseComObject(res);
                            }
                        }
                    }
                    return "";
                }
                finally
                {
                    Marshal.ReleaseComObject(dlg);
                }
            }
            catch
            {
                using (var fbd = new FolderBrowserDialog())
                {
                    fbd.Description = title ?? "请选择文件夹";
                    if (!string.IsNullOrEmpty(initialDir) && Directory.Exists(initialDir))
                        fbd.SelectedPath = initialDir;
                    return fbd.ShowDialog(owner) == DialogResult.OK ? (fbd.SelectedPath ?? "") : "";
                }
            }
        }
    }

    sealed class BackendBootResult
    {
        public bool Ok;
        public string ErrorMessage;
    }

    // 毫秒级首屏暖宣纸风原生载入画布（窗口弹出即刻以 60fps 呈现，零白屏干等）
    sealed class SplashOverlayControl : Control
    {
        private readonly float _scale;
        private readonly System.Windows.Forms.Timer _animTimer;
        private readonly Stopwatch _clock = Stopwatch.StartNew();
        private string _statusText = "正在启动本地工作台引擎…";
        private bool _backendDone;
        private bool _webviewDone;
        private bool _navStarted;
        private bool _hasError;

        public SplashOverlayControl(float dpiScale)
        {
            _scale = dpiScale > 0.5f ? dpiScale : 1.0f;
            this.SetStyle(
                ControlStyles.AllPaintingInWmPaint |
                ControlStyles.UserPaint |
                ControlStyles.OptimizedDoubleBuffer |
                ControlStyles.ResizeRedraw,
                true
            );
            this.Dock = DockStyle.Fill;
            this.BackColor = Color.FromArgb(245, 236, 220);

            _animTimer = new System.Windows.Forms.Timer();
            _animTimer.Interval = 16;
            _animTimer.Tick += delegate
            {
                if (!this.IsDisposed && this.Visible) this.Invalidate();
            };
            _animTimer.Start();
        }

        public void SetProgress(string statusText, bool backendDone, bool webviewDone, bool navStarted, bool hasError)
        {
            _statusText = statusText ?? "";
            _backendDone = backendDone;
            _webviewDone = webviewDone;
            _navStarted = navStarted;
            _hasError = hasError;
            if (!this.IsDisposed && this.Visible) this.Invalidate();
        }

        public void StopAnimation()
        {
            try
            {
                if (_animTimer != null)
                {
                    _animTimer.Stop();
                    _animTimer.Dispose();
                }
            }
            catch { }
        }

        protected override void Dispose(bool disposing)
        {
            if (disposing) StopAnimation();
            base.Dispose(disposing);
        }

        private static GraphicsPath CreateRoundedRectPath(RectangleF rect, float radius)
        {
            var path = new GraphicsPath();
            float d = Math.Max(1f, Math.Min(radius * 2f, Math.Min(rect.Width, rect.Height)));
            path.AddArc(rect.X, rect.Y, d, d, 180, 90);
            path.AddArc(rect.Right - d, rect.Y, d, d, 270, 90);
            path.AddArc(rect.Right - d, rect.Bottom - d, d, d, 0, 90);
            path.AddArc(rect.X, rect.Bottom - d, d, d, 90, 90);
            path.CloseFigure();
            return path;
        }

        protected override void OnPaint(PaintEventArgs e)
        {
            Graphics g = e.Graphics;
            g.SmoothingMode = SmoothingMode.AntiAlias;
            g.TextRenderingHint = TextRenderingHint.ClearTypeGridFit;
            g.PixelOffsetMode = PixelOffsetMode.HighQuality;

            int w = Math.Max(1, this.ClientSize.Width);
            int h = Math.Max(1, this.ClientSize.Height);
            float cx = w * 0.5f;
            float cy = h * 0.46f;
            float s = _scale;
            double t = _clock.Elapsed.TotalSeconds;

            // 1. 暖宣纸柔和渐变底色 + 中央晨光微晕
            using (var bgBrush = new LinearGradientBrush(
                new Rectangle(0, 0, w, h),
                Color.FromArgb(248, 240, 223),
                Color.FromArgb(234, 217, 190),
                148f))
            {
                g.FillRectangle(bgBrush, 0, 0, w, h);
            }

            float glowR = Math.Max(220f * s, Math.Min(w, h) * 0.42f);
            using (var glowPath = new GraphicsPath())
            {
                glowPath.AddEllipse(cx - glowR, cy - glowR, glowR * 2f, glowR * 2f);
                using (var pgb = new PathGradientBrush(glowPath))
                {
                    pgb.CenterColor = Color.FromArgb(115, 255, 252, 244);
                    pgb.SurroundColors = new Color[] { Color.FromArgb(0, 255, 252, 244) };
                    g.FillPath(pgb, glowPath);
                }
            }

            // 2. 呼吸外光环（柔和琥珀金波纹）
            float pulse = (float)(0.5 - 0.5 * Math.Cos(t * 2.6));
            float boxSize = 72f * s;
            float haloExpand = (10f + 12f * pulse) * s;
            RectangleF haloRect = new RectangleF(
                cx - boxSize * 0.5f - haloExpand,
                cy - 54f * s - boxSize * 0.5f - haloExpand,
                boxSize + haloExpand * 2f,
                boxSize + haloExpand * 2f
            );
            using (var haloPath = CreateRoundedRectPath(haloRect, 26f * s))
            using (var haloBrush = new SolidBrush(Color.FromArgb((int)(28 + 24 * (1f - pulse)), 200, 103, 16)))
            {
                g.FillPath(haloBrush, haloPath);
            }

            // 3. 品牌徽章（「改」暖陶渐变压印）
            RectangleF logoRect = new RectangleF(
                cx - boxSize * 0.5f,
                cy - 54f * s - boxSize * 0.5f,
                boxSize,
                boxSize
            );
            RectangleF shadowRect = new RectangleF(logoRect.X, logoRect.Y + 6f * s, logoRect.Width, logoRect.Height);
            using (var shadowPath = CreateRoundedRectPath(shadowRect, 18f * s))
            using (var shadowBrush = new SolidBrush(Color.FromArgb(38, 120, 56, 16)))
            {
                g.FillPath(shadowBrush, shadowPath);
            }
            using (var logoPath = CreateRoundedRectPath(logoRect, 18f * s))
            using (var logoBrush = new LinearGradientBrush(logoRect, Color.FromArgb(224, 122, 36), Color.FromArgb(176, 74, 22), 135f))
            {
                g.FillPath(logoBrush, logoPath);
            }
            using (var logoFont = new Font("Microsoft YaHei UI", 26f, FontStyle.Bold, GraphicsUnit.Point))
            using (var whiteBrush = new SolidBrush(Color.White))
            using (var sf = new StringFormat { Alignment = StringAlignment.Center, LineAlignment = StringAlignment.Center })
            {
                RectangleF textRect = new RectangleF(logoRect.X, logoRect.Y - 1f * s, logoRect.Width, logoRect.Height);
                g.DrawString("改", logoFont, whiteBrush, textRect, sf);
            }

            // 4. 标题与实时阶段文案
            using (var titleFont = new Font("Microsoft YaHei UI", 16f, FontStyle.Bold, GraphicsUnit.Point))
            using (var subFont = new Font("Microsoft YaHei UI", 9.5f, FontStyle.Regular, GraphicsUnit.Point))
            using (var titleBrush = new SolidBrush(Color.FromArgb(36, 29, 21)))
            using (var subBrush = new SolidBrush(_hasError ? Color.FromArgb(185, 28, 28) : Color.FromArgb(112, 98, 82)))
            using (var sf = new StringFormat { Alignment = StringAlignment.Center, LineAlignment = StringAlignment.Center })
            {
                g.DrawString(Program.WindowTitle, titleFont, titleBrush, new RectangleF(cx - 220f * s, cy + 4f * s, 440f * s, 32f * s), sf);
                g.DrawString(_statusText, subFont, subBrush, new RectangleF(cx - 260f * s, cy + 36f * s, 520f * s, 24f * s), sf);
            }

            // 5. 丝滑流光进度条
            float barW = 248f * s;
            float barH = 5f * s;
            RectangleF trackRect = new RectangleF(cx - barW * 0.5f, cy + 72f * s, barW, barH);
            using (var trackPath = CreateRoundedRectPath(trackRect, barH * 0.5f))
            using (var trackBrush = new SolidBrush(Color.FromArgb(224, 209, 184)))
            {
                g.FillPath(trackBrush, trackPath);
                g.SetClip(trackPath);
                if (_hasError)
                {
                    using (var errBrush = new SolidBrush(Color.FromArgb(185, 28, 28)))
                    {
                        g.FillRectangle(errBrush, trackRect);
                    }
                }
                else
                {
                    float segW = barW * 0.40f;
                    float cycle = (float)((t * 0.85) % 1.0);
                    float gx = trackRect.X - segW + (barW + segW) * cycle;
                    RectangleF segRect = new RectangleF(gx, trackRect.Y, segW, barH);
                    using (var segBrush = new LinearGradientBrush(segRect, Color.FromArgb(245, 158, 11), Color.FromArgb(184, 83, 27), 0f))
                    {
                        g.FillRectangle(segBrush, segRect);
                    }
                }
                g.ResetClip();
            }

            // 6. 三阶段真实状态胶囊（本地引擎 · 桌面视图 · 载入工作台）
            DrawStagePill(g, cx - 102f * s, cy + 98f * s, s, "本地引擎", _backendDone, !_backendDone && !_hasError, t);
            DrawStagePill(g, cx, cy + 98f * s, s, "桌面视图", _webviewDone, !_webviewDone && !_hasError, t + 0.4);
            DrawStagePill(g, cx + 102f * s, cy + 98f * s, s, "载入工作台", false, _navStarted && !_hasError, t + 0.8);
        }

        private static void DrawStagePill(Graphics g, float centerX, float centerY, float s, string label, bool done, bool active, double phase)
        {
            float pw = 90f * s;
            float ph = 24f * s;
            RectangleF rect = new RectangleF(centerX - pw * 0.5f, centerY - ph * 0.5f, pw, ph);
            Color bg = done ? Color.FromArgb(237, 244, 238) : (active ? Color.FromArgb(253, 241, 230) : Color.FromArgb(244, 235, 219));
            Color border = done ? Color.FromArgb(196, 218, 199) : (active ? Color.FromArgb(236, 200, 166) : Color.FromArgb(222, 207, 184));
            Color ink = done ? Color.FromArgb(53, 93, 60) : (active ? Color.FromArgb(184, 83, 27) : Color.FromArgb(128, 114, 98));
            int dotAlpha = active ? (int)(135 + 120 * (0.5 + 0.5 * Math.Sin(phase * 5.0))) : 255;
            Color dotColor = done ? Color.FromArgb(74, 120, 82) : (active ? Color.FromArgb(dotAlpha, 184, 83, 27) : Color.FromArgb(176, 162, 142));

            using (var path = CreateRoundedRectPath(rect, ph * 0.5f))
            using (var bgBrush = new SolidBrush(bg))
            using (var pen = new Pen(border, 1f))
            {
                g.FillPath(bgBrush, path);
                g.DrawPath(pen, path);
            }

            float dotR = 3.2f * s;
            using (var dotBrush = new SolidBrush(dotColor))
            {
                g.FillEllipse(dotBrush, rect.X + 10f * s - dotR, centerY - dotR, dotR * 2f, dotR * 2f);
            }
            using (var font = new Font("Microsoft YaHei UI", 8.25f, done || active ? FontStyle.Bold : FontStyle.Regular, GraphicsUnit.Point))
            using (var textBrush = new SolidBrush(ink))
            using (var sf = new StringFormat { Alignment = StringAlignment.Near, LineAlignment = StringAlignment.Center })
            {
                g.DrawString(label, font, textBrush, new RectangleF(rect.X + 18f * s, rect.Y, rect.Width - 20f * s, rect.Height), sf);
            }
        }
    }

    // 纯 C# 原生 Edge WebView2 桌面壳（零 pythonnet、零 Python GIL、零网络拦截死锁、并行瞬开载入画布）
    sealed class NativeWebViewHost : Form
    {
        private readonly string _appUrl;
        private readonly string _rootDir;
        private readonly Func<BackendBootResult> _backendStarter;
        private readonly WebView2 _webView;
        private readonly SplashOverlayControl _splash;
        private readonly JavaScriptSerializer _json = new JavaScriptSerializer();
        private Task<BackendBootResult> _backendTask;
        private System.Windows.Forms.Timer _revealFallbackTimer;
        private bool _initFailed;
        private bool _initialized;
        private bool _backendDone;
        private bool _webviewDone;
        private bool _navStarted;
        private bool _splashDismissed;

        private const string BridgeInitScript = @"(function(){
if(window.__AUTOGRADE_NATIVE_BRIDGE__) return;
window.__AUTOGRADE_NATIVE_BRIDGE__ = true;
window.__IS_DESKTOP_SHELL__ = true;
var pending = Object.create(null);
var seq = 1;
function callNative(method, args){
  return new Promise(function(resolve, reject){
    var id = 'cb_' + (seq++);
    pending[id] = { resolve: resolve, reject: reject };
    try {
      window.chrome.webview.postMessage({ type: 'rpc', id: id, method: method, args: args || {} });
    } catch (err) {
      delete pending[id];
      reject(err);
    }
  });
}
window.__onNativeRpcResult = function(id, ok, result, error){
  var item = pending[id];
  if(!item) return;
  delete pending[id];
  if(ok) item.resolve(result);
  else item.reject(new Error(error || 'Native call failed'));
};
window.pywebview = {
  api: {
    is_desktop: function(){ return Promise.resolve(true); },
    pick_folder: function(initialDir){ return callNative('pick_folder', { initial_dir: String(initialDir || '') }); },
    open_path: function(targetPath){ return callNative('open_path', { target_path: String(targetPath || '') }); },
    open_url: function(targetUrl){ return callNative('open_url', { target_url: String(targetUrl || '') }); },
    navigate: function(targetUrl){ return callNative('navigate', { target_url: String(targetUrl || '') }); }
  }
};
function bindNativeDrop(el, zone){
  if(!el || el.__agDropBound) return;
  el.__agDropBound = true;
  el.addEventListener('drop', function(ev){
    var files = ev.dataTransfer && ev.dataTransfer.files;
    if(!files || !files.length) return;
    try {
      if(window.chrome && window.chrome.webview && typeof window.chrome.webview.postMessageWithAdditionalObjects === 'function'){
        window.chrome.webview.postMessageWithAdditionalObjects({ type: 'drop', zone: zone }, files);
      }
    } catch (_e) {}
  }, true);
}
function attachDrops(){
  bindNativeDrop(document.getElementById('dropZonePaper'), 'paper');
  bindNativeDrop(document.getElementById('dropZoneAnswer'), 'answer');
}
if(document.readyState === 'loading') document.addEventListener('DOMContentLoaded', attachDrops);
else attachDrops();
})();";

        public NativeWebViewHost(string appUrl, string rootDir, Func<BackendBootResult> backendStarter)
        {
            _appUrl = appUrl;
            _rootDir = rootDir;
            _backendStarter = backendStarter;
            _json.MaxJsonLength = 16 * 1024 * 1024;

            this.Text = Program.WindowTitle;
            this.BackColor = Color.FromArgb(245, 236, 220);
            this.StartPosition = FormStartPosition.CenterScreen;

            // 按当前屏幕 DPI 缩放逻辑尺寸 1440x900，并限幅在屏幕工作区 92%x90% 内（高分屏 150%/175% 下既清晰又饱满）
            float scale = 1.0f;
            try
            {
                using (Graphics g = this.CreateGraphics())
                {
                    if (g.DpiX > 0) scale = g.DpiX / 96.0f;
                }
            }
            catch { }
            Rectangle wa = Screen.PrimaryScreen.WorkingArea;
            int desiredW = (int)Math.Round(1440 * scale);
            int desiredH = (int)Math.Round(900 * scale);
            int w = Math.Min(desiredW, (int)(wa.Width * 0.92));
            int h = Math.Min(desiredH, (int)(wa.Height * 0.90));
            int minW = Math.Min((int)Math.Round(1020 * scale), w);
            int minH = Math.Min((int)Math.Round(640 * scale), h);
            this.ClientSize = new Size(Math.Max(720, w), Math.Max(500, h));
            this.MinimumSize = new Size(Math.Max(640, minW), Math.Max(440, minH));

            try
            {
                Icon appIcon = Icon.ExtractAssociatedIcon(Application.ExecutablePath);
                if (appIcon != null) this.Icon = appIcon;
            }
            catch { }

            _webView = new WebView2();
            _webView.Dock = DockStyle.Fill;
            _webView.DefaultBackgroundColor = Color.FromArgb(255, 245, 236, 220);
            this.Controls.Add(_webView);

            _splash = new SplashOverlayControl(scale);
            this.Controls.Add(_splash);
            _splash.BringToFront();

            this.Shown += OnFormShown;
            this.FormClosed += OnFormClosed;
        }

        private void UpdateSplash(string text, bool hasError)
        {
            if (_splashDismissed || _splash == null || _splash.IsDisposed) return;
            if (this.InvokeRequired)
            {
                try { this.BeginInvoke(new Action(delegate { UpdateSplash(text, hasError); })); } catch { }
                return;
            }
            _splash.SetProgress(text, _backendDone, _webviewDone, _navStarted, hasError);
        }

        private void DismissSplash()
        {
            if (_splashDismissed) return;
            _splashDismissed = true;
            try
            {
                if (_revealFallbackTimer != null)
                {
                    _revealFallbackTimer.Stop();
                    _revealFallbackTimer.Dispose();
                    _revealFallbackTimer = null;
                }
            }
            catch { }
            try
            {
                if (_splash != null && !_splash.IsDisposed)
                {
                    _splash.StopAnimation();
                    _splash.Visible = false;
                    this.Controls.Remove(_splash);
                    _splash.Dispose();
                }
            }
            catch { }
            try
            {
                if (_webView != null && !_webView.IsDisposed)
                {
                    _webView.BringToFront();
                    _webView.Focus();
                }
            }
            catch { }
        }

        private void OnNavigationCompleted(object sender, CoreWebView2NavigationCompletedEventArgs e)
        {
            if (_splashDismissed || !_navStarted) return;
            // 给 Chromium 首帧合成约 80ms，确保暖纸背景已绘完再揭开载入画布，零白闪
            var settle = new System.Windows.Forms.Timer();
            settle.Interval = 80;
            settle.Tick += delegate
            {
                try { settle.Stop(); settle.Dispose(); } catch { }
                if (!this.IsDisposed) DismissSplash();
            };
            settle.Start();
        }

        private async void OnFormShown(object sender, EventArgs e)
        {
            if (_initialized) return;
            _initialized = true;

            // 1. 后台线程与 WebView2 初始化严格并行：立即拉起/探活 8888 引擎，不阻塞窗口首帧动画
            if (_backendStarter != null)
            {
                _backendTask = Task.Run(delegate
                {
                    BackendBootResult r = _backendStarter();
                    if (r != null && r.Ok)
                    {
                        _backendDone = true;
                        UpdateSplash(_webviewDone ? "正在载入工作台界面…" : "本地引擎就绪，正在初始化桌面视图…", false);
                    }
                    return r;
                });
            }
            else
            {
                _backendDone = true;
                _backendTask = Task.FromResult(new BackendBootResult { Ok = true });
            }

            try
            {
                string userDataDir = Path.Combine(
                    Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData),
                    "AutoGradeWorkbench",
                    "WebView2"
                );
                Directory.CreateDirectory(userDataDir);

                var opts = new CoreWebView2EnvironmentOptions("--disable-features=ElasticOverscroll");
                CoreWebView2Environment env = await CoreWebView2Environment.CreateAsync(null, userDataDir, opts);
                if (this.IsDisposed) return;
                await _webView.EnsureCoreWebView2Async(env);
                if (this.IsDisposed) return;

                CoreWebView2 core = _webView.CoreWebView2;
                core.Settings.AreDefaultScriptDialogsEnabled = true;
                core.Settings.IsScriptEnabled = true;
                core.Settings.IsWebMessageEnabled = true;
                core.Settings.IsSwipeNavigationEnabled = false;
                core.Settings.IsZoomControlEnabled = true;
                core.Settings.AreBrowserAcceleratorKeysEnabled = true;
                core.Settings.AreDefaultContextMenusEnabled = true;
                core.Settings.AreDevToolsEnabled = true;
                core.Settings.IsStatusBarEnabled = false;

                core.NewWindowRequested += OnNewWindowRequested;
                core.WebMessageReceived += OnWebMessageReceived;
                core.NavigationCompleted += OnNavigationCompleted;

                await core.AddScriptToExecuteOnDocumentCreatedAsync(BridgeInitScript);
                if (this.IsDisposed) return;

                _webviewDone = true;
                UpdateSplash(_backendDone ? "正在载入工作台界面…" : "桌面视图就绪，正在等待本地引擎响应…", false);

                BackendBootResult boot = await _backendTask;
                if (this.IsDisposed) return;

                if (boot == null || !boot.Ok)
                {
                    string errMsg = (boot != null && !string.IsNullOrEmpty(boot.ErrorMessage))
                        ? boot.ErrorMessage
                        : "工作台服务启动失败。";
                    UpdateSplash(errMsg, true);
                    MessageBox.Show(this, errMsg, Program.WindowTitle, MessageBoxButtons.OK, MessageBoxIcon.Warning);
                    try { this.Close(); } catch { }
                    return;
                }

                _backendDone = true;
                _navStarted = true;
                UpdateSplash("正在载入工作台界面…", false);

                // 兜底计时器：防止极端网络/脚本异常导致载入层滞留
                _revealFallbackTimer = new System.Windows.Forms.Timer();
                _revealFallbackTimer.Interval = 3500;
                _revealFallbackTimer.Tick += delegate
                {
                    if (!this.IsDisposed) DismissSplash();
                };
                _revealFallbackTimer.Start();

                core.Navigate(_appUrl);
            }
            catch
            {
                _initFailed = true;
                try { this.Close(); } catch { }
            }
        }

        private void OnFormClosed(object sender, FormClosedEventArgs e)
        {
            DismissSplash();
            try
            {
                if (_webView != null && !_webView.IsDisposed)
                {
                    _webView.Dispose();
                }
            }
            catch { }
        }

        private void OnNewWindowRequested(object sender, CoreWebView2NewWindowRequestedEventArgs e)
        {
            e.Handled = true;
            string uri = e.Uri ?? "";
            if (IsLocalWorkbenchUrl(uri))
            {
                try
                {
                    if (_webView != null && !_webView.IsDisposed && _webView.CoreWebView2 != null)
                        _webView.CoreWebView2.Navigate(uri);
                }
                catch { }
                return;
            }
            if (IsHttpUrl(uri))
            {
                OpenInSystemBrowser(uri);
            }
        }

        private void OnWebMessageReceived(object sender, CoreWebView2WebMessageReceivedEventArgs e)
        {
            Dictionary<string, object> msg = null;
            try
            {
                msg = _json.Deserialize<Dictionary<string, object>>(e.WebMessageAsJson);
            }
            catch
            {
                return;
            }
            if (msg == null) return;

            string msgType = GetStr(msg, "type");
            if (string.Equals(msgType, "drop", StringComparison.Ordinal))
            {
                string zone = GetStr(msg, "zone");
                var paths = new List<string>();
                var seen = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
                if (e.AdditionalObjects != null)
                {
                    foreach (object obj in e.AdditionalObjects)
                    {
                        var fileObj = obj as CoreWebView2File;
                        if (fileObj != null && !string.IsNullOrEmpty(fileObj.Path))
                        {
                            string fp = fileObj.Path.Trim();
                            if (fp.Length > 0 && seen.Add(fp)) paths.Add(fp);
                        }
                    }
                }
                if (paths.Count > 0)
                {
                    string script = "window.__onDesktopDrop && window.__onDesktopDrop("
                        + _json.Serialize(zone) + "," + _json.Serialize(paths) + ");";
                    ExecJsFireAndForget(script);
                }
                return;
            }

            if (string.Equals(msgType, "rpc", StringComparison.Ordinal))
            {
                string id = GetStr(msg, "id");
                string method = GetStr(msg, "method");
                var args = msg.ContainsKey("args") ? (msg["args"] as Dictionary<string, object>) : null;
                if (string.Equals(method, "pick_folder", StringComparison.Ordinal))
                {
                    string initDir = args != null ? GetStr(args, "initial_dir") : "";
                    // 关键：延后到顶层消息循环弹出模态文件夹框，严禁在 WebMessageReceived 回调内重入
                    this.BeginInvoke(new Action(delegate
                    {
                        string startDir = (!string.IsNullOrEmpty(initDir) && Directory.Exists(initDir)) ? initDir : _rootDir;
                        string chosen = NativeFolderPicker.PickFolder(this, startDir, "选择试卷所在文件夹");
                        var res = new Dictionary<string, object>();
                        res["ok"] = true;
                        res["path"] = chosen ?? "";
                        res["cancelled"] = string.IsNullOrEmpty(chosen);
                        SendRpcResult(id, true, res, null);
                    }));
                }
                else if (string.Equals(method, "open_path", StringComparison.Ordinal))
                {
                    string target = args != null ? GetStr(args, "target_path") : "";
                    var res = new Dictionary<string, object>();
                    if (string.IsNullOrEmpty(target) || (!File.Exists(target) && !Directory.Exists(target)))
                    {
                        res["ok"] = false;
                        res["error"] = "文件或文件夹不存在：" + target;
                    }
                    else
                    {
                        try
                        {
                            Process.Start(new ProcessStartInfo(target) { UseShellExecute = true });
                            res["ok"] = true;
                            res["path"] = target;
                        }
                        catch (Exception ex)
                        {
                            res["ok"] = false;
                            res["error"] = "系统默认打开失败：" + ex.Message;
                        }
                    }
                    SendRpcResult(id, true, res, null);
                }
                else if (string.Equals(method, "navigate", StringComparison.Ordinal))
                {
                    string targetUrl = args != null ? GetStr(args, "target_url") : "";
                    var res = new Dictionary<string, object>();
                    if (!IsHttpUrl(targetUrl))
                    {
                        res["ok"] = false;
                        res["error"] = "不支持的网页地址：" + targetUrl;
                    }
                    else
                    {
                        try
                        {
                            if (_webView != null && !_webView.IsDisposed && _webView.CoreWebView2 != null)
                            {
                                _webView.CoreWebView2.Navigate(targetUrl);
                                res["ok"] = true;
                                res["url"] = targetUrl;
                            }
                            else
                            {
                                res["ok"] = false;
                                res["error"] = "桌面窗口未就绪";
                            }
                        }
                        catch (Exception ex)
                        {
                            res["ok"] = false;
                            res["error"] = "壳内跳转失败：" + ex.Message;
                        }
                    }
                    SendRpcResult(id, true, res, null);
                }
                else if (string.Equals(method, "open_url", StringComparison.Ordinal))
                {
                    string targetUrl = args != null ? GetStr(args, "target_url") : "";
                    var res = new Dictionary<string, object>();
                    if (!IsHttpUrl(targetUrl))
                    {
                        res["ok"] = false;
                        res["error"] = "不支持的网页地址：" + targetUrl;
                    }
                    else
                    {
                        string err;
                        if (OpenInSystemBrowser(targetUrl, out err))
                        {
                            res["ok"] = true;
                            res["url"] = targetUrl;
                        }
                        else
                        {
                            res["ok"] = false;
                            res["error"] = "在浏览器中打开失败：" + err;
                        }
                    }
                    SendRpcResult(id, true, res, null);
                }
                else
                {
                    SendRpcResult(id, false, null, "Unknown native method: " + method);
                }
            }
        }

        private void SendRpcResult(string id, bool ok, object result, string error)
        {
            string script = "window.__onNativeRpcResult && window.__onNativeRpcResult("
                + _json.Serialize(id) + ","
                + (ok ? "true" : "false") + ","
                + _json.Serialize(result) + ","
                + _json.Serialize(error ?? "") + ");";
            ExecJsFireAndForget(script);
        }

        private void ExecJsFireAndForget(string script)
        {
            try
            {
                if (_webView != null && !_webView.IsDisposed && _webView.CoreWebView2 != null)
                {
                    _webView.CoreWebView2.ExecuteScriptAsync(script);
                }
            }
            catch { }
        }

        private static string GetStr(Dictionary<string, object> dict, string key)
        {
            object v;
            if (dict != null && dict.TryGetValue(key, out v) && v != null)
                return v.ToString().Trim();
            return "";
        }

        private static bool IsHttpUrl(string raw)
        {
            Uri u;
            return Uri.TryCreate(raw, UriKind.Absolute, out u) &&
                   (string.Equals(u.Scheme, "http", StringComparison.OrdinalIgnoreCase) ||
                    string.Equals(u.Scheme, "https", StringComparison.OrdinalIgnoreCase));
        }

        private static bool IsLocalWorkbenchUrl(string raw)
        {
            Uri u;
            if (!Uri.TryCreate(raw, UriKind.Absolute, out u)) return false;
            if (!string.Equals(u.Scheme, "http", StringComparison.OrdinalIgnoreCase) &&
                !string.Equals(u.Scheme, "https", StringComparison.OrdinalIgnoreCase))
                return false;
            string host = (u.Host ?? "").ToLowerInvariant();
            if (host != "127.0.0.1" && host != "localhost") return false;
            return u.Port == 8888 || u.Port == 8900 || u.Port == 8901 || u.Port == 8904 || u.Port == 8905;
        }

        private static bool OpenInSystemBrowser(string url)
        {
            string ignored;
            return OpenInSystemBrowser(url, out ignored);
        }

        private static bool OpenInSystemBrowser(string url, out string err)
        {
            err = "";
            try
            {
                Process.Start(new ProcessStartInfo(url) { UseShellExecute = true });
                return true;
            }
            catch (Exception ex)
            {
                err = ex.Message;
                return false;
            }
        }

        public static bool RunHost(string appUrl, string rootDir, Func<BackendBootResult> backendStarter)
        {
            using (var form = new NativeWebViewHost(appUrl, rootDir, backendStarter))
            {
                Application.Run(form);
                return !form._initFailed;
            }
        }
    }

    static class Program
    {
        public const string WindowTitle = "自动改卷工作台";
        private const int Port = 8888;
        private const string SingleInstanceMutexName = "Local\\AutoGradeWorkbench_Desktop_8888";
        private static readonly string HealthUrl = "http://127.0.0.1:" + Port + "/api/health";
        private static readonly string AppUrl = "http://127.0.0.1:" + Port + "/";
        private static string _webView2LibDir;

        [STAThread]
        static void Main()
        {
            NativeWin32.EnableDpiAwareness();
            Application.EnableVisualStyles();
            Application.SetCompatibleTextRenderingDefault(false);

            // 单实例互斥锁：连点多次 exe 不会重复开多个窗口，而是秒切回已打开的主窗口
            bool createdNew = false;
            Mutex instanceMutex = null;
            try
            {
                instanceMutex = new Mutex(true, SingleInstanceMutexName, out createdNew);
            }
            catch
            {
                createdNew = true;
            }

            if (!createdNew)
            {
                NativeWin32.ActivateExistingWorkbenchWindow(WindowTitle);
                if (instanceMutex != null) { try { instanceMutex.Dispose(); } catch { } }
                return;
            }

            try
            {
                RunMain();
            }
            finally
            {
                if (instanceMutex != null)
                {
                    try { instanceMutex.ReleaseMutex(); } catch { }
                    try { instanceMutex.Dispose(); } catch { }
                }
            }
        }

        private static void RunMain()
        {
            string root = AppDomain.CurrentDomain.BaseDirectory.TrimEnd('\\');
            try
            {
                string oldExe = Path.Combine(root, "自动改卷工作台.exe.old");
                if (File.Exists(oldExe)) File.Delete(oldExe);
            }
            catch { }
            string serveScript = Path.Combine(root, "apps", "workbench", "server.py");

            if (!File.Exists(serveScript))
            {
                MessageBox.Show(
                    "未找到工作台程序：\n" + serveScript + "\n\n请确保本启动器放在「自动改卷」项目根目录下。",
                    WindowTitle,
                    MessageBoxButtons.OK,
                    MessageBoxIcon.Error
                );
                return;
            }

            string python = FindPython(root);
            if (string.IsNullOrEmpty(python))
            {
                if (IsPortListeningOrHealthy())
                {
                    if (PrepareWebView2Assemblies(root, null))
                    {
                        try
                        {
                            if (NativeWebViewHost.RunHost(AppUrl, root, null))
                                return;
                        }
                        catch { }
                    }
                    OpenAppWindow(AppUrl);
                    return;
                }
                string prompt = "请帮我在这台 Windows 电脑上安装 Python 3.11~3.13（勾选 Add to PATH），然后进入项目目录 `" + root + "` 运行 `python apps/workbench/cli.py check` 检查自动改卷环境。";
                try { Clipboard.SetText(prompt); } catch { }
                MessageBox.Show(
                    "未在本机检测到 Python 解释器。\n\n已将给 AI 助手（如 opencode）的诊断提示词复制到剪贴板，打开 AI 助手直接 Ctrl+V 粘贴发送即可获得一键安装指导。",
                    WindowTitle + " - 缺少 Python",
                    MessageBoxButtons.OK,
                    MessageBoxIcon.Warning
                );
                return;
            }

            // 1. 优先使用纯 C# 原生 WebView2 桌面壳：50ms 内先弹窗口展示暖宣纸载入动画，后台并行拉起 8888 引擎与 WebView2
            if (PrepareWebView2Assemblies(root, python))
            {
                try
                {
                    if (NativeWebViewHost.RunHost(AppUrl, root, delegate { return EnsureBackendReady(root, python, serveScript); }))
                        return;
                }
                catch { }
            }

            // 2. 若当前电脑尚未安装 WebView2 SDK/Runtime，先确保后端就绪再降级为 Edge/Chrome --app 独立窗口
            BackendBootResult boot = EnsureBackendReady(root, python, serveScript);
            if (boot == null || !boot.Ok)
            {
                MessageBox.Show(
                    (boot != null && !string.IsNullOrEmpty(boot.ErrorMessage))
                        ? boot.ErrorMessage
                        : "工作台服务启动失败。",
                    WindowTitle,
                    MessageBoxButtons.OK,
                    MessageBoxIcon.Warning
                );
                return;
            }
            OpenAppWindow(AppUrl);
        }

        private static int CheckPortListening(int port)
        {
            try
            {
                IPEndPoint[] listeners = IPGlobalProperties.GetIPGlobalProperties().GetActiveTcpListeners();
                for (int i = 0; i < listeners.Length; i++)
                {
                    if (listeners[i].Port == port) return 1;
                }
                return 0;
            }
            catch
            {
                return -1;
            }
        }

        private static bool IsPortListeningOrHealthy()
        {
            int state = CheckPortListening(Port);
            if (state == 0) return false;
            return IsServerHealthy(450);
        }

        private static BackendBootResult EnsureBackendReady(string root, string python, string serveScript)
        {
            // 先查系统 TCP 监听表（<2ms，彻底跳过冷启动时 Windows 对关闭端口长达 1~2s 的 SYN 重试等待）
            if (IsPortListeningOrHealthy())
            {
                return new BackendBootResult { Ok = true };
            }

            try
            {
                var psi = new ProcessStartInfo
                {
                    FileName = python,
                    Arguments = "-B \"" + serveScript + "\" --port " + Port,
                    WorkingDirectory = root,
                    UseShellExecute = false,
                    CreateNoWindow = true,
                    WindowStyle = ProcessWindowStyle.Hidden
                };
                Process.Start(psi);
            }
            catch (Exception ex)
            {
                return new BackendBootResult
                {
                    Ok = false,
                    ErrorMessage = "启动本地工作台失败：\n" + ex.Message
                };
            }

            // 80ms 快速短间隔探活：端口未绑定前仅查本地 TCP 监听表，绑定后立即发 HTTP /api/health 确认
            for (int i = 0; i < 160; i++)
            {
                int listenState = CheckPortListening(Port);
                if (listenState != 0 && IsServerHealthy(380))
                {
                    return new BackendBootResult { Ok = true };
                }
                Thread.Sleep(80);
            }

            return new BackendBootResult
            {
                Ok = false,
                ErrorMessage = "工作台服务启动超时（端口 " + Port + " 未响应）。\n可在项目目录运行 `python apps\\workbench\\cli.py serve --open` 查看详细日志。"
            };
        }

        private static bool PrepareWebView2Assemblies(string root, string pythonExe)
        {
            var candidates = new List<string>();
            candidates.Add(Path.Combine(root, "apps", "workbench", "webview2"));
            candidates.Add(root);

            if (!string.IsNullOrEmpty(pythonExe))
            {
                string pyDir = Path.GetDirectoryName(pythonExe) ?? "";
                if (!string.IsNullOrEmpty(pyDir))
                {
                    candidates.Add(Path.Combine(pyDir, "Lib", "site-packages", "webview", "lib"));
                    string parent = Path.GetDirectoryName(pyDir) ?? "";
                    if (!string.IsNullOrEmpty(parent))
                        candidates.Add(Path.Combine(parent, "Lib", "site-packages", "webview", "lib"));
                }
            }

            try
            {
                string appData = Environment.GetFolderPath(Environment.SpecialFolder.ApplicationData);
                string pyUserRoot = Path.Combine(appData, "Python");
                if (Directory.Exists(pyUserRoot))
                {
                    foreach (string sub in Directory.GetDirectories(pyUserRoot, "Python3*"))
                    {
                        candidates.Add(Path.Combine(sub, "site-packages", "webview", "lib"));
                    }
                }
            }
            catch { }

            foreach (string dir in candidates)
            {
                if (string.IsNullOrEmpty(dir) || !Directory.Exists(dir)) continue;
                string coreDll = Path.Combine(dir, "Microsoft.Web.WebView2.Core.dll");
                string wfDll = Path.Combine(dir, "Microsoft.Web.WebView2.WinForms.dll");
                if (File.Exists(coreDll) && File.Exists(wfDll))
                {
                    _webView2LibDir = dir;
                    string arch = Environment.Is64BitProcess ? "win-x64" : "win-x86";
                    string nativeDir = Path.Combine(dir, "runtimes", arch, "native");
                    if (Directory.Exists(nativeDir))
                    {
                        NativeWin32.SetDllDirectory(nativeDir);
                        string loader = Path.Combine(nativeDir, "WebView2Loader.dll");
                        if (File.Exists(loader)) NativeWin32.LoadLibrary(loader);
                    }
                    else
                    {
                        string loader = Path.Combine(dir, "WebView2Loader.dll");
                        if (File.Exists(loader)) NativeWin32.LoadLibrary(loader);
                    }
                    AppDomain.CurrentDomain.AssemblyResolve += OnResolveWebView2Assembly;
                    return true;
                }
            }
            return false;
        }

        private static Assembly OnResolveWebView2Assembly(object sender, ResolveEventArgs args)
        {
            if (string.IsNullOrEmpty(_webView2LibDir)) return null;
            try
            {
                string simpleName = new AssemblyName(args.Name).Name;
                if (simpleName.StartsWith("Microsoft.Web.WebView2", StringComparison.OrdinalIgnoreCase))
                {
                    string dllPath = Path.Combine(_webView2LibDir, simpleName + ".dll");
                    if (File.Exists(dllPath))
                        return Assembly.LoadFrom(dllPath);
                }
            }
            catch { }
            return null;
        }

        private static bool IsServerHealthy(int timeoutMs)
        {
            try
            {
                var req = (HttpWebRequest)WebRequest.Create(HealthUrl);
                req.Proxy = null;
                req.KeepAlive = false;
                req.Timeout = timeoutMs;
                req.ReadWriteTimeout = timeoutMs;
                using (var resp = (HttpWebResponse)req.GetResponse())
                {
                    return resp.StatusCode == HttpStatusCode.OK;
                }
            }
            catch
            {
                return false;
            }
        }

        private static string FindPython(string root)
        {
            string[] localVenvs = {
                Path.Combine(root, ".venv", "Scripts", "python.exe"),
                Path.Combine(root, "venv", "Scripts", "python.exe"),
                Path.Combine(root, "python_embed", "python.exe")
            };
            foreach (string vp in localVenvs)
            {
                if (File.Exists(vp)) return vp;
            }

            string pathEnv = Environment.GetEnvironmentVariable("PATH") ?? "";
            foreach (string dir in pathEnv.Split(';'))
            {
                if (string.IsNullOrWhiteSpace(dir)) continue;
                try
                {
                    string candidate = Path.Combine(dir.Trim(), "python.exe");
                    if (File.Exists(candidate) && candidate.IndexOf("WindowsApps", StringComparison.OrdinalIgnoreCase) < 0)
                        return candidate;
                }
                catch { }
            }

            string local = Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData);
            string profile = Environment.GetFolderPath(Environment.SpecialFolder.UserProfile);
            string[] roots = {
                @"D:\Dev\Python",
                Path.Combine(local, "Programs", "Python"),
                Path.Combine(profile, "miniconda3"),
                Path.Combine(profile, "anaconda3"),
                Path.Combine(local, "miniconda3"),
                Path.Combine(local, "anaconda3"),
                @"C:\ProgramData\miniconda3",
                @"C:\ProgramData\anaconda3",
                @"C:\Python313",
                @"C:\Python312",
                @"C:\Python311"
            };
            foreach (string r in roots)
            {
                if (!Directory.Exists(r)) continue;
                string direct = Path.Combine(r, "python.exe");
                if (File.Exists(direct)) return direct;
                try
                {
                    foreach (string sub in Directory.GetDirectories(r))
                    {
                        string p = Path.Combine(sub, "python.exe");
                        if (File.Exists(p)) return p;
                    }
                }
                catch { }
            }

            string pyLauncher = Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.Windows), "py.exe");
            if (File.Exists(pyLauncher)) return pyLauncher;
            return null;
        }

        private static string QueryAppPath(string exeName)
        {
            string subKey = @"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\" + exeName;
            RegistryKey[] roots = { Registry.CurrentUser, Registry.LocalMachine };
            foreach (RegistryKey rk in roots)
            {
                try
                {
                    using (RegistryKey key = rk.OpenSubKey(subKey))
                    {
                        if (key == null) continue;
                        string val = key.GetValue("") as string;
                        if (!string.IsNullOrWhiteSpace(val))
                        {
                            val = val.Trim().Trim('"');
                            if (File.Exists(val)) return val;
                        }
                    }
                }
                catch { }
            }
            return null;
        }

        private static void OpenAppWindow(string url)
        {
            string local = Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData);
            string progX86 = Environment.GetFolderPath(Environment.SpecialFolder.ProgramFilesX86);
            string prog = Environment.GetFolderPath(Environment.SpecialFolder.ProgramFiles);

            var candidates = new List<string>();
            string regEdge = QueryAppPath("msedge.exe");
            string regChrome = QueryAppPath("chrome.exe");
            if (!string.IsNullOrEmpty(regEdge)) candidates.Add(regEdge);
            if (!string.IsNullOrEmpty(regChrome)) candidates.Add(regChrome);

            string[] fallbacks = {
                Path.Combine(progX86, @"Microsoft\Edge\Application\msedge.exe"),
                Path.Combine(prog, @"Microsoft\Edge\Application\msedge.exe"),
                Path.Combine(local, @"Microsoft\Edge\Application\msedge.exe"),
                Path.Combine(prog, @"Google\Chrome\Application\chrome.exe"),
                Path.Combine(progX86, @"Google\Chrome\Application\chrome.exe"),
                Path.Combine(local, @"Google\Chrome\Application\chrome.exe"),
            };
            foreach (string p in fallbacks)
            {
                if (!string.IsNullOrWhiteSpace(p) && !candidates.Contains(p)) candidates.Add(p);
            }

            foreach (string exe in candidates)
            {
                if (File.Exists(exe))
                {
                    try
                    {
                        Process.Start(new ProcessStartInfo
                        {
                            FileName = exe,
                            Arguments = "--app=" + url + " --window-size=1440,900",
                            UseShellExecute = false
                        });
                        return;
                    }
                    catch { }
                }
            }
            Process.Start(new ProcessStartInfo { FileName = url, UseShellExecute = true });
        }
    }
}
