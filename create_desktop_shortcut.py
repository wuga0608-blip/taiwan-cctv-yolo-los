#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
================================================================================
台灣公開監視器 YOLO 系統 — Windows 桌面入口捷徑建立工具
================================================================================
功能說明：
1. 自動偵測您目前使用的 Python 環境（pythonw.exe）與主程式路徑。
2. 使用 Pillow 自動繪製專屬的深色系監視器／YOLO 辨識圖示（app_icon.ico）。
3. 在專案資料夾建立強化版無黑窗啟動器（run_gui.pyw）：
   - 完整捕捉所有啟動期例外（含工作目錄切換、紀錄檔開啟、套件匯入與 Tk 初始化）。
   - 專案目錄無法寫入時，自動退回 %LOCALAPPDATA% 或系統暫存目錄作為備援紀錄檔。
   - 發生啟動失敗時，透過 Windows 原生視窗顯示簡短原因與紀錄檔路徑。
4. 自動取得您的 Windows 桌面路徑（完整支援 OneDrive 桌面同步與中文路徑編碼），
   並建立「台灣公開監視器 YOLO 系統.lnk」桌面捷徑。
================================================================================
"""

import base64
import os
import subprocess
import sys
from pathlib import Path
from typing import Optional


APP_MAIN_FILE = "taiwan_cctv_yolo_system.py"
SHORTCUT_NAME = "台灣公開監視器 YOLO 系統.lnk"
DEFAULT_PROJECT_DIR = Path(r"C:\TaiwanCCTV_YOLO")


# 單一無黑窗啟動器入口範本（重建捷徑時永遠同步寫出最新修正版 run_gui.pyw）
SILENT_LAUNCHER_TEMPLATE = r'''#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
無終端機黑窗啟動器（run_gui.pyw）
- 全程納入例外保護（含工作目錄設定、紀錄檔開啟、模組匯入與 Tk 初始化）。
- 專案目錄無法寫入時，自動改寫至可寫的備援紀錄位置。
- 失敗時以 Windows 原生 MessageBoxW 顯示簡短原因與紀錄檔路徑。
"""

import ctypes
import datetime
import io
import os
import sys
import tempfile
import traceback
from pathlib import Path
from typing import Optional, TextIO


def _show_native_error(title: str, message: str) -> None:
    """不依賴 Tkinter，直接以 Windows 原生對話框向使用者回報啟動失敗原因。"""
    if os.name == "nt":
        try:
            MB_OK = 0x00000000
            MB_ICONERROR = 0x00000010
            MB_TOPMOST = 0x00040000
            ctypes.windll.user32.MessageBoxW(
                None,
                str(message),
                str(title),
                MB_OK | MB_ICONERROR | MB_TOPMOST,
            )
            return
        except Exception:
            pass
    try:
        sys.__stderr__.write(f"{title}: {message}\n")  # type: ignore[union-attr]
    except Exception:
        pass


class _SafeLogStream(io.TextIOBase):
    """
    安全文字輸出串流：
    提供 ultralytics / tqdm / logging / Python runtime 常用的 write/flush/isatty/encoding 介面，
    避免在 pythonw.exe 無主控台環境下因 sys.stdout/sys.stderr 為 None 或不支援屬性而提前結束。
    """

    def __init__(self, file_obj: TextIO):
        self._file = file_obj
        self._encoding = getattr(file_obj, "encoding", "utf-8") or "utf-8"
        self._errors = "replace"

    @property
    def encoding(self) -> str:
        return self._encoding

    @property
    def errors(self) -> str:
        return self._errors

    @property
    def buffer(self):
        return getattr(self._file, "buffer", None)

    def writable(self) -> bool:
        return True

    def readable(self) -> bool:
        return False

    def seekable(self) -> bool:
        return False

    def write(self, s: str) -> int:
        if not isinstance(s, str):
            s = str(s)
        try:
            written = self._file.write(s)
            self._file.flush()
            return written
        except Exception:
            return len(s)

    def writelines(self, lines) -> None:
        for line in lines:
            self.write(line)

    def flush(self) -> None:
        try:
            self._file.flush()
        except Exception:
            pass

    def isatty(self) -> bool:
        return False

    def fileno(self) -> int:
        return self._file.fileno()


def _open_writable_log(base_dir: Path) -> tuple[Optional[Path], Optional[TextIO]]:
    """
    依序嘗試開啟可寫入的啟動紀錄檔：
    1. 專案目錄下的 app_runtime.log
    2. %LOCALAPPDATA% 下的 TaiwanCCTV_YOLO/app_runtime.log
    3. 系統暫存目錄下的 TaiwanCCTV_YOLO_runtime.log
    """
    candidates = [base_dir / "app_runtime.log"]
    local_app_data = os.environ.get("LOCALAPPDATA")
    if local_app_data:
        candidates.append(Path(local_app_data) / "TaiwanCCTV_YOLO" / "app_runtime.log")
    candidates.append(Path(tempfile.gettempdir()) / "TaiwanCCTV_YOLO_runtime.log")

    for path in candidates:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            fh = open(path, "a", encoding="utf-8", errors="replace", buffering=1)
            return path, fh
        except Exception:
            continue
    return None, None


def _launch() -> int:
    base_dir = Path(__file__).resolve().parent
    log_path: Optional[Path] = None
    log_file: Optional[TextIO] = None
    safe_stream: Optional[_SafeLogStream] = None

    try:
        # 1. 先開啟可寫紀錄檔（專案目錄不可寫時自動切換備援位置）
        log_path, log_file = _open_writable_log(base_dir)
        if log_file is not None:
            safe_stream = _SafeLogStream(log_file)
            if sys.stdout is None:
                sys.stdout = safe_stream
            if sys.stderr is None:
                sys.stderr = safe_stream
            if getattr(sys, "__stdout__", None) is None:
                sys.__stdout__ = safe_stream
            if getattr(sys, "__stderr__", None) is None:
                sys.__stderr__ = safe_stream

        # 在 pythonw.exe 下 sys.stdin 為 None，安全導向 os.devnull
        if sys.stdin is None:
            try:
                sys.stdin = open(os.devnull, "r", encoding="utf-8")
            except Exception:
                pass

        # 避免 matplotlib 在無主控台環境選用衝突後端
        os.environ.setdefault("MPLBACKEND", "Agg")

        now_str = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        if safe_stream is not None:
            safe_stream.write(
                f"\n{'=' * 72}\n"
                f"[{now_str}] 啟動台灣公開監視器 YOLO 系統\n"
                f"  Python  : {sys.executable} ({sys.version.splitlines()[0]})\n"
                f"  PID     : {os.getpid()}\n"
                f"  專案目錄: {base_dir}\n"
                f"  紀錄位置: {log_path}\n"
                f"{'=' * 72}\n"
            )

        # 2. 切換工作目錄並加入模組搜尋路徑
        os.chdir(base_dir)
        if str(base_dir) not in sys.path:
            sys.path.insert(0, str(base_dir))

        # 3. 匯入介面與主應用程式（支援 --db / --cache 參數透傳）
        import argparse
        import tkinter as tk
        import taiwan_cctv_yolo_system as app_mod

        parser = argparse.ArgumentParser(add_help=False)
        parser.add_argument("--db", dest="db_path", default=None)
        parser.add_argument("--cache", dest="cache_path", default=None)
        args, _unknown = parser.parse_known_args()

        root = tk.Tk()
        icon_file = base_dir / "app_icon.ico"
        if icon_file.is_file():
            try:
                root.iconbitmap(str(icon_file))
            except Exception:
                pass

        app_mod.TaiwanCCTVYoloApp(root, db_path=args.db_path, cache_path=args.cache_path)
        if safe_stream is not None:
            safe_stream.write(f"[{datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] 主視窗已建立，進入事件迴圈。\n")
        root.mainloop()
        return 0

    except SystemExit as exc:
        code = exc.code if isinstance(exc.code, int) else (0 if exc.code is None else 1)
        if code != 0:
            err_detail = traceback.format_exc()
            if safe_stream is not None:
                safe_stream.write(f"[SystemExit({exc.code})]\n{err_detail}\n")
            _show_native_error(
                "台灣公開監視器 YOLO 系統 — 啟動中止",
                f"程式於啟動期間提早結束（代碼：{exc.code}）。\n\n"
                f"詳細紀錄檔：{log_path or '（無法寫入紀錄檔）'}",
            )
        return code

    except BaseException as exc:
        err_detail = traceback.format_exc()
        if safe_stream is not None:
            safe_stream.write(f"[啟動失敗]\n{err_detail}\n")
        else:
            # 最後一道保險：嘗試直接寫入暫存檔
            try:
                fallback_path = Path(tempfile.gettempdir()) / "TaiwanCCTV_YOLO_startup_error.log"
                fallback_path.write_text(err_detail, encoding="utf-8", errors="replace")
                log_path = fallback_path
            except Exception:
                pass

        short_reason = f"{type(exc).__name__}: {exc}"
        _show_native_error(
            "台灣公開監視器 YOLO 系統 — 啟動失敗",
            f"無法啟動主畫面：\n{short_reason}\n\n"
            f"請查看紀錄檔以定位原因：\n{log_path or '（無法建立紀錄檔）'}",
        )
        return 1

    finally:
        if log_file is not None:
            try:
                log_file.flush()
                log_file.close()
            except Exception:
                pass


if __name__ == "__main__":
    raise SystemExit(_launch())
'''


def find_project_dir() -> Path:
    r"""
    尋找主程式 taiwan_cctv_yolo_system.py 所在的專案資料夾。
    依序檢查：本腳本所在目錄 -> 目前工作目錄 -> 預設 C:\TaiwanCCTV_YOLO
    """
    candidates = [
        Path(__file__).resolve().parent,
        Path.cwd(),
        DEFAULT_PROJECT_DIR,
    ]
    for folder in candidates:
        if (folder / APP_MAIN_FILE).is_file():
            return folder

    raise FileNotFoundError(
        f"找不到主程式 {APP_MAIN_FILE}。\n"
        f"請確認您已將此腳本放在與 {APP_MAIN_FILE} 相同的資料夾（例如 {DEFAULT_PROJECT_DIR}）內再執行。"
    )


def create_app_icon(icon_path: Path) -> Optional[Path]:
    """
    使用 Pillow 繪製 256x256 專屬應用程式圖示並存成多解析度 .ico 檔。
    設計元素：深藍圓角底板 + 綠色 YOLO 偵測框四角 + 監視器鏡頭 + 紅點錄影燈。
    """
    try:
        from PIL import Image, ImageDraw
    except ImportError:
        print("[提醒] 未偵測到 Pillow，將改用 Windows 系統內建圖示。")
        return None

    try:
        size = 256
        img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
        draw = ImageDraw.Draw(img)

        # 1. 深色圓角背景與科技藍外框
        draw.rounded_rectangle(
            [12, 12, size - 12, size - 12],
            radius=48,
            fill=(15, 23, 42, 255),       # #0F172A
            outline=(56, 189, 248, 255),  # #38BDF8
            width=8,
        )

        # 2. YOLO 目標偵測框四個綠色角標
        bracket_color = (34, 197, 94, 255)  # #22C55E
        bw = 10
        bl = 38
        m = 46
        draw.line([(m, m + bl), (m, m), (m + bl, m)], fill=bracket_color, width=bw)
        draw.line([(size - m - bl, m), (size - m, m), (size - m, m + bl)], fill=bracket_color, width=bw)
        draw.line([(m, size - m - bl), (m, size - m), (m + bl, size - m)], fill=bracket_color, width=bw)
        draw.line(
            [(size - m - bl, size - m), (size - m, size - m), (size - m, size - m - bl)],
            fill=bracket_color,
            width=bw,
        )

        # 3. 中央監視器鏡頭同心圓
        cx, cy = size // 2, size // 2
        draw.ellipse(
            [cx - 58, cy - 58, cx + 58, cy + 58],
            fill=(30, 41, 59, 255),
            outline=(56, 189, 248, 255),
            width=6,
        )
        draw.ellipse([cx - 34, cy - 34, cx + 34, cy + 34], fill=(2, 132, 199, 255))
        draw.ellipse([cx - 18, cy - 18, cx + 18, cy + 18], fill=(15, 23, 42, 255))
        draw.ellipse([cx - 24, cy - 26, cx - 10, cy - 12], fill=(224, 242, 254, 230))

        # 4. 右上角即時監控紅點
        draw.ellipse([size - 72, 42, size - 48, 66], fill=(239, 68, 68, 255))

        img.save(
            icon_path,
            format="ICO",
            sizes=[(256, 256), (128, 128), (64, 64), (48, 48), (32, 32), (16, 16)],
        )
        return icon_path
    except Exception as exc:
        print(f"[提醒] 自訂圖示建立失敗（將改用系統圖示）：{exc}")
        return None


def create_silent_launcher(project_dir: Path) -> Path:
    """
    建立或同步更新無黑窗啟動器 run_gui.pyw。
    直接由模組單一範本 SILENT_LAUNCHER_TEMPLATE 寫出，避免重建捷徑時覆寫啟動修正。
    """
    launcher_path = project_dir / "run_gui.pyw"
    launcher_path.write_text(SILENT_LAUNCHER_TEMPLATE, encoding="utf-8")
    return launcher_path


def create_debug_bat(project_dir: Path, python_exe: Path) -> Path:
    """在專案資料夾建立除錯用 .bat 檔（想查看終端機即時輸出時可雙擊使用）。"""
    bat_path = project_dir / "啟動系統(除錯視窗).bat"
    bat_content = (
        "@echo off\r\n"
        "chcp 65001 >nul\r\n"
        f'cd /d "{project_dir}"\r\n'
        f'"{python_exe}" "{project_dir / APP_MAIN_FILE}"\r\n'
        "pause\r\n"
    )
    bat_path.write_text(bat_content, encoding="utf-8")
    return bat_path


def _decode_ps_bytes(raw: Optional[bytes]) -> str:
    """安全解碼 PowerShell 子行程輸出（相容 UTF-8 與 Windows 中文 CP950）。"""
    if not raw:
        return ""
    for enc in ("utf-8", "cp950", "mbcs"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def _resolve_gui_python_exe() -> Path:
    """
    取得與目前執行環境一致的 pythonw.exe；若同目錄無 pythonw.exe 則退回 python.exe。
    """
    py_exe = Path(sys.executable).resolve()
    pyw_exe = py_exe.with_name("pythonw.exe")
    if pyw_exe.is_file():
        return pyw_exe
    return py_exe


def create_windows_shortcut(
    project_dir: Path,
    launcher_path: Path,
    icon_path: Optional[Path],
) -> Path:
    """
    透過 Windows PowerShell 呼叫 WScript.Shell 建立桌面 .lnk 捷徑。
    - 強制 PowerShell 以 UTF-8 輸出，並以二進位模式讀取避免 Python 3.15 編碼解碼錯誤。
    - 明確核對執行檔、參數引號與工作目錄。
    """
    target_exe = _resolve_gui_python_exe()
    launcher_abs = launcher_path.resolve()
    work_dir_abs = project_dir.resolve()

    if not launcher_abs.is_file():
        raise FileNotFoundError(f"找不到啟動腳本：{launcher_abs}")

    icon_location = (
        f"{icon_path.resolve()},0"
        if (icon_path and icon_path.is_file())
        else r"%SystemRoot%\System32\shell32.dll,15"
    )

    def ps_esc(val: str) -> str:
        return val.replace("'", "''")

    # 參數以雙引號包覆，確保未來專案路徑含空白時仍能正確傳遞給 pythonw.exe
    quoted_arg = f'"{launcher_abs}"'

    ps_script = f"""
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$OutputEncoding = [System.Text.Encoding]::UTF8

$DesktopDir = [Environment]::GetFolderPath('Desktop')
$ShortcutPath = Join-Path $DesktopDir '{ps_esc(SHORTCUT_NAME)}'

$WshShell = New-Object -ComObject WScript.Shell
$Shortcut = $WshShell.CreateShortcut($ShortcutPath)
$Shortcut.TargetPath = '{ps_esc(str(target_exe))}'
$Shortcut.Arguments = '{ps_esc(quoted_arg)}'
$Shortcut.WorkingDirectory = '{ps_esc(str(work_dir_abs))}'
$Shortcut.IconLocation = '{ps_esc(icon_location)}'
$Shortcut.Description = '台灣公開監視器 YOLO 車輛與行人自動排程統計系統'
$Shortcut.Save()

Write-Output $ShortcutPath
"""

    encoded_cmd = base64.b64encode(ps_script.encode("utf-16le")).decode("ascii")
    proc = subprocess.run(
        ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-EncodedCommand", encoded_cmd],
        capture_output=True,
        text=False,
        check=False,
    )
    stdout_txt = _decode_ps_bytes(proc.stdout).strip()
    stderr_txt = _decode_ps_bytes(proc.stderr).strip()

    if proc.returncode != 0:
        raise RuntimeError(f"PowerShell 建立捷徑失敗（結束碼 {proc.returncode}）：\n{stderr_txt or stdout_txt}")

    lines = [line.strip() for line in stdout_txt.splitlines() if line.strip()]
    if not lines:
        raise RuntimeError("PowerShell 未回傳建立完成的捷徑路徑。")

    created_path = Path(lines[-1])
    if not created_path.is_file():
        raise RuntimeError(f"捷徑檔案未建立成功：{created_path}")
    return created_path


def main() -> None:
    if os.name != "nt":
        print("此腳本專為 Windows 桌面 (.lnk) 捷徑設計。")
        return

    try:
        project_dir = find_project_dir()
        print(f"[1/4] 已定位專案資料夾：{project_dir}")

        icon_path = create_app_icon(project_dir / "app_icon.ico")
        if icon_path:
            print(f"[2/4] 已建立專屬系統圖示：{icon_path}")
        else:
            print("[2/4] 將使用 Windows 預設圖示")

        launcher_path = create_silent_launcher(project_dir)
        debug_bat = create_debug_bat(project_dir, Path(sys.executable).resolve())
        print(f"[3/4] 已更新無黑窗啟動器：{launcher_path.name}（備用除錯檔：{debug_bat.name}）")

        shortcut_path = create_windows_shortcut(project_dir, launcher_path, icon_path)
        target_exe = _resolve_gui_python_exe()
        print(f"[4/4] 成功建立桌面捷徑：{shortcut_path}")
        print(f"      執行檔：{target_exe}")
        print(f'      參數："{launcher_path.resolve()}"')
        print(f"      工作目錄：{project_dir.resolve()}")
        print("\n完成！請直接到電腦桌面雙擊「台灣公開監視器 YOLO 系統」圖示啟動程式。")
    except Exception as exc:
        print(f"[錯誤] {exc}")


if __name__ == "__main__":
    main()
