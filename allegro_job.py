"""Isolated, hidden Allegro 17.4 (-nograph) worker and Cadence environment isolation helpers."""

import ctypes as c
from ctypes import wintypes as w
import hashlib
import logging
import msvcrt
import os
from pathlib import Path
import re
import subprocess
import time
import uuid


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


class ProcessEntry32W(c.Structure):
    _fields_ = [
        ("dwSize", w.DWORD), ("cntUsage", w.DWORD), ("th32ProcessID", w.DWORD),
        ("th32DefaultHeapID", c.c_void_p), ("th32ModuleID", w.DWORD), ("cntThreads", w.DWORD),
        ("th32ParentProcessID", w.DWORD), ("pcPriClassBase", c.c_long), ("dwFlags", w.DWORD),
        ("szExeFile", w.WCHAR * 260),
    ]


CREATE_SUSPENDED = 0x00000004
CREATE_UNICODE_ENVIRONMENT = 0x00000400
CREATE_NO_WINDOW = 0x08000000
STARTF_USESHOWWINDOW = 0x00000001
STARTF_USESTDHANDLES = 0x00000100
SW_HIDE = 0
WAIT_TIMEOUT = 258
TH32CS_SNAPPROCESS = 0x00000002
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
STILL_ACTIVE = 259

LICENSE_ERROR_RE = re.compile(
    r"(?:FLEXnet|Cannot find license|No license|Unable to obtain license|"
    r"licensed number of users already reached|license server|LM_LICENSE_FILE|"
    r"ERROR\s*\(\s*SPMHGE|ERROR\s*\(\s*SPMHLI|SPMHOD-48|failed to check out license|"
    r"Product license.*not available)",
    re.I,
)


def norm_path(path):
    return os.path.normcase(os.path.normpath(str(path))).replace("\\", "/").rstrip("/")


def skill_escape(value):
    return str(value).replace("\\", "/").replace('"', '\\"')


def sha256_file(path):
    h = hashlib.sha256()
    with Path(path).open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def isolated_cadence_env(work, staged_lib=None, base_env=None):
    """Build a strictly isolated per-job environment for Cadence CLI/Allegro workers.

    Overrides HOME, TEMP, TMP, CDS_SITE, and ALLEGRO_SITE so background tools
    never touch the user's global pcbenv (allegro.mru / allegro.ini) or Capture config.
    """
    work = Path(work)
    iso_home = work / "iso_home"
    pcbenv = iso_home / "pcbenv"
    iso_temp = work / "iso_temp"
    iso_site = work / "iso_site"
    pcbenv.mkdir(parents=True, exist_ok=True)
    iso_temp.mkdir(parents=True, exist_ok=True)
    iso_site.mkdir(parents=True, exist_ok=True)

    env_lines = ["source $TELENV", "set no_mru", "unset autosave"]
    if staged_lib and Path(staged_lib).is_dir():
        lib_root = Path(staged_lib)
        lib_dirs = [lib_root] + sorted(
            p for p in lib_root.rglob("*")
            if p.is_dir() and not any(part.startswith((".", "_")) for part in p.relative_to(lib_root).parts)
        )
        joined = " ".join(f'"{p.as_posix()}"' for p in lib_dirs)
        env_lines.insert(1, f"set padpath = {joined} $padpath")
        env_lines.insert(2, f"set psmpath = {joined} $psmpath")
    (pcbenv / "env").write_text("\n".join(env_lines) + "\n", encoding="ascii")

    env = dict(os.environ if base_env is None else base_env)
    env["HOME"] = str(iso_home)
    env["TEMP"] = str(iso_temp)
    env["TMP"] = str(iso_temp)
    env["CDS_SITE"] = str(iso_site)
    env["ALLEGRO_SITE"] = str(iso_site)
    return env, iso_home


def check_license_error(text):
    if not text:
        return None
    match = LICENSE_ERROR_RE.search(text)
    if not match:
        return None
    for line in text.splitlines():
        if LICENSE_ERROR_RE.search(line):
            return line.strip()
    return match.group(0)


def find_visible_windows(pid):
    """Return list of (hwnd, class_name, title) for visible top-level windows owned by pid."""
    user32 = c.WinDLL("user32", use_last_error=True)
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

    user32.EnumWindows(enum_proc(callback), 0)
    return found


def is_pid_alive(pid):
    kernel = c.WinDLL("kernel32", use_last_error=True)
    handle = kernel.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
    if not handle:
        return False
    try:
        code = w.DWORD()
        if not kernel.GetExitCodeProcess(handle, c.byref(code)):
            return False
        return code.value == STILL_ACTIVE
    finally:
        kernel.CloseHandle(handle)


def list_running_pids(exe_name):
    """Return set of PIDs matching exe_name (case-insensitive) via Win32 Toolhelp snapshot."""
    kernel = c.WinDLL("kernel32", use_last_error=True)
    snap = kernel.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    if snap == w.HANDLE(-1).value:
        return set()
    target = exe_name.casefold()
    pids = set()
    try:
        entry = ProcessEntry32W()
        entry.dwSize = c.sizeof(ProcessEntry32W)
        if kernel.Process32FirstW(snap, c.byref(entry)):
            while True:
                if entry.szExeFile.casefold() == target:
                    pids.add(int(entry.th32ProcessID))
                if not kernel.Process32NextW(snap, c.byref(entry)):
                    break
    finally:
        kernel.CloseHandle(snap)
    return pids


def detect_user_allegro_editing(formal_brd_path=None):
    """Return (is_editing: bool, reason: str) without touching any user process."""
    live_allegro = list_running_pids("allegro.exe")
    if formal_brd_path:
        lck = Path(str(formal_brd_path) + ".lck")
        if lck.is_file():
            text = lck.read_text(encoding="utf-8", errors="replace")
            m = re.search(r"(?im)^PID\s*=\s*(\d+)\s*$", text)
            if m:
                lck_pid = int(m.group(1))
                if lck_pid in live_allegro and is_pid_alive(lck_pid):
                    return True, f"检测到正式板档锁文件且编辑进程 allegro.exe (PID={lck_pid}) 正在运行"
    for pid in sorted(live_allegro):
        wins = find_visible_windows(pid)
        if wins:
            titles = ", ".join(t for _, _, t in wins if t) or "Allegro GUI"
            return True, f"检测到前台 Allegro 编辑实例 (PID={pid}: {titles})"
    return False, ""


def export_allegro(exe, product, work, staged_brd, staged_lib, source_sha256,
                   formal_root, skill_source, timeout, base_env=None):
    """Run Allegro -nograph on an isolated staged BRD copy with strict PID/path/HOME verification."""
    work = Path(work).resolve()
    staged_brd = Path(staged_brd).resolve()
    formal_root = Path(formal_root).resolve()

    # Pre-flight path and hash verification before launching Allegro
    if not staged_brd.is_file():
        raise RuntimeError(f"隔离 BRD 副本不存在：{staged_brd}")
    if staged_brd.is_relative_to(formal_root):
        raise RuntimeError(f"隔离校验失败：目标 BRD 位于正式工程目录内 ({staged_brd})")
    if not staged_brd.is_relative_to(work):
        raise RuntimeError(f"隔离校验失败：目标 BRD 不在独立工作目录内 ({staged_brd})")
    actual_sha = sha256_file(staged_brd)
    if actual_sha != source_sha256:
        raise RuntimeError(f"隔离校验失败：启动前输入 BRD 哈希不匹配 ({actual_sha} != {source_sha256})")

    env, iso_home = isolated_cadence_env(work, staged_lib=staged_lib, base_env=base_env)
    cwd = staged_brd.parent
    job_id = uuid.uuid4().hex[:12]

    out_brd = cwd / f"review-{job_id}.brd"
    status_file = cwd / f"board-status-{job_id}.tsv"
    constraints_file = cwd / f"board-constraints-{job_id}.tsv"
    receipt_file = cwd / f"allegro-receipt-{job_id}.txt"
    pid_file = cwd / f"allegro-job-{job_id}.pid"
    meta_il = cwd / f"allegro-meta-{job_id}.il"
    skill_il = cwd / f"pcb_review-{job_id}.il"
    script_scr = cwd / f"pcb_review-{job_id}.scr"
    stdout_log = cwd / f"allegro-stdout-{job_id}.log"
    stderr_log = cwd / f"allegro-stderr-{job_id}.log"

    if out_brd.exists():
        raise RuntimeError(f"隔离校验失败：唯一临时输出文件已存在 ({out_brd})")

    skill_il.write_text(Path(skill_source).read_text(encoding="utf-8"), encoding="utf-8")
    meta_il.write_text(
        "\n".join([
            f'siJobPidFile = "{skill_escape(pid_file)}"',
            f'siJobExpectedDrawing = "{skill_escape(staged_brd)}"',
            f'siJobExpectedHome = "{skill_escape(iso_home)}"',
            f'siJobFormalRoot = "{skill_escape(formal_root)}"',
            f'siJobOutBrd = "{skill_escape(out_brd.name)}"',
            f'siJobStatusFile = "{skill_escape(status_file.name)}"',
            f'siJobConstraintsFile = "{skill_escape(constraints_file.name)}"',
            f'siJobReceiptFile = "{skill_escape(receipt_file.name)}"',
        ]) + "\n",
        encoding="ascii",
    )
    script_scr.write_text(
        "version 17.4\n"
        "setwindow pcb\n"
        f'skill load("{skill_escape(meta_il.name)}")\n'
        f'skill load("{skill_escape(skill_il.name)}")\n'
        "skill axlOSExit(0)\n",
        encoding="ascii",
    )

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

    cmd = [str(exe), "-product", str(product), "-nograph", "-s", script_scr.name, staged_brd.name]
    command = c.create_unicode_buffer(subprocess.list2cmdline(cmd))
    environment = c.create_unicode_buffer(
        "\0".join(f"{k}={env[k]}" for k in sorted(env, key=str.casefold)) + "\0\0"
    )

    with open(os.devnull, "rb") as devnull_f, stdout_log.open("wb") as out_f, stderr_log.open("wb") as err_f:
        h_in = msvcrt.get_osfhandle(devnull_f.fileno())
        h_out = msvcrt.get_osfhandle(out_f.fileno())
        h_err = msvcrt.get_osfhandle(err_f.fileno())
        os.set_handle_inheritable(h_in, True)
        os.set_handle_inheritable(h_out, True)
        os.set_handle_inheritable(h_err, True)

        startup = StartupInfo()
        startup.size = c.sizeof(startup)
        startup.flags = STARTF_USESHOWWINDOW | STARTF_USESTDHANDLES
        startup.show = SW_HIDE
        startup.stdin = h_in
        startup.stdout = h_out
        startup.stderr = h_err
        proc = ProcessInfo()

        if not kernel.CreateProcessW(
            str(exe), command, None, None, True,
            CREATE_SUSPENDED | CREATE_UNICODE_ENVIRONMENT | CREATE_NO_WINDOW,
            environment, str(cwd), c.byref(startup), c.byref(proc),
        ):
            raise c.WinError(c.get_last_error())

        pid = int(proc.pid)
        exit_code = None
        popup_detected = None
        timed_out = False
        try:
            # Write child PID BEFORE resuming so pcb_review.il can verify its own PID.
            pid_file.write_text(str(pid), encoding="ascii")
            if kernel.ResumeThread(proc.thread) == 0xFFFFFFFF:
                raise c.WinError(c.get_last_error())

            deadline = time.monotonic() + timeout
            while True:
                waited = kernel.WaitForSingleObject(proc.process, 200)
                if waited == 0:
                    code = w.DWORD()
                    if not kernel.GetExitCodeProcess(proc.process, c.byref(code)):
                        raise c.WinError(c.get_last_error())
                    exit_code = int(code.value)
                    break
                if waited != WAIT_TIMEOUT:
                    raise c.WinError(c.get_last_error())
                # -nograph must never display any visible popup/dialog window.
                wins = find_visible_windows(pid)
                if wins:
                    popup_detected = "; ".join(f"{cls}:{title}" for _, cls, title in wins)
                    logging.error("Allegro 后台进程 pid=%s 出现异常窗口：%s，立即中止该进程", pid, popup_detected)
                    break
                if time.monotonic() >= deadline:
                    timed_out = True
                    break
        finally:
            if kernel.WaitForSingleObject(proc.process, 0) == WAIT_TIMEOUT:
                kernel.TerminateProcess(proc.process, 1)
                kernel.WaitForSingleObject(proc.process, 5000)
            kernel.CloseHandle(proc.thread)
            kernel.CloseHandle(proc.process)

    stdout_text = stdout_log.read_text(encoding="utf-8", errors="replace") if stdout_log.is_file() else ""
    stderr_text = stderr_log.read_text(encoding="utf-8", errors="replace") if stderr_log.is_file() else ""
    jrl_path = cwd / "allegro.jrl"
    jrl_text = jrl_path.read_text(encoding="utf-8", errors="replace") if jrl_path.is_file() else ""
    combined = stdout_text + "\n" + stderr_text + "\n" + jrl_text
    logging.info("allegro_job pid=%s cmd=%r return=%s stdout=%r stderr=%r",
                 pid, cmd, exit_code, stdout_text, stderr_text)

    if popup_detected:
        raise RuntimeError(f"Allegro 后台出现异常弹窗并已中止：{popup_detected}")
    if timed_out:
        lic = check_license_error(combined)
        if lic:
            raise RuntimeError(f"Cadence 许可证不可用（超时中止）：{lic}")
        raise RuntimeError(f"Allegro 后台进程 pid={pid} 超时（{timeout}s）")

    lic = check_license_error(combined)
    if lic:
        raise RuntimeError(f"Cadence 许可证或工程关联异常：{lic}")

    if not receipt_file.is_file():
        if exit_code != 0 and "Opening existing design" not in combined:
            raise RuntimeError(f"Allegro 后台进程 pid={pid} 启动即退出（exit={exit_code}，可能许可证不可用或环境异常），未打开设计")
        raise RuntimeError(f"Allegro 后台进程 pid={pid} 退出码 {exit_code}，缺少隔离校验回执")

    receipt = {}
    for line in receipt_file.read_text(encoding="utf-8", errors="replace").splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            receipt[k.strip()] = v.strip()

    if receipt.get("status") != "OK":
        raise RuntimeError(f"Allegro 隔离校验失败：{receipt.get('error') or receipt}")
    if receipt.get("pid") != str(pid):
        raise RuntimeError(f"Allegro 进程身份不符：回执 pid={receipt.get('pid')} != 预期 {pid}")
    if norm_path(receipt.get("drawing", "")) != norm_path(staged_brd):
        raise RuntimeError(f"Allegro 活动设计路径不符：{receipt.get('drawing')} != {staged_brd}")
    if norm_path(receipt.get("home", "")) != norm_path(iso_home):
        raise RuntimeError(f"Allegro 隔离 HOME 不符：{receipt.get('home')} != {iso_home}")
    if receipt.get("out_brd", "").casefold() != out_brd.name.casefold():
        raise RuntimeError(f"Allegro 输出文件名不符：{receipt.get('out_brd')} != {out_brd.name}")
    if exit_code != 0 or not out_brd.is_file() or not status_file.is_file() or not constraints_file.is_file():
        raise RuntimeError(f"Allegro 后台导出未完整完成（exit={exit_code}）")
    if status_file.read_text(encoding="utf-8", errors="replace").splitlines()[-1:] != ["done"]:
        raise RuntimeError("Allegro 状态报告缺少 done 结束标记")
    if constraints_file.read_text(encoding="utf-8", errors="replace").splitlines()[-1:] != ["done"]:
        raise RuntimeError("Allegro 约束报告缺少 done 结束标记")
    if sha256_file(staged_brd) != source_sha256:
        raise RuntimeError("隔离校验失败：导出后输入 BRD 副本哈希被意外修改")

    return status_file, constraints_file, out_brd, pid, env


def export_lib_batch(exe, product, work, staged_lib, pad_items, dra_items,
                     formal_root, skill_source, timeout, base_env=None):
    """Run one isolated Allegro -nograph session to read explicit .pad attributes and .dra footprints."""
    work = Path(work).resolve()
    formal_root = Path(formal_root).resolve()
    for rel, dra_path in dra_items:
        p = Path(dra_path).resolve()
        if not p.is_file():
            raise RuntimeError(f"隔离 DRA 副本不存在：{p} ({rel})")
        if p.is_relative_to(formal_root):
            raise RuntimeError(f"隔离校验失败：目标 DRA 位于正式工程目录内 ({p})")
        if not p.is_relative_to(work):
            raise RuntimeError(f"隔离校验失败：目标 DRA 不在独立工作目录内 ({p})")

    env, iso_home = isolated_cadence_env(work, staged_lib=staged_lib, base_env=base_env)
    cwd = work / "lib_cwd"
    cwd.mkdir(parents=True, exist_ok=True)
    job_id = uuid.uuid4().hex[:12]

    out_tsv = cwd / f"lib-export-{job_id}.tsv"
    receipt_file = cwd / f"lib-receipt-{job_id}.txt"
    pid_file = cwd / f"lib-job-{job_id}.pid"
    meta_il = cwd / f"lib-meta-{job_id}.il"
    skill_il = cwd / f"lib_export-{job_id}.il"
    script_scr = cwd / f"lib_export-{job_id}.scr"
    stdout_log = cwd / f"lib-stdout-{job_id}.log"
    stderr_log = cwd / f"lib-stderr-{job_id}.log"

    pad_expr = " ".join(
        f'list("{skill_escape(rel)}" "{skill_escape(stem)}")' for rel, stem in pad_items
    )
    dra_expr = " ".join(
        f'list("{skill_escape(rel)}" "{skill_escape(Path(p).resolve())}")' for rel, p in dra_items
    )

    skill_il.write_text(Path(skill_source).read_text(encoding="utf-8"), encoding="utf-8")
    meta_il.write_text(
        "\n".join([
            f'siLibPidFile = "{skill_escape(pid_file)}"',
            f'siLibExpectedHome = "{skill_escape(iso_home)}"',
            f'siLibFormalRoot = "{skill_escape(formal_root)}"',
            f'siLibOutFile = "{skill_escape(out_tsv.name)}"',
            f'siLibReceiptFile = "{skill_escape(receipt_file.name)}"',
            f'siLibPadList = list({pad_expr})',
            f'siLibDraList = list({dra_expr})',
        ]) + "\n",
        encoding="ascii",
    )
    script_scr.write_text(
        "version 17.4\n"
        "setwindow pcb\n"
        f'skill load("{skill_escape(meta_il.name)}")\n'
        f'skill load("{skill_escape(skill_il.name)}")\n'
        "skill axlOSExit(0)\n",
        encoding="ascii",
    )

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

    cmd = [str(exe), "-product", str(product), "-nograph", "-s", script_scr.name]
    command = c.create_unicode_buffer(subprocess.list2cmdline(cmd))
    environment = c.create_unicode_buffer(
        "\0".join(f"{k}={env[k]}" for k in sorted(env, key=str.casefold)) + "\0\0"
    )

    with open(os.devnull, "rb") as devnull_f, stdout_log.open("wb") as out_f, stderr_log.open("wb") as err_f:
        h_in = msvcrt.get_osfhandle(devnull_f.fileno())
        h_out = msvcrt.get_osfhandle(out_f.fileno())
        h_err = msvcrt.get_osfhandle(err_f.fileno())
        os.set_handle_inheritable(h_in, True)
        os.set_handle_inheritable(h_out, True)
        os.set_handle_inheritable(h_err, True)

        startup = StartupInfo()
        startup.size = c.sizeof(startup)
        startup.flags = STARTF_USESHOWWINDOW | STARTF_USESTDHANDLES
        startup.show = SW_HIDE
        startup.stdin = h_in
        startup.stdout = h_out
        startup.stderr = h_err
        proc = ProcessInfo()

        if not kernel.CreateProcessW(
            str(exe), command, None, None, True,
            CREATE_SUSPENDED | CREATE_UNICODE_ENVIRONMENT | CREATE_NO_WINDOW,
            environment, str(cwd), c.byref(startup), c.byref(proc),
        ):
            raise c.WinError(c.get_last_error())

        pid = int(proc.pid)
        exit_code = None
        popup_detected = None
        timed_out = False
        try:
            pid_file.write_text(str(pid), encoding="ascii")
            if kernel.ResumeThread(proc.thread) == 0xFFFFFFFF:
                raise c.WinError(c.get_last_error())

            deadline = time.monotonic() + timeout
            while True:
                waited = kernel.WaitForSingleObject(proc.process, 200)
                if waited == 0:
                    code = w.DWORD()
                    if not kernel.GetExitCodeProcess(proc.process, c.byref(code)):
                        raise c.WinError(c.get_last_error())
                    exit_code = int(code.value)
                    break
                if waited != WAIT_TIMEOUT:
                    raise c.WinError(c.get_last_error())
                wins = find_visible_windows(pid)
                if wins:
                    popup_detected = "; ".join(f"{cls}:{title}" for _, cls, title in wins)
                    logging.error("Allegro LIB 批处理 pid=%s 出现异常窗口：%s，立即中止该进程", pid, popup_detected)
                    break
                if time.monotonic() >= deadline:
                    timed_out = True
                    break
        finally:
            if kernel.WaitForSingleObject(proc.process, 0) == WAIT_TIMEOUT:
                kernel.TerminateProcess(proc.process, 1)
                kernel.WaitForSingleObject(proc.process, 5000)
            kernel.CloseHandle(proc.thread)
            kernel.CloseHandle(proc.process)

    stdout_text = stdout_log.read_text(encoding="utf-8", errors="replace") if stdout_log.is_file() else ""
    stderr_text = stderr_log.read_text(encoding="utf-8", errors="replace") if stderr_log.is_file() else ""
    jrl_path = cwd / "allegro.jrl"
    jrl_text = jrl_path.read_text(encoding="utf-8", errors="replace") if jrl_path.is_file() else ""
    combined = stdout_text + "\n" + stderr_text + "\n" + jrl_text
    logging.info("allegro_lib_batch pid=%s pads=%d dras=%d return=%s stdout=%r stderr=%r",
                 pid, len(pad_items), len(dra_items), exit_code, stdout_text[:1000], stderr_text[:1000])

    if popup_detected:
        raise RuntimeError(f"Allegro LIB 批处理出现异常弹窗并已中止：{popup_detected}")
    if timed_out:
        lic = check_license_error(combined)
        if lic:
            raise RuntimeError(f"Cadence 许可证不可用（超时中止）：{lic}")
        raise RuntimeError(f"Allegro LIB 批处理 pid={pid} 超时（{timeout}s）")
    lic = check_license_error(combined)
    if lic:
        raise RuntimeError(f"Cadence 许可证异常：{lic}")
    if not receipt_file.is_file():
        raise RuntimeError(f"Allegro LIB 批处理 pid={pid} 退出码 {exit_code}，缺少隔离校验回执")

    receipt = {}
    for line in receipt_file.read_text(encoding="utf-8", errors="replace").splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            receipt[k.strip()] = v.strip()
    if receipt.get("status") != "OK":
        raise RuntimeError(f"Allegro LIB 隔离校验失败：{receipt.get('error') or receipt}")
    if receipt.get("pid") != str(pid):
        raise RuntimeError(f"Allegro LIB 进程身份不符：回执 pid={receipt.get('pid')} != {pid}")
    if norm_path(receipt.get("home", "")) != norm_path(iso_home):
        raise RuntimeError(f"Allegro LIB 隔离 HOME 不符：{receipt.get('home')} != {iso_home}")
    if exit_code != 0 or not out_tsv.is_file():
        raise RuntimeError(f"Allegro LIB 批处理未完整完成（exit={exit_code}）")
    if out_tsv.read_text(encoding="utf-8", errors="replace").splitlines()[-1:] != ["done"]:
        raise RuntimeError("Allegro LIB 导出文件缺少 done 结束标记")
    return out_tsv, pid
