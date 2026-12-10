#!/usr/bin/env python3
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
