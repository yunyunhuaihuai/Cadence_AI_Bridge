"""One-shot, hidden Capture 17.4 session for an isolated review job."""

import ctypes as c
from ctypes import wintypes as w
import logging
import os
from pathlib import Path
import re
import subprocess
import time


class StartupInfo(c.Structure):
    _fields_ = [
        ("size", w.DWORD), ("reserved", w.LPWSTR), ("desktop", w.LPWSTR), ("title", w.LPWSTR),
        ("x", w.DWORD), ("y", w.DWORD), ("width", w.DWORD), ("height", w.DWORD),
        ("columns", w.DWORD), ("rows", w.DWORD), ("fill", w.DWORD), ("flags", w.DWORD),
        ("show", w.WORD), ("reserved_size", w.WORD), ("reserved_bytes", c.c_void_p),
        ("stdin", w.HANDLE), ("stdout", w.HANDLE), ("stderr", w.HANDLE),
    ]


class ProcessInfo(c.Structure):
    _fields_ = [("process", w.HANDLE), ("thread", w.HANDLE), ("pid", w.DWORD), ("tid", w.DWORD)]


CREATE_SUSPENDED = 0x00000004
CREATE_UNICODE_ENVIRONMENT = 0x00000400
STARTF_USESHOWWINDOW = 1
SW_HIDE = 0
WAIT_TIMEOUT = 258


def tcl_path(path):
    value = path.as_posix()
    if any(char in value for char in "{}\r\n"):
        raise ValueError(f"Capture 脚本路径含不支持的字符：{value}")
    return "{" + value + "}"


from allegro_job import check_license_error, find_visible_windows

WM_COMMAND = 0x0111
IDOK = 1
IDNO = 7


def _dialog_text(hwnd):
    user32 = c.WinDLL("user32", use_last_error=True)
    texts = []
    enum_proc = c.WINFUNCTYPE(w.BOOL, w.HWND, w.LPARAM)

    def callback(child, _lparam):
        buf = c.create_unicode_buffer(1024)
        user32.GetWindowTextW(child, buf, 1024)
        value = buf.value.strip()
        if value:
            texts.append(value)
        return True

    user32.EnumChildWindows(hwnd, enum_proc(callback), 0)
    return " | ".join(texts)


def _worker(exe, work, profile, env, result, timeout):
    kernel = c.WinDLL("kernel32", use_last_error=True)
    kernel.CreateProcessW.argtypes = (
        w.LPCWSTR, w.LPWSTR, c.c_void_p, c.c_void_p, w.BOOL, w.DWORD, c.c_void_p,
        w.LPCWSTR, c.POINTER(StartupInfo), c.POINTER(ProcessInfo),
    )
    kernel.ResumeThread.argtypes = (w.HANDLE,)
    kernel.ResumeThread.restype = w.DWORD
    kernel.WaitForSingleObject.argtypes = (w.HANDLE, w.DWORD)
    kernel.WaitForSingleObject.restype = w.DWORD
    kernel.GetExitCodeProcess.argtypes = (w.HANDLE, c.POINTER(w.DWORD))
    kernel.TerminateProcess.argtypes = (w.HANDLE, w.UINT)
    kernel.CloseHandle.argtypes = (w.HANDLE,)

    cmd = [str(exe), "-i", str(profile)]
    command = c.create_unicode_buffer(subprocess.list2cmdline(cmd))
    environment = c.create_unicode_buffer("\0".join(
        f"{key}={env[key]}" for key in sorted(env, key=str.casefold)) + "\0\0")
    startup = StartupInfo()
    startup.size, startup.flags, startup.show = c.sizeof(startup), STARTF_USESHOWWINDOW, SW_HIDE
    proc = ProcessInfo()
    if not kernel.CreateProcessW(str(exe), command, None, None, False,
                                 CREATE_SUSPENDED | CREATE_UNICODE_ENVIRONMENT, environment, str(work),
                                 c.byref(startup), c.byref(proc)):
        raise c.WinError(c.get_last_error())
    try:
        # Publish the owned PID before resuming Capture. The Tcl checks it before loading any design.
        (work / "capture.pid").write_text(str(proc.pid), encoding="ascii")
        if kernel.ResumeThread(proc.thread) == 0xFFFFFFFF:
            raise c.WinError(c.get_last_error())
        deadline = time.monotonic() + timeout
        popup_since = None
        dismissed_hwnds = set()
        user32 = c.WinDLL("user32", use_last_error=True)
        while time.monotonic() < deadline:
            waited = kernel.WaitForSingleObject(proc.process, 200)
            if waited == WAIT_TIMEOUT and result.is_file():
                # Allow graceful shutdown after the committed result, then release only this worker.
                waited = kernel.WaitForSingleObject(proc.process, 2000)
                if waited == WAIT_TIMEOUT:
                    return proc.pid, None
            if waited == 0:
                exit_code = w.DWORD()
                if not kernel.GetExitCodeProcess(proc.process, c.byref(exit_code)):
                    raise c.WinError(c.get_last_error())
                return proc.pid, exit_code.value
            if waited != WAIT_TIMEOUT:
                raise c.WinError(c.get_last_error())
            # Abort if an unexpected visible modal dialog (#32770) blocks this background Capture PID.
            dialogs = []
            for hwnd, cls, title in find_visible_windows(int(proc.pid)):
                if cls != "#32770":
                    continue
                if "Printing" in title or "Cancel Design Rules Checking" in title:
                    continue
                text = _dialog_text(hwnd) if title == "OrCAD Capture" else ""
                if title == "OrCAD Capture" and "ORCAP-15030" in text:
                    if hwnd not in dismissed_hwnds:
                        dismissed_hwnds.add(hwnd)
                        logging.info("Capture 后台 pid=%s 自动关闭已知 DRC 弹窗 ORCAP-15030：%s", proc.pid, text)
                        user32.PostMessageW(hwnd, WM_COMMAND, IDOK, 0)
                    continue
                if title == "OrCAD Capture" and "ORCAP-1805" in text:
                    if hwnd not in dismissed_hwnds:
                        dismissed_hwnds.add(hwnd)
                        logging.info("Capture 后台 pid=%s 自动关闭已知 DRC 弹窗 ORCAP-1805（选否）：%s", proc.pid, text)
                        user32.PostMessageW(hwnd, WM_COMMAND, IDNO, 0)
                    continue
                detail_text = text if text else _dialog_text(hwnd)
                dialogs.append((cls, title, detail_text))
            if dialogs:
                if popup_since is None:
                    popup_since = time.monotonic()
                elif time.monotonic() - popup_since >= 2.0:
                    desc = "; ".join(
                        f"{cls}:{title} ({txt})" if txt else f"{cls}:{title}"
                        for cls, title, txt in dialogs
                    )
                    raise RuntimeError(f"Capture 后台出现异常弹窗并已中止：{desc}")
            else:
                popup_since = None
        raise subprocess.TimeoutExpired(cmd, timeout)
    finally:
        if kernel.WaitForSingleObject(proc.process, 0) == WAIT_TIMEOUT:
            kernel.TerminateProcess(proc.process, 1)
            kernel.WaitForSingleObject(proc.process, 5000)
        kernel.CloseHandle(proc.thread)
        kernel.CloseHandle(proc.process)


def export_capture(exe, work, script, timeout, profile_source):
    profile = work / "ini"
    profile.mkdir()
    # The locally installed 17.4 profile supplies the native printer and license settings.
    # Preserve its byte encoding and change only this worker's copy.
    seed = profile_source.read_bytes()
    # Strictly disable Intertool Communication (ITC) and journaling inside the background worker only.
    settings = {
        b"EnableStartPage": b"False",
        b"CaptureTclAutoLoadScope": b"EnableAllInstall",
        b"Journaling.......": b"False",
        b"EnableITC........": b"False",
        b"EnableLegacyITC.....": b"False",
    }
    for key, value in settings.items():
        if re.search(rb"(?im)^" + re.escape(key) + rb"=", seed):
            seed = re.sub(rb"(?im)^" + re.escape(key) + rb"=[^\r\n]*", key + b"=" + value, seed)
        else:
            seed = re.sub(rb"(?im)^(\[Preferences\]\r?\n)", rb"\1" + key + b"=" + value + b"\r\n", seed, count=1)
    # Strip Recent File List inside worker copy so background worker never references formal MRU.
    seed = re.sub(rb"(?is)\[Recent File List\].*?(?=\r?\n\[|\Z)", b"[Recent File List]\r\n", seed)
    (profile / "Capture.ini").write_bytes(seed)
    site = work / "site"
    autoload = site / "cdssetup/OrCAD_Capture/17.4.0/tclscripts/capAutoLoad"
    autoload.mkdir(parents=True)
    bootstrap = Path(__file__).with_name("capture_bootstrap.tcl").read_text(encoding="utf-8")
    (autoload / "cadenceReview.tcl").write_text(
        "set ::siReviewJob " + tcl_path(work) + "\n" + bootstrap, encoding="utf-8"
    )
    (work / "capture-operation.tcl").write_text(script, encoding="utf-8")
    result = work / "capture-result.txt"
    scratch = work / "temp"
    scratch.mkdir()
    iso_home = work / "home"
    iso_home.mkdir()
    env = dict(os.environ, ENABLE_CAPTURE_PARALLEL_AUTOMATION_RUN="TRUE",
               HOME=str(iso_home), CDS_SITE=str(site), ALLEGRO_SITE=str(site),
               TEMP=str(scratch), TMP=str(scratch), CAPTURE_DEBUG_LOG_PATH=str(work))
    try:
        pid, code = _worker(exe, work, profile, env, result, timeout)
    except subprocess.TimeoutExpired as error:
        progress = work / "capture-progress.txt"
        where = progress.read_text(encoding="utf-8").strip() if progress.is_file() else "初始化"
        raise RuntimeError(f"Capture 后台超时（{where}）") from error
    if not result.is_file():
        raise RuntimeError(f"Capture 独立进程退出 {code}，没有导出回执")
    reply = result.read_text(encoding="utf-8").splitlines()
    if reply[:2] != [str(pid), "0"] or code not in (0, None):
        detail = " ".join(reply[2:]) or str(code)
        lic = check_license_error(detail)
        if lic:
            raise RuntimeError(f"Capture 许可证异常：{lic}")
        raise RuntimeError("Capture 后台导出失败：" + detail)
    logging.info("Capture 独立进程 pid=%s，退出=%s，工作区=%s", pid, code, work)
