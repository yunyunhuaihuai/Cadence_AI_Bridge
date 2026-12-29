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
JobObjectExtendedLimitInformation = 9
JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
HIDDEN_DESKTOP_NAME = "CadenceBgDesktop"
DESKTOP_ACCESS = 0x0001 | 0x0002 | 0x0008 | 0x0010 | 0x0020 | 0x0040 | 0x0080
GENERIC_ALL = 0x10000000


class _IoCounters(c.Structure):
    _fields_ = [
        ("ReadOperationCount", c.c_uint64), ("WriteOperationCount", c.c_uint64),
        ("OtherOperationCount", c.c_uint64), ("ReadTransferCount", c.c_uint64),
        ("WriteTransferCount", c.c_uint64), ("OtherTransferCount", c.c_uint64),
    ]


class _JobObjectBasicLimitInfo(c.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", c.c_int64), ("PerJobUserTimeLimit", c.c_int64),
        ("LimitFlags", w.DWORD), ("MinimumWorkingSetSize", c.c_size_t),
        ("MaximumWorkingSetSize", c.c_size_t), ("ActiveProcessLimit", w.DWORD),
        ("Affinity", c.c_size_t), ("PriorityClass", w.DWORD), ("SchedulingClass", w.DWORD),
    ]


class _JobObjectExtendedLimitInfo(c.Structure):
    _fields_ = [
        ("BasicLimitInformation", _JobObjectBasicLimitInfo), ("IoInfo", _IoCounters),
        ("ProcessMemoryLimit", c.c_size_t), ("JobMemoryLimit", c.c_size_t),
        ("PeakProcessMemoryUsed", c.c_size_t), ("PeakJobMemoryUsed", c.c_size_t),
    ]


def _create_kill_on_close_job():
    kernel = c.WinDLL("kernel32", use_last_error=True)
    kernel.CreateJobObjectW.argtypes = (c.c_void_p, w.LPCWSTR)
    kernel.CreateJobObjectW.restype = w.HANDLE
    kernel.SetInformationJobObject.argtypes = (w.HANDLE, c.c_int, c.c_void_p, w.DWORD)
    kernel.SetInformationJobObject.restype = w.BOOL
    hjob = kernel.CreateJobObjectW(None, None)
    if not hjob:
        raise c.WinError(c.get_last_error())
    info = _JobObjectExtendedLimitInfo()
    info.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    size = c.sizeof(info)
    if not kernel.SetInformationJobObject(hjob, JobObjectExtendedLimitInformation, c.byref(info), size):
        err = c.get_last_error()
        kernel.CloseHandle(hjob)
        raise c.WinError(err)
    return hjob


def _open_or_create_hidden_desktop(name=HIDDEN_DESKTOP_NAME):
    user32 = c.WinDLL("user32", use_last_error=True)
    user32.OpenDesktopW.argtypes = (w.LPCWSTR, w.DWORD, w.BOOL, w.DWORD)
    user32.OpenDesktopW.restype = w.HANDLE
    user32.CreateDesktopW.argtypes = (w.LPCWSTR, w.LPCWSTR, c.c_void_p, w.DWORD, w.DWORD, c.c_void_p)
    user32.CreateDesktopW.restype = w.HANDLE
    hdesk = user32.OpenDesktopW(name, 0, False, DESKTOP_ACCESS)
    if hdesk:
        return hdesk
    hdesk = user32.CreateDesktopW(name, None, None, 0, GENERIC_ALL, None)
    if not hdesk:
        raise c.WinError(c.get_last_error())
    return hdesk


def _find_visible_windows_on_desktop(hdesk, pid):
    user32 = c.WinDLL("user32", use_last_error=True)
    user32.EnumDesktopWindows.argtypes = (w.HANDLE, c.c_void_p, w.LPARAM)
    user32.EnumDesktopWindows.restype = w.BOOL
    found = []
    enum_proc = c.WINFUNCTYPE(w.BOOL, w.HWND, w.LPARAM)

    def callback(hwnd, _lparam):
        if not user32.IsWindowVisible(hwnd):
            return True
        win_pid = w.DWORD()
        user32.GetWindowThreadProcessId(hwnd, c.byref(win_pid))
        if win_pid.value == pid:
            cls_buf = c.create_unicode_buffer(256)
            title_buf = c.create_unicode_buffer(512)
            user32.GetClassNameW(hwnd, cls_buf, 256)
            user32.GetWindowTextW(hwnd, title_buf, 512)
            found.append((hwnd, cls_buf.value, title_buf.value))
        return True

    user32.EnumDesktopWindows(hdesk, enum_proc(callback), 0)
    return found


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


def _worker(exe, work, profile, env, result, timeout, hidden_desktop=False):
    kernel = c.WinDLL("kernel32", use_last_error=True)
    user32 = c.WinDLL("user32", use_last_error=True)
    kernel.CreateProcessW.argtypes = (
        w.LPCWSTR, w.LPWSTR, c.c_void_p, c.c_void_p, w.BOOL, w.DWORD, c.c_void_p,
        w.LPCWSTR, c.POINTER(StartupInfo), c.POINTER(ProcessInfo),
    )
    kernel.AssignProcessToJobObject.argtypes = (w.HANDLE, w.HANDLE)
    kernel.AssignProcessToJobObject.restype = w.BOOL
    kernel.ResumeThread.argtypes = (w.HANDLE,)
    kernel.ResumeThread.restype = w.DWORD
    kernel.WaitForSingleObject.argtypes = (w.HANDLE, w.DWORD)
    kernel.WaitForSingleObject.restype = w.DWORD
    kernel.GetExitCodeProcess.argtypes = (w.HANDLE, c.POINTER(w.DWORD))
    kernel.TerminateProcess.argtypes = (w.HANDLE, w.UINT)
    kernel.CloseHandle.argtypes = (w.HANDLE,)
    user32.CloseDesktop.argtypes = (w.HANDLE,)
    user32.CloseDesktop.restype = w.BOOL

    hjob = _create_kill_on_close_job()
    hdesk = _open_or_create_hidden_desktop(HIDDEN_DESKTOP_NAME) if hidden_desktop else None

    cmd = [str(exe), "-i", str(profile)]
    command = c.create_unicode_buffer(subprocess.list2cmdline(cmd))
    environment = c.create_unicode_buffer("\0".join(
        f"{key}={env[key]}" for key in sorted(env, key=str.casefold)) + "\0\0")
    startup = StartupInfo()
    startup.size, startup.flags, startup.show = c.sizeof(startup), STARTF_USESHOWWINDOW, SW_HIDE
    if hidden_desktop:
        startup.desktop = f"WinSta0\\{HIDDEN_DESKTOP_NAME}"
    proc = ProcessInfo()
    try:
        if not kernel.CreateProcessW(str(exe), command, None, None, False,
                                     CREATE_SUSPENDED | CREATE_UNICODE_ENVIRONMENT, environment, str(work),
                                     c.byref(startup), c.byref(proc)):
            raise c.WinError(c.get_last_error())
    except Exception:
        if hdesk:
            user32.CloseDesktop(hdesk)
        kernel.CloseHandle(hjob)
        raise
    try:
        # Assign suspended worker to kill-on-close Job Object before resuming.
        if not kernel.AssignProcessToJobObject(hjob, proc.process):
            raise c.WinError(c.get_last_error())
        # Publish the owned PID before resuming Capture. The Tcl checks it before loading any design.
        (work / "capture.pid").write_text(str(proc.pid), encoding="ascii")
        if kernel.ResumeThread(proc.thread) == 0xFFFFFFFF:
            raise c.WinError(c.get_last_error())
        deadline = time.monotonic() + timeout
        popup_since = None
        dismissed_hwnds = set()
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
            windows = (_find_visible_windows_on_desktop(hdesk, int(proc.pid))
                       if hdesk else find_visible_windows(int(proc.pid)))
            dialogs = []
            for hwnd, cls, title in windows:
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
        kernel.CloseHandle(hjob)
        if hdesk:
            user32.CloseDesktop(hdesk)


def export_capture(exe, work, script, timeout, profile_source,
                   hidden_desktop=False, allow_script_error=False):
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
        pid, code = _worker(exe, work, profile, env, result, timeout, hidden_desktop=hidden_desktop)
    except subprocess.TimeoutExpired as error:
        progress = work / "capture-progress.txt"
        where = progress.read_text(encoding="utf-8").strip() if progress.is_file() else "初始化"
        raise RuntimeError(f"Capture 后台超时（{where}）") from error
    if not result.is_file():
        raise RuntimeError(f"Capture 独立进程退出 {code}，没有导出回执")
    reply = result.read_text(encoding="utf-8").splitlines()
    if reply[:2] != [str(pid), "0"] or code not in (0, None):
        if allow_script_error and reply[:1] == [str(pid)] and code in (0, None):
            logging.warning("Capture 独立进程（合并会话）pid=%s 存在部分异常，交由各项独立验收：%s",
                            pid, " ".join(reply[2:]))
            return pid, code, reply
        detail = " ".join(reply[2:]) or str(code)
        lic = check_license_error(detail)
        if lic:
            raise RuntimeError(f"Capture 许可证异常：{lic}")
        raise RuntimeError("Capture 后台导出失败：" + detail)
    logging.info("Capture 独立进程 pid=%s，桌面=%s，退出=%s，工作区=%s",
                 pid, HIDDEN_DESKTOP_NAME if hidden_desktop else "Default", code, work)
    return pid, code, reply
