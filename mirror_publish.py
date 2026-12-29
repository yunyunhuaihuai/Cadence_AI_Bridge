"""Incremental atomic publisher to Google Drive mirror directory + Windows toast notifications."""

import copy
import hashlib
import json
import logging
import os
from pathlib import Path, PurePosixPath
import shutil
import subprocess
import time
import uuid
from xml.sax.saxutils import escape as xml_escape

from allegro_job import list_running_pids

RETRY_DELAYS = (0.2, 0.5, 1.0, 1.5, 2.0)
TRANSIENT_WINERRORS = {5, 32, 33}
TOAST_APP_ID = r"{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\WindowsPowerShell\v1.0\powershell.exe"
TOAST_PS_SCRIPT = (
    "[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] | Out-Null; "
    "[Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime] | Out-Null; "
    "$xml = New-Object Windows.Data.Xml.Dom.XmlDocument; "
    "$xml.LoadXml($env:CADENCE_TOAST_XML); "
    "$toast = [Windows.UI.Notifications.ToastNotification]::new($xml); "
    "[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier($env:CADENCE_TOAST_APPID).Show($toast)"
)

_SCH_KNOWN_OUTPUTS = {
    "schematic_pdf": ("schematic.pdf", "schematic-pages.tsv"),
    "drc": ("schematic.drc", "drc-rules.json", "source-unverified.drc"),
    "pcb_netlist": (
        "connectivity.json", "netlist-diagnostics.txt", "pstchip.dat",
        "pstxnet.dat", "pstxprt.dat", "schematic-components.csv", "schematic-connections.csv",
    ),
}


def sha256_file(path):
    h = hashlib.sha256()
    with Path(path).open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _ensure_within(target, root, allow_root=False):
    resolved_target = Path(target).resolve()
    resolved_root = Path(root).resolve()
    if not resolved_target.is_relative_to(resolved_root):
        raise ValueError(f"路径越界拒绝访问：{resolved_target} 不在 {resolved_root} 内")
    if not allow_root and resolved_target == resolved_root:
        raise ValueError(f"路径门禁拒绝直接操作根目录：{resolved_target}")
    return resolved_target


def _safe_rel_path(rel_str):
    if ":" in rel_str or not rel_str or "\\" in rel_str or rel_str.startswith("/"):
        raise ValueError(f"非法相对路径：{rel_str!r}")
    pure = PurePosixPath(rel_str)
    if pure.is_absolute() or ".." in pure.parts or any(p in ("", ".") for p in pure.parts):
        raise ValueError(f"非法相对路径：{rel_str!r}")
    return pure


def _is_transient_lock(exc):
    return isinstance(exc, PermissionError) or getattr(exc, "winerror", None) in TRANSIENT_WINERRORS


def _replace_with_retry(src_staged, dst, retries=6):
    last_exc = None
    for attempt in range(retries):
        try:
            os.replace(src_staged, dst)
            return
        except OSError as exc:
            if not _is_transient_lock(exc) or attempt >= retries - 1:
                raise
            last_exc = exc
            delay = RETRY_DELAYS[min(attempt, len(RETRY_DELAYS) - 1)]
            logging.warning("镜像原子替换遇瞬时锁（winerror=%s），%.1fs 后重试 %d/%d：%s",
                            getattr(exc, "winerror", None), delay, attempt + 1, retries, dst)
            time.sleep(delay)
    if last_exc:
        raise last_exc


def _unlink_with_retry(path, retries=6):
    last_exc = None
    for attempt in range(retries):
        try:
            Path(path).unlink()
            return
        except FileNotFoundError:
            return
        except OSError as exc:
            if not _is_transient_lock(exc) or attempt >= retries - 1:
                raise
            last_exc = exc
            delay = RETRY_DELAYS[min(attempt, len(RETRY_DELAYS) - 1)]
            logging.warning("镜像删除遇瞬时锁（winerror=%s），%.1fs 后重试 %d/%d：%s",
                            getattr(exc, "winerror", None), delay, attempt + 1, retries, path)
            time.sleep(delay)
    if last_exc:
        raise last_exc


def _entry_key(entry):
    return (
        entry.get("module"),
        entry.get("design"),
        entry.get("file_type"),
        entry.get("source_path"),
    )


def _fallback_preserve_candidates(entry, current_dir):
    """Best-effort existing output detection when a failed entry has no prior manifest record."""
    found = set()
    mod = entry.get("module")
    design = entry.get("design")
    ftype = entry.get("file_type")
    if mod == "LIB" and entry.get("source"):
        kind = "padstacks" if ftype == "padstack" else "footprints"
        rel_dir = Path("LIB") / kind / PurePosixPath(entry["source"]).with_suffix("")
        candidate_dir = current_dir / rel_dir
        if candidate_dir.is_dir():
            _ensure_within(candidate_dir, current_dir)
            for p in candidate_dir.rglob("*"):
                if p.is_file():
                    found.add(p.relative_to(current_dir).as_posix())
    elif mod == "SCH" and design and ftype in _SCH_KNOWN_OUTPUTS:
        for fname in _SCH_KNOWN_OUTPUTS[ftype]:
            rel = f"SCH/{design}/{fname}"
            if (current_dir / rel).is_file():
                found.add(rel)
    elif mod == "PCB" and design:
        candidate_dir = current_dir / "PCB" / design
        if candidate_dir.is_dir():
            _ensure_within(candidate_dir, current_dir)
            for p in candidate_dir.rglob("*"):
                if p.is_file():
                    found.add(p.relative_to(current_dir).as_posix())
    return found


def _load_manifest_if_valid(path):
    p = Path(path)
    if not p.is_file():
        return None
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
        return None


def _removed_outputs(previous, latest, source_root):
    """Only local snapshot ownership and a confirmed absent source authorize deletion."""
    if not previous or not source_root or previous.get("project") != latest.get("project"):
        return
    root = Path(source_root).resolve()
    if not root.is_dir():
        return
    live = {str(e.get("source_path")).casefold() for e in latest["entries"]}
    for entry in previous["entries"]:
        source = entry.get("source_path")
        if not source or source.casefold() in live or entry.get("status") not in ("success", "partial"):
            continue
        _safe_rel_path(source)
        if not (root / PurePosixPath(source).parts[0]).is_dir():
            continue  # module unavailable
        try:
            _ensure_within(root / source, root).stat()
        except FileNotFoundError:
            pass
        else:
            continue
        for rel, sha in entry.get("outputs_sha256", {}).items():
            if sha and previous["outputs_sha256"].get(rel) == sha:
                yield rel, sha


def publish_snapshot_to_mirror(snapshot_dir, current_dir, staging_root, *,
                               previous_snapshot=None, source_root=None, previous_sha=None, progress=None):
    """Incrementally publish a local snapshot to Google Drive mirror `current/`.

    All temporary files are staged in `staging_root` (outside DriveFS, same volume)
    and atomically moved into `current_dir` with `os.replace`. `manifest.json` is
    always written last. Failed entries keep previous valid files in `current/` and
    are marked `published_stale: true` in the published manifest copy only.
    """
    snapshot_dir = Path(snapshot_dir).resolve()
    current_dir = Path(current_dir).resolve()
    staging_root = Path(staging_root).resolve()

    src_manifest_path = snapshot_dir / "manifest.json"
    if not src_manifest_path.is_file():
        raise FileNotFoundError(f"本地快照缺少 manifest.json：{src_manifest_path}")
    src_manifest = json.loads(src_manifest_path.read_text(encoding="utf-8"))
    published_manifest = copy.deepcopy(src_manifest)

    previous = _load_manifest_if_valid(Path(previous_snapshot) / "manifest.json") if previous_snapshot else None
    prev_manifest = previous
    mirror_manifest = current_dir / "manifest.json"
    if previous_sha and mirror_manifest.is_file() and sha256_file(mirror_manifest) == previous_sha:
        prev_manifest = _load_manifest_if_valid(mirror_manifest)
    prev_entry_map = {}
    if prev_manifest:
        for pe in prev_manifest.get("entries", []):
            if isinstance(pe, dict):
                prev_entry_map[_entry_key(pe)] = pe

    failed_outputs = set()
    preserved_files = set()
    for entry in published_manifest.get("entries", []):
        if entry.get("status") != "failed":
            continue
        entry["published_stale"] = True
        for rel in (entry.get("outputs_sha256") or {}):
            failed_outputs.add(rel)
        prev_entry = prev_entry_map.get(_entry_key(entry))
        candidates = set()
        if prev_entry:
            for rel in (prev_entry.get("outputs_sha256") or {}):
                candidates.add(rel)
            for rel in (prev_entry.get("preserved_outputs") or []):
                candidates.add(rel)
        else:
            candidates.update(_fallback_preserve_candidates(entry, current_dir))
        kept = []
        for rel in sorted(candidates):
            try:
                _safe_rel_path(rel)
                target = _ensure_within(current_dir / rel, current_dir)
                if target.is_file():
                    preserved_files.add(rel)
                    kept.append(rel)
            except ValueError:
                logging.warning("忽略越界的旧保留路径：%s", rel)
        if kept:
            entry["preserved_outputs"] = kept

    outputs_map = src_manifest.get("outputs_sha256") or {}
    desired_files = {
        rel: expected_sha
        for rel, expected_sha in outputs_map.items()
        if rel != "manifest.json" and rel not in failed_outputs and rel not in preserved_files
    }

    current_dir.mkdir(parents=True, exist_ok=True)
    staging_root.mkdir(parents=True, exist_ok=True)
    stage_dir = staging_root / f"publish-{uuid.uuid4().hex}"
    stage_dir.mkdir(parents=True)

    updated = 0
    skipped = 0
    deleted = 0
    manifest_updated = False
    try:
        # Stage A: incrementally update data files (unchanged files keep original mtime).
        total = len(desired_files) + 1
        for index, rel in enumerate(sorted(desired_files)):
            if progress and index % max(1, total // 16) == 0:
                progress("核对并写入同步目录", index, total)
            _safe_rel_path(rel)
            expected_sha = desired_files[rel]
            src_file = _ensure_within(snapshot_dir / rel, snapshot_dir)
            if not src_file.is_file():
                raise FileNotFoundError(f"本地快照缺失输出文件：{src_file}")
            dst_file = _ensure_within(current_dir / rel, current_dir)
            if dst_file.is_file() and sha256_file(dst_file) == expected_sha:
                skipped += 1
                continue
            staged_file = stage_dir / rel
            staged_file.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src_file, staged_file)
            actual_sha = sha256_file(staged_file)
            if actual_sha != expected_sha:
                raise RuntimeError(f"暂存文件校验失败 {rel}: {actual_sha} != {expected_sha}")
            dst_parent = _ensure_within(dst_file.parent, current_dir, allow_root=True)
            dst_parent.mkdir(parents=True, exist_ok=True)
            _replace_with_retry(staged_file, dst_file)
            updated += 1

        # Never sweep current/: it may also contain user files or Drive conflict copies.
        active = {rel.casefold() for rel in set(outputs_map) | preserved_files}
        for rel, old_sha in _removed_outputs(previous, src_manifest, source_root):
            _safe_rel_path(rel)
            if rel.casefold() in active or rel.casefold() == "manifest.json":
                continue
            target = _ensure_within(current_dir / rel, current_dir)
            if target != current_dir / rel or not target.is_file():
                continue
            if sha256_file(target) != old_sha:
                logging.warning("保留已修改的旧文件：%s", rel)
                continue
            _unlink_with_retry(target)
            deleted += 1

        if progress:
            progress("写入版本清单", total - 1, total)
        # Stage C: write manifest.json strictly last.
        manifest_bytes = (json.dumps(published_manifest, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        manifest_sha = hashlib.sha256(manifest_bytes).hexdigest()
        manifest_dst = _ensure_within(current_dir / "manifest.json", current_dir)
        if manifest_dst.is_file() and sha256_file(manifest_dst) == manifest_sha:
            skipped += 1
        else:
            staged_manifest = stage_dir / "manifest.json"
            staged_manifest.write_bytes(manifest_bytes)
            if sha256_file(staged_manifest) != manifest_sha:
                raise RuntimeError("暂存 manifest.json SHA-256 校验失败")
            _replace_with_retry(staged_manifest, manifest_dst)
            updated += 1
            manifest_updated = True
        if progress:
            progress("同步目录已写入", total, total)
    finally:
        shutil.rmtree(stage_dir, ignore_errors=True)

    return {
        "version": src_manifest.get("version"),
        "updated": updated,
        "skipped": skipped,
        "deleted": deleted,
        "preserved_stale_files": len(preserved_files),
        "manifest_updated": manifest_updated,
        "manifest_sha256": manifest_sha,
    }


def check_mirror_needs_repair(current_dir, expected_version, snapshot_dir=None, expected_sha=None):
    """Verify `current/` manifest version and SHA-256 of all non-failed outputs."""
    current_dir = Path(current_dir).resolve()
    cur_manifest_path = current_dir / "manifest.json"
    cur_manifest = _load_manifest_if_valid(cur_manifest_path)
    if cur_manifest is None:
        return True, "current/manifest.json 缺失或损坏"
    if expected_version and cur_manifest.get("version") != expected_version:
        return True, f"current/manifest.json 版本不一致（{cur_manifest.get('version')} != {expected_version}）"

    if expected_sha and sha256_file(cur_manifest_path) != expected_sha:
        return True, "current/manifest.json SHA-256 不一致"
    base_manifest = cur_manifest
    if snapshot_dir is not None:
        snap_manifest = _load_manifest_if_valid(Path(snapshot_dir) / "manifest.json")
        if snap_manifest is not None:
            base_manifest = snap_manifest

    failed_outputs = set()
    for entry in base_manifest.get("entries", []):
        if entry.get("status") == "failed":
            for rel in (entry.get("outputs_sha256") or {}):
                failed_outputs.add(rel)

    outputs_map = base_manifest.get("outputs_sha256") or {}
    for rel, expected_sha in sorted(outputs_map.items()):
        if rel == "manifest.json" or rel in failed_outputs:
            continue
        try:
            _safe_rel_path(rel)
            target = _ensure_within(current_dir / rel, current_dir)
        except ValueError as exc:
            return True, f"输出路径校验失败：{exc}"
        if not target.is_file():
            return True, f"缺失文件：{rel}"
        try:
            if sha256_file(target) != expected_sha:
                return True, f"哈希不一致：{rel}"
        except OSError as exc:
            return True, f"读取失败 {rel}：{exc}"
    return False, ""


def publish_handoff_to_mirror(source_handoff, publish_dir, staging_root):
    """Atomically sync handoff markdown document to the mirror root via same-volume staging."""
    source_handoff = Path(source_handoff).resolve()
    publish_dir = Path(publish_dir).resolve()
    staging_root = Path(staging_root).resolve()
    if not source_handoff.is_file():
        raise FileNotFoundError(f"交接文档不存在：{source_handoff}")
    publish_dir.mkdir(parents=True, exist_ok=True)
    dst = _ensure_within(publish_dir / "交接文档.md", publish_dir)
    src_sha = sha256_file(source_handoff)
    if dst.is_file() and sha256_file(dst) == src_sha:
        return {"updated": 0, "skipped": 1, "sha256": src_sha}
    staging_root.mkdir(parents=True, exist_ok=True)
    stage_dir = staging_root / f"publish-{uuid.uuid4().hex}"
    stage_dir.mkdir(parents=True)
    try:
        staged = stage_dir / "交接文档.md"
        shutil.copy2(source_handoff, staged)
        if sha256_file(staged) != src_sha:
            raise RuntimeError("交接文档暂存 SHA-256 校验失败")
        _replace_with_retry(staged, dst)
        return {"updated": 1, "skipped": 0, "sha256": src_sha}
    finally:
        shutil.rmtree(stage_dir, ignore_errors=True)


def is_drive_fs_running():
    """Detect whether GoogleDriveFS.exe is running via Win32 process snapshot."""
    try:
        return bool(list_running_pids("GoogleDriveFS.exe"))
    except Exception as exc:
        logging.warning("检测 GoogleDriveFS.exe 进程失败：%s", exc)
        return False


def classify_manifest_for_notification(manifest):
    """Classify a manifest into ('ok' | 'warning' | 'error', detail_text)."""
    entries = manifest.get("entries", []) if isinstance(manifest, dict) else []
    error_items = []
    known_limit_items = []
    abnormal_statuses = {"failed", "awaiting_export", "awaiting_drc", "unverified", "stale", "missing"}
    for entry in entries:
        st = entry.get("status")
        label = f"{entry.get('module', '?')}/{entry.get('design') or entry.get('source') or '?'}"
        if st in abnormal_statuses:
            error_items.append(f"{label}({st})")
        elif st == "partial":
            if entry.get("explicit_fields_verified"):
                known_limit_items.append(label)
            else:
                error_items.append(f"{label}(partial)")
        elif st == "not_implemented":
            known_limit_items.append(f"{label}(not_implemented)")
    if error_items:
        preview = "、".join(error_items[:3])
        if len(error_items) > 3:
            preview += f" 等 {len(error_items)} 项"
        return "error", preview
    known_limits = manifest.get("known_limitations") or []
    if known_limit_items or known_limits:
        if known_limits:
            return "warning", str(known_limits[0])
        return "warning", f"存在 {len(known_limit_items)} 项已知功能限制"
    return "ok", ""


def _build_toast_xml(title, body, silent=True):
    title_esc = xml_escape(str(title))
    lines = [line for line in str(body).splitlines() if line.strip()][:4]
    text_nodes = f'<text>{title_esc}</text>' + "".join(
        f'<text>{xml_escape(line)}</text>' for line in lines
    )
    audio = '<audio silent="true"/>' if silent else '<audio src="ms-winsoundevent:Notification.Default"/>'
    return (
        '<toast>'
        '<visual>'
        '<binding template="ToastGeneric">'
        f'{text_nodes}'
        '</binding>'
        '</visual>'
        f'{audio}'
        '</toast>'
    )


def notify_windows(title, body, silent=True, wait=False):
    """Send a non-focus-stealing WinRT Toast notification via hidden PowerShell."""
    try:
        xml_payload = _build_toast_xml(title, body, silent=silent)
        env = dict(os.environ)
        env["CADENCE_TOAST_XML"] = xml_payload
        env["CADENCE_TOAST_APPID"] = TOAST_APP_ID
        startup = subprocess.STARTUPINFO()
        startup.dwFlags = subprocess.STARTF_USESHOWWINDOW
        startup.wShowWindow = subprocess.SW_HIDE
        cmd = ["powershell.exe", "-NoProfile", "-NonInteractive", "-WindowStyle", "Hidden", "-Command", TOAST_PS_SCRIPT]
        if wait:
            r = subprocess.run(
                cmd, env=env, shell=False, capture_output=True, text=True, errors="replace",
                timeout=15, startupinfo=startup, creationflags=subprocess.CREATE_NO_WINDOW,
            )
            if r.returncode != 0:
                logging.warning("Windows Toast 通知返回非零：%s stderr=%r", r.returncode, r.stderr[:400])
            return r.returncode == 0
        subprocess.Popen(
            cmd, env=env, shell=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            stdin=subprocess.DEVNULL, startupinfo=startup, creationflags=subprocess.CREATE_NO_WINDOW,
        )
        return True
    except Exception as exc:
        logging.warning("发送 Windows Toast 通知失败（不影响主流程）：%s", exc)
        return False
