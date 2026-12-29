"""Versioned Capture and PCB Editor review exports for Cadence AI Bridge."""

import csv
import datetime
import hashlib
import json
import logging
import math
import os
from pathlib import Path
import re
import shutil
import tempfile
import xml.etree.ElementTree as ET

from allegro_job import (
    check_license_error,
    detect_user_allegro_editing,
    export_allegro,
    isolated_cadence_env,
)
from capture_job import export_capture, tcl_path


SCRIPTS = Path(__file__).resolve().parent
SKIP_DIR = re.compile(r"^(?:[_.].*|backups?|temp|tmp|autosave|archive|old)$", re.I)
SKIP_STEM = re.compile(r"(?:^|[_. -])(?:backup|bak|autosave|recovery|temp|tmp)(?:$|[_. -])|~$", re.I)
_OPJ_NOISE_KEYS = {
    "globalstate",
    "partmruselector",
    "mpssessionname",
    "lastusedlibrarybrowsedirectory",
    "docked",
    "docking_position",
}
_OPJ_SW_DATE_RE = re.compile(r"-\[\d{1,2}/\d{1,2}/\d{2,4}\]")


def _parse_opj_sexp(text):
    """Parse an OrCAD OPJ S-expression into nested lists and (is_quoted, value) tokens."""
    n = len(text)
    i = 0
    stack = [[]]
    while i < n:
        ch = text[i]
        if ch.isspace():
            i += 1
        elif ch == "(":
            node = []
            stack[-1].append(node)
            stack.append(node)
            i += 1
        elif ch == ")":
            if len(stack) <= 1:
                raise ValueError(f"Unmatched ')' at offset {i}")
            stack.pop()
            i += 1
        elif ch == '"':
            j = i + 1
            while j < n and text[j] != '"':
                j += 1
            if j >= n:
                raise ValueError(f"Unterminated string starting at offset {i}")
            stack[-1].append(("str", text[i + 1:j]))
            i = j + 1
        else:
            j = i
            while j < n and not text[j].isspace() and text[j] not in '()"':
                j += 1
            stack[-1].append(("sym", text[i:j]))
            i = j
    if len(stack) != 1:
        raise ValueError(f"Unclosed '(' count={len(stack) - 1}")
    return stack[0]


def _filter_opj_node(nodes):
    cleaned = []
    for item in nodes:
        if isinstance(item, list):
            if item and isinstance(item[0], tuple) and item[0][0] == "sym":
                head = item[0][1].casefold()
                if head in _OPJ_NOISE_KEYS:
                    continue
                if head == "softwareversion" and len(item) >= 2 and isinstance(item[1], tuple) and item[1][0] == "str":
                    val = _OPJ_SW_DATE_RE.sub("", item[1][1])
                    cleaned.append([item[0], ("str", val), *_filter_opj_node(item[2:])])
                    continue
            cleaned.append(_filter_opj_node(item))
        else:
            cleaned.append(item)
    return cleaned


def opj_config_digest(path):
    """Return SHA-256 of OPJ functional config with UI/MRU/session noise stripped."""
    p = Path(path)
    raw = p.read_bytes()
    try:
        text = raw.decode("latin-1")
        parsed = _parse_opj_sexp(text)
        filtered = _filter_opj_node(parsed)
        canonical = json.dumps(filtered, ensure_ascii=True, separators=(",", ":")).encode("ascii")
        return hashlib.sha256(canonical).hexdigest()
    except Exception as exc:
        logging.warning("OPJ S-expression 清洗回退至原文哈希（%s）：%s", p.name, exc)
        return hashlib.sha256(raw).hexdigest()
STATUS = {
    "success": "已验证", "partial": "部分完成", "not_applicable": "不适用",
    "missing": "缺失", "no_source": "无源文件", "stale": "已过期",
    "unverified": "来源未验证", "failed": "失败", "not_implemented": "尚未实现",
    "awaiting_export": "待在 Cadence 内导出", "awaiting_drc": "待运行",
    "unconfigured": "待指定设计身份", "deferred": "编辑中暂缓",
}


def now():
    return datetime.datetime.now().astimezone().isoformat(timespec="seconds")


def file_time(path):
    return datetime.datetime.fromtimestamp(path.stat().st_mtime).astimezone().isoformat(timespec="microseconds")


def output_hashes(folder, root, digest):
    return {p.relative_to(root).as_posix(): digest(p)
            for p in sorted(folder.rglob("*")) if p.is_file()}


def write_summary(path, project, manifest):
    lines = [f"# {project} 审查快照 {manifest['version']}", "",
             f"发布状态：{STATUS[manifest['status']]}", ""]
    for module in ("SCH", "PCB", "LIB"):
        lines += [f"## {module}", ""]
        for entry in (e for e in manifest["entries"] if e["module"] == module):
            title = entry.get("design") or module
            label = STATUS.get(entry["status"], entry["status"])
            lines.append(f"- **{title} / {entry['file_type']} · {label}**"
                         f" · `{entry.get('source_path') or '—'}`")
            lines.extend(f"  - {detail}" for detail in entry.get("notes", []) +
                         entry.get("missing_fields", []))
            if entry.get("error"):
                lines.append(f"  - {entry['error']}")
            for output in entry["outputs_sha256"]:
                if (Path(output).suffix.lower() in {".pdf", ".csv", ".drc", ".md"}
                        or Path(output).name in {"board-constraints.json", "footprint.json"}):
                    lines.append(f"  - [{Path(output).name}]({output})")
        lines.append("")
    path.write_text("\n".join(lines), encoding="utf-8")


def csv_file(path, rows, fields):
    with path.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)


def check_pdf(path, page_count):
    import pymupdf as fitz

    with fitz.open(path) as pdf:
        if not pdf.is_pdf or pdf.needs_pass or pdf.is_repaired or len(pdf) != page_count:
            raise ValueError(f"PDF 页数或完整性检查失败，预期 {page_count} 页，实际 {len(pdf)} 页")
        for i, page in enumerate(pdf, 1):
            if not page.get_drawings() and not page.get_text().strip():
                pix = page.get_pixmap(matrix=fitz.Matrix(0.25, 0.25), colorspace=fitz.csGRAY)
                if min(pix.samples) > 248:
                    raise ValueError(f"PDF 第 {i} 页没有可见内容")


def copy_schematic_pdf(src, dest):
    import pymupdf as fitz

    # Capture may include Acrobat actions for interactive schematic objects.
    with fitz.open(src) as original, fitz.open() as review_pdf:
        review_pdf.insert_pdf(original, links=False, annots=False, widgets=False)
        review_pdf.save(dest, garbage=4, deflate=True)


class Project:
    progress = staticmethod(lambda *args: None)

    def __init__(self, cfg, automation, digest, invoke, write_json):
        self.cfg = cfg
        self.options = cfg["review"]
        self.root = Path(cfg["source_lib"]).parent
        self.auto = automation
        self.inbox = automation / "inbox" / cfg["project"]
        self.digest = digest
        self.invoke = invoke
        self.write_json = write_json
        self.bin = Path(cfg["cadence_exe"]).parent
        self.timeout = cfg["timeout_seconds"]
        self.capture = dict(self.options.get("capture", {}))
        # Exclude hidden_desktop from cache identity so flipping the rollback switch never forces re-export.
        self.capture_cache_cfg = {k: v for k, v in self.capture.items() if k != "hidden_desktop"}

    def files(self, sub, suffixes):
        return sorted(
            p for p in (self.root / sub).rglob("*")
            if p.suffix.lower() in suffixes and p.is_file()
            and not any(SKIP_DIR.match(part) for part in p.relative_to(self.root / sub).parts[:-1])
            and not SKIP_STEM.search(p.stem)
            and p.resolve().is_relative_to(self.root.resolve())
        )

    def item(self, module, kind, path, design=None, key=None, settings=None, extra=(), hash_overrides=None):
        rel = path.relative_to(self.root).as_posix() if path else None
        entry = {
            "module": module, "design": design, "file_type": kind, "source_path": rel,
            "source_sha256": self.digest(path) if path else None,
            "source_saved_at": file_time(path) if path else None,
        }
        overrides = hash_overrides or {}
        deps = {
            p.relative_to(self.root).as_posix(): overrides.get(p, self.digest(p))
            for p in extra if p.is_file()
        }
        inputs = {k: v for k, v in entry.items() if k != "source_saved_at"}
        inputs.update(revision=self.options["revision"], cadence=self.cfg["cadence_version"],
                      settings=settings or {}, dependencies=deps, discovery_status=key)
        return {"entry": entry, "inputs": inputs, "path": path, "key": key}

    def scan(self):
        items = []
        for module, suffix, folders in (("SCH", ".dsn", ["SCH"]), ("PCB", ".brd", ["PCB", "SCH"])):
            configured = self.options.get(module, {})
            by_source = {v["source"].casefold(): (k, v) for k, v in configured.items()}
            expected = set(by_source)
            paths = sorted(set(p for folder in folders for p in self.files(folder, {suffix})
                               if folder == module or p.relative_to(self.root).as_posix().casefold() in expected))
            if not paths and not expected:
                items.append(self.item(module, "source", None, key="no_source"))
            for path in paths:
                rel = path.relative_to(self.root).as_posix().casefold()
                identity = by_source.get(rel)
                expected.discard(rel)
                if identity is None and (configured or len(paths) > 1):
                    items.append(self.item(module, suffix[1:], path, key="unconfigured"))
                    continue
                design, settings = identity or (path.stem, {})
                if not re.fullmatch(r"[\w.-]+", design) or design in {".", ".."}:
                    raise ValueError(f"无效设计标识 {design!r}")
                if module == "SCH":
                    opj = next((p for p in self.files("SCH", {".opj"})
                                if p.parent == path.parent and p.stem.casefold() == path.stem.casefold()), None)
                    libs = self.files("LIB", {".olb"})
                    report = next((p for p in path.parent.iterdir()
                                   if p.name.casefold() == (path.stem + ".drc").casefold()), None)
                    opj_overrides = {opj: opj_config_digest(opj)} if opj else {}
                    for kind in ("schematic_pdf", "drc", "pcb_netlist"):
                        if kind == "drc":
                            dependencies = ([opj] if opj else []) + libs + ([report] if report else [])
                            overrides = opj_overrides
                        else:
                            # schematic_pdf and pcb_netlist depend on DSN + OLB only (OPJ UI changes ignored).
                            dependencies = libs
                            overrides = None
                        item = self.item(module, kind, path, design, settings=settings,
                                         extra=dependencies, hash_overrides=overrides)
                        item["opj"] = opj
                        item["report"] = report
                        if kind != "pcb_netlist":
                            item["inputs"]["capture"] = dict(self.capture_cache_cfg)
                            self.scan_receipt(item)
                        items.append(item)
                else:
                    deps = self.files("LIB", {".pad", ".psm", ".dra"})
                    item = self.item(module, "board", path, design, settings=settings, extra=deps)
                    self.scan_receipt(item)
                    items.append(item)
            for rel in sorted(expected):
                design, settings = by_source[rel]
                items.append(self.item(module, "source", None, design, "no_source", settings))
        return items

    def request_dir(self, item):
        e = item["entry"]
        version = e["source_sha256"][:20] + "-r" + str(self.options["revision"])
        if e["module"] == "SCH":
            deps = {k: v for k, v in item["inputs"]["dependencies"].items()
                    if Path(k).suffix.lower() != ".drc"}
            recipe = {"dependencies": deps, "capture": self.capture_cache_cfg}
            version += "-" + hashlib.sha256(json.dumps(recipe, sort_keys=True).encode()).hexdigest()[:10]
        return self.inbox / e["module"] / e["design"] / version

    def scan_receipt(self, item):
        folder = self.request_dir(item)
        kind = item["entry"]["file_type"]
        names = {
            "schematic_pdf": ("schematic.pdf", "pages.tsv", "pdf-complete.txt", "capture-input.dsn"),
            "drc": ("schematic.drc", "drc-complete.txt", "capture-input.dsn"),
            "board": ("layout-top.pdf",),
        }[kind]
        files = [folder / name for name in names]
        item["inputs"]["incoming"] = {
            p.relative_to(folder).as_posix(): self.digest(p) for p in files if p.is_file()
        }

    def copy_source(self, item, dest, include_opj=False):
        rel = item["entry"]["source_path"]
        inputs = {rel: item["entry"]["source_sha256"], **item["inputs"]["dependencies"]}
        for name, sha in inputs.items():
            source = self.root / name
            if source.suffix.lower() in (".drc", ".opj"):
                continue
            target = dest / name
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, target)
            if self.digest(target) != sha:
                raise ValueError(f"复制期间源文件发生变化：{name}")
        if include_opj and item.get("opj") and Path(item["opj"]).is_file():
            opj_src = Path(item["opj"])
            opj_rel = opj_src.relative_to(self.root).as_posix()
            opj_raw_sha = self.digest(opj_src)
            opj_dst = dest / opj_rel
            opj_dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(opj_src, opj_dst)
            if self.digest(opj_dst) != opj_raw_sha:
                raise ValueError(f"复制期间 OPJ 源文件发生变化：{opj_rel}")
            dep_digest = item["inputs"]["dependencies"].get(opj_rel)
            if dep_digest and opj_config_digest(opj_dst) != dep_digest:
                raise ValueError(f"复制期间 OPJ 有效配置发生变化：{opj_rel}")
            text = opj_dst.read_bytes().decode("latin-1")
            for root in (str(self.root), self.root.as_posix()):
                text = re.sub(re.escape(root), lambda _: str(dest), text, flags=re.I)
            # Capture persists absolute report/session paths in OPJ files.
            text = re.sub(r'(?im)^\s*\("?DRC_Report_File"?\s+"[^"]*"\)', "", text)
            opj_dst.write_bytes(text.encode("latin-1"))
        return dest / rel

    def prepare(self, item):
        folder = self.request_dir(item)
        entry = item["entry"]
        request = folder / "request.json"
        staged_project = folder / "project"
        if not request.exists():
            folder.mkdir(parents=True, exist_ok=True)
            source = self.copy_source(item, staged_project, include_opj=True)
            self.write_json(request, dict(entry, prepared_at=now(), staged_source=str(source)))
        if entry["module"] == "SCH":
            self.prepare_manual(item, folder, staged_project)
        return folder

    def prepare_manual(self, item, folder, staged_project):
        dsn = staged_project / item["entry"]["source_path"]
        opj = staged_project / item["opj"].relative_to(self.root) if item["opj"] else dsn
        prefix = (f"set review_folder {tcl_path(folder)}\n"
                  f"set review_design {tcl_path(dsn)}\n"
                  f"set review_project {tcl_path(opj)}\n")
        manual = f"source -encoding utf-8 {tcl_path(SCRIPTS / 'capture_manual.tcl')}\n"
        for kind, launcher_name in (("schematic_pdf", "export-current.tcl"), ("drc", "drc-current.tcl")):
            script = folder / f"{kind}.tcl"
            content = prefix + manual + self.capture_script(kind, "$review_folder", "$design", "$project", False)
            if not script.exists() or script.read_text(encoding="utf-8") != content:
                pending = script.with_suffix(".tmp")
                pending.write_text(content, encoding="utf-8")
                os.replace(pending, script)
            launcher = folder.parent / launcher_name
            content = f"source -encoding utf-8 {tcl_path(script)}\n"
            if not launcher.exists() or launcher.read_text(encoding="utf-8") != content:
                pending = launcher.with_suffix(".tmp")
                pending.write_text(content, encoding="utf-8")
                os.replace(pending, launcher)

    def capture_script(self, kind, folder, dsn, opj, automatic):
        script = f"source -encoding utf-8 {tcl_path(SCRIPTS / 'capture_review.tcl')}\n"
        args = f"{folder} {dsn} {opj}"
        if kind == "schematic_pdf":
            gs = tcl_path(self.auto / self.options["ghostscript"])
            printer = "{" + self.options["capture_postscript_printer"] + "}"
            return script + f"siReviewPdf {args} {gs} {printer}\n"
        script += f"source -encoding utf-8 {tcl_path(SCRIPTS / 'capture_drc.tcl')}\n"
        return script + f"siReviewDrc {args} {int(automatic)}\n"

    def capture_script_merged(self, folder, dsn, opj):
        gs = tcl_path(self.auto / self.options["ghostscript"])
        printer = "{" + self.options["capture_postscript_printer"] + "}"
        return (
            f"source -encoding utf-8 {tcl_path(SCRIPTS / 'capture_review.tcl')}\n"
            f"source -encoding utf-8 {tcl_path(SCRIPTS / 'capture_drc.tcl')}\n"
            f"set _siPdfErr [catch {{siReviewPdf {folder} {dsn} {opj} {gs} {printer}}} _siPdfMsg]\n"
            f"set _siOut [open [file join {folder} pdf-status.txt] w]\n"
            f"fconfigure $_siOut -encoding utf-8\n"
            f"puts $_siOut $_siPdfErr\n"
            f"puts $_siOut $_siPdfMsg\n"
            f"close $_siOut\n"
            f"set _siDrcErr [catch {{siReviewDrc {folder} {dsn} {opj} 1}} _siDrcMsg]\n"
            f"set _siOut [open [file join {folder} drc-status.txt] w]\n"
            f"fconfigure $_siOut -encoding utf-8\n"
            f"puts $_siOut $_siDrcErr\n"
            f"puts $_siOut $_siDrcMsg\n"
            f"close $_siOut\n"
            f"if {{$_siPdfErr != 0 || $_siDrcErr != 0}} {{\n"
            f"    error \"pdfErr=$_siPdfErr ($_siPdfMsg) | drcErr=$_siDrcErr ($_siDrcMsg)\"\n"
            f"}}\n"
        )

    def capture_artifact(self, item, work, kind):
        folder = work / "capture"
        folder.mkdir()
        staged_project = folder / "project"
        dsn = self.copy_source(item, staged_project, include_opj=True)
        opj = staged_project / item["opj"].relative_to(self.root) if item["opj"] else dsn
        shutil.copy2(dsn, folder / "capture-input.dsn")
        script = self.capture_script(kind, tcl_path(folder), tcl_path(dsn), tcl_path(opj), True)
        export_capture(self.bin / "Capture.exe", folder, script, self.capture["timeout_seconds"],
                       Path(self.capture["profile_ini"]),
                       hidden_desktop=bool(self.capture.get("hidden_desktop", False)))
        return folder

    def capture_artifact_merged(self, pdf_item, drc_item, work):
        folder = work / "capture"
        folder.mkdir()
        staged_project = folder / "project"
        # Use drc_item when copying so OPJ effective config hash is also validated.
        dsn = self.copy_source(drc_item, staged_project, include_opj=True)
        opj = staged_project / drc_item["opj"].relative_to(self.root) if drc_item["opj"] else dsn
        shutil.copy2(dsn, folder / "capture-input.dsn")
        script = self.capture_script_merged(tcl_path(folder), tcl_path(dsn), tcl_path(opj))
        merged_timeout = max(int(self.capture["timeout_seconds"]), int(self.capture["timeout_seconds"] * 1.5))
        export_capture(self.bin / "Capture.exe", folder, script, merged_timeout,
                       Path(self.capture["profile_ini"]),
                       hidden_desktop=bool(self.capture.get("hidden_desktop", False)),
                       allow_script_error=True)
        return folder

    def _read_merged_task_error(self, folder, prefix):
        status_file = folder / f"{prefix}-status.txt"
        if not status_file.is_file():
            return f"合并会话未产生 {prefix}-status.txt"
        lines = status_file.read_text(encoding="utf-8", errors="replace").splitlines()
        if not lines or lines[0].strip() != "0":
            return " ".join(lines[1:]).strip() or f"合并会话 {prefix} 执行失败"
        return None

    def export(self, items, snapshot, old, old_entries, force, backoff=None, backoff_schedule=(60, 300, 900, 1800)):
        previous = {(e.get("module"), e.get("design"), e.get("file_type"), e.get("source_path")): e
                    for e in old_entries}
        backoff = backoff if backoff is not None else {}
        now_ts = datetime.datetime.now().timestamp()

        def is_reusable(item, key, bkey):
            cached = previous.get(key, {})
            hashes = cached.get("outputs_sha256", {})
            reusable_status = cached.get("status") in {"success", "not_applicable", "awaiting_export", "awaiting_drc"}
            return (not force and old and reusable_status and bkey not in backoff
                    and cached.get("inputs") == item["inputs"]
                    and all((old / p).is_file() and self.digest(old / p) == h for p, h in hashes.items()))

        def is_in_backoff(item, bkey):
            binfo = backoff.get(bkey)
            return bool(not force and binfo and binfo.get("source_sha256") == item["entry"]["source_sha256"]
                        and now_ts < float(binfo.get("next_retry_ts", 0)))

        # Identify SCH designs eligible for a single merged Capture session (PDF + DRC).
        sch_by_design = {}
        for item in items:
            e = item["entry"]
            if item["key"] or e["module"] != "SCH" or e["file_type"] not in {"schematic_pdf", "drc"}:
                continue
            sch_by_design.setdefault((e["design"], e["source_path"]), {})[e["file_type"]] = item

        merged_results = {}
        merged_temp_dirs = []
        try:
            if self.capture.get("automatic_pdf") and self.capture.get("automatic_drc"):
                for design_key, pair in sch_by_design.items():
                    if set(pair) != {"schematic_pdf", "drc"}:
                        continue
                    pdf_item, drc_item = pair["schematic_pdf"], pair["drc"]
                    pdf_k = ("SCH", design_key[0], "schematic_pdf", design_key[1])
                    drc_k = ("SCH", design_key[0], "drc", design_key[1])
                    pdf_bk = "|".join(str(x or "") for x in pdf_k)
                    drc_bk = "|".join(str(x or "") for x in drc_k)
                    if (is_reusable(pdf_item, pdf_k, pdf_bk) or is_reusable(drc_item, drc_k, drc_bk)
                            or is_in_backoff(pdf_item, pdf_bk) or is_in_backoff(drc_item, drc_bk)):
                        continue
                    if ((self.request_dir(pdf_item) / "schematic.pdf").is_file()
                            or (self.request_dir(drc_item) / "schematic.drc").is_file()):
                        continue
                    self.prepare(pdf_item)
                    self.prepare(drc_item)
                    tmp_ctx = tempfile.TemporaryDirectory(dir=self.auto / "staging", prefix="review-merged-",
                                                          ignore_cleanup_errors=True)
                    tmp_path = Path(tmp_ctx.__enter__())
                    merged_temp_dirs.append(tmp_ctx)
                    try:
                        self.progress("Capture · 导出原理图 PDF 并运行 DRC")
                        folder = self.capture_artifact_merged(pdf_item, drc_item, tmp_path)
                        merged_results[design_key] = (folder, None)
                    except Exception as exc:
                        logging.exception("Capture 合并会话失败 %s", design_key[0])
                        merged_results[design_key] = (None, str(exc))

            entries = []
            for item in items:
                entry = dict(item["entry"], inputs=item["inputs"], outputs_sha256={}, export_time=None)
                module, design, kind = entry["module"], entry["design"], entry["file_type"]
                if item["key"]:
                    entry.update(status=item["key"], notes=[str(item["inputs"]["settings"].get("source", ""))])
                    entries.append(entry)
                    continue
                key = (module, design, kind, entry["source_path"])
                bkey = "|".join(str(x or "") for x in key)
                cached = previous.get(key, {})
                hashes = cached.get("outputs_sha256", {})
                if is_reusable(item, key, bkey):
                    for rel in hashes:
                        dest = snapshot / rel
                        dest.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copy2(old / rel, dest)
                    backoff.pop(bkey, None)
                    entries.append(dict(cached, reused=True))
                    continue
                binfo = backoff.get(bkey)
                if is_in_backoff(item, bkey):
                    retry_str = datetime.datetime.fromtimestamp(binfo["next_retry_ts"]).astimezone().isoformat(timespec="seconds")
                    logging.warning("跳过退避中的导出项 %s（连续失败 %s 次，下次重试 %s）：%s",
                                    bkey, binfo.get("consecutive_failures"), retry_str, binfo.get("last_error"))
                    entry.update(
                        status="failed",
                        notes=[f"异常退避中（连续失败 {binfo.get('consecutive_failures', 1)} 次，下次重试 {retry_str}）。上次错误：{binfo.get('last_error', '')}"],
                        export_time=now(),
                        reused=False,
                        outputs_sha256={},
                    )
                    entries.append(entry)
                    continue
                self.progress({"board": "解析 PCB · IPC-2581", "schematic_pdf": "处理原理图 PDF",
                               "drc": "处理设计规则检查报告", "pcb_netlist": "解析原理图网表"}.get(kind, "处理工程数据"))
                out = snapshot / module / design
                out.mkdir(parents=True, exist_ok=True)
                with tempfile.TemporaryDirectory(dir=self.auto / "staging", prefix="review-",
                                                 ignore_cleanup_errors=True) as temp:
                    result = Path(temp) / "output"
                    result.mkdir()
                    try:
                        design_key = (design, entry["source_path"])
                        if module == "SCH" and kind in {"schematic_pdf", "drc"} and design_key in merged_results:
                            m_folder, m_err = merged_results[design_key]
                            if kind == "schematic_pdf":
                                status, details = self.schematic_pdf(item, Path(temp), result,
                                                                     merged_folder=m_folder, merged_error=m_err)
                            else:
                                status, details = self.drc(item, Path(temp), result,
                                                           merged_folder=m_folder, merged_error=m_err)
                        else:
                            status, details = getattr(self, kind)(item, Path(temp), result)
                    except Exception as error:
                        logging.exception("审查导出失败 %s %s", entry["source_path"], kind)
                        status, details = "failed", [str(error)]
                        shutil.rmtree(result)
                        result.mkdir()
                    if (kind == "schematic_pdf" and status == "awaiting_export"
                            and cached.get("source_sha256") != entry["source_sha256"]
                            and cached.get("status") in {"success", "stale"}):
                        status = "stale"
                        details.insert(0, "DSN 已保存新版本，等待从新工作副本导出。")
                    auto_err = (kind in {"schematic_pdf", "drc"}
                                and status in {"awaiting_export", "awaiting_drc"}
                                and any(any(tok in d.casefold() for tok in (
                                    "弹窗", "许可证", "超时", "失败", "退出", "异常",
                                    "timeout", "error", "failed", "custom drc", "unavailable", "missing", "require interactive"))
                                        for d in details))
                    if status in {"failed", "partial"} or auto_err:
                        prev_fail = binfo.get("consecutive_failures", 0) if (binfo and binfo.get("source_sha256") == entry["source_sha256"]) else 0
                        fail_count = prev_fail + 1
                        delay = backoff_schedule[min(fail_count - 1, len(backoff_schedule) - 1)]
                        backoff[bkey] = {
                            "source_sha256": entry["source_sha256"],
                            "consecutive_failures": fail_count,
                            "next_retry_ts": now_ts + delay,
                            "last_error": "; ".join(details)[:500],
                        }
                    elif status in {"success", "not_applicable"}:
                        backoff.pop(bkey, None)
                    hashes = output_hashes(result, result, self.digest)
                    for rel in hashes:
                        dest = out / rel
                        dest.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copy2(result / rel, dest)
                    export_time = now()
                    if status == "success" and kind in {"schematic_pdf", "drc"}:
                        filename = "schematic.pdf" if kind == "schematic_pdf" else "schematic.drc"
                        export_time = file_time(out / filename)
                    entry.update(status=status, notes=details, export_time=export_time, reused=False,
                                 outputs_sha256={(out / p).relative_to(snapshot).as_posix(): h
                                                 for p, h in hashes.items()})
                    entries.append(entry)
            return entries
        finally:
            for ctx in merged_temp_dirs:
                ctx.__exit__(None, None, None)

    def schematic_pdf(self, item, work, out, merged_folder=None, merged_error=None):
        folder = self.prepare(item)
        error = []
        if merged_folder is not None or merged_error is not None:
            try:
                if merged_error is not None:
                    raise RuntimeError(merged_error)
                task_err = self._read_merged_task_error(merged_folder, "pdf")
                if task_err:
                    raise RuntimeError(task_err)
                pages, pdf = self.accept_pdf(item, merged_folder, out)
                return "success", self.pdf_notes(item, pages, pdf, "后台 Capture（合并会话）")
            except Exception as exc:
                logging.exception("原理图后台合并会话 PDF 未完成")
                shutil.rmtree(out)
                out.mkdir()
                error.append(str(exc))
        elif self.capture.get("automatic_pdf"):
            try:
                automatic = self.capture_artifact(item, work, "schematic_pdf")
                pages, pdf = self.accept_pdf(item, automatic, out)
                return "success", self.pdf_notes(item, pages, pdf, "后台 Capture")
            except Exception as exc:
                logging.exception("原理图后台 PDF 未完成")
                shutil.rmtree(out)
                out.mkdir()
                error.append(str(exc))
        launcher = folder.parent / "export-current.tcl"
        if not (folder / "schematic.pdf").is_file():
            return "awaiting_export", error + [
                f"在 Capture 命令窗口执行 source {{{launcher.as_posix()}}}"]
        try:
            pages, pdf = self.accept_pdf(item, folder, out)
        except ValueError as exc:
            return "unverified", error + [str(exc)]
        return "success", error + self.pdf_notes(item, pages, pdf, "Capture 手动入口")

    def accept_pdf(self, item, folder, out):
        pdf = folder / "schematic.pdf"
        pages = folder / "pages.tsv"
        done = folder / "pdf-complete.txt"
        source = folder / "capture-input.dsn"
        if (not pdf.is_file() or not pages.is_file() or not done.is_file() or not source.is_file()
                or self.digest(source) != item["entry"]["source_sha256"]
                or done.stat().st_mtime_ns < pdf.stat().st_mtime_ns
                or not done.read_text(encoding="utf-8").startswith("Capture CapPdfPrint\n")):
            raise ValueError("缺少 Capture 整图 PDF、页清单或工作副本版本证明。")
        page_names = pages.read_text(encoding="utf-8").splitlines()
        if not page_names or len(set(page_names)) != len(page_names):
            raise ValueError("Capture 页清单为空或含重复页")
        check_pdf(pdf, len(page_names))
        with tempfile.TemporaryDirectory(dir=out) as temp:
            verified = Path(temp) / "schematic.pdf"
            copy_schematic_pdf(pdf, verified)
            check_pdf(verified, len(page_names))
            shutil.copystat(pdf, verified)
            os.replace(verified, out / "schematic.pdf")
        shutil.copy2(pages, out / "schematic-pages.tsv")
        return len(page_names), pdf

    def pdf_notes(self, item, pages, pdf, method):
        return [f"{method} 原生矢量 PDF，共 {pages} 页",
                f"导出时间 {file_time(pdf)}。源保存时间 {item['entry']['source_saved_at']}"]

    def drc(self, item, work, out, merged_folder=None, merged_error=None):
        folder = self.prepare(item)
        error = []
        if merged_folder is not None or merged_error is not None:
            try:
                if merged_error is not None:
                    raise RuntimeError(merged_error)
                task_err = self._read_merged_task_error(merged_folder, "drc")
                if task_err:
                    raise RuntimeError(task_err)
                notes = self.accept_drc(item, merged_folder, out)
                return "success", ["后台合并会话回放整份设计 DRC"] + notes
            except Exception as exc:
                logging.exception("原理图后台合并会话 DRC 未完成")
                error.append(str(exc))
        elif self.capture.get("automatic_drc"):
            try:
                automatic = self.capture_artifact(item, work, "drc")
                notes = self.accept_drc(item, automatic, out)
                return "success", ["后台回放整份设计 DRC"] + notes
            except Exception as exc:
                logging.exception("原理图后台 DRC 未完成")
                error.append(str(exc))
        if (folder / "schematic.drc").is_file():
            try:
                return "success", error + self.accept_drc(item, folder, out)
            except ValueError as exc:
                error.append(str(exc))
        report = item["report"]
        if report and report.is_file() and report.stat().st_size:
            shutil.copy2(report, out / "source-unverified.drc")
            error.append(f"另附源目录报告（{file_time(report)}），缺少本次保存的哈希关联。")
        launcher = folder.parent / "drc-current.tcl"
        return "awaiting_drc", error + [
            f"在 Capture 命令窗口执行 source {{{launcher.as_posix()}}}，运行整份设计检查。"]

    def accept_drc(self, item, folder, out):
        staged = folder / "capture-input.dsn"
        staged_report = folder / "schematic.drc"
        receipt = folder / "drc-complete.txt"
        if (not staged_report.is_file() or not staged.is_file() or not receipt.is_file()
                or receipt.stat().st_mtime_ns < staged_report.stat().st_mtime_ns
                or not receipt.read_text(encoding="utf-8").startswith("Capture PCB Design Rules Check\n")
                or self.digest(staged) != item["entry"]["source_sha256"]
                or not re.search(r"Checking Entire Design:\s*" + re.escape(item["path"].stem) + r"\s*$",
                                 staged_report.read_text(errors="replace"), re.I | re.M)):
            raise ValueError("缺少当前 DSN 哈希对应的整份设计 DRC 回执。")
        rules = folder / "drc-rules.json"
        if rules.is_file():
            options = json.loads(rules.read_text(encoding="utf-8"))
            options["ReportFileName"] = "schematic.drc"
            self.write_json(out / "drc-rules.json", options)
        shutil.copy2(staged_report, out / "schematic.drc")
        return [f"Capture 完整设计检查，工作副本哈希已核对，报告时间 {file_time(staged_report)}"]

    def pcb_netlist(self, item, work, out):
        dsn = self.copy_source(item, work)
        raw = work / "netlist"
        raw.mkdir()
        env, _ = isolated_cadence_env(work, staged_lib=work / "LIB")
        args = [str(self.bin / "pstswp.exe"), "-pst", "-d", dsn.name, "-n", str(raw),
                "-c", str(self.bin.parent / "capture" / "allegro.cfg"), "-v", "1", "-j", "PCB Footprint"]
        run = self.invoke(args, dsn.parent, self.timeout, env=env)
        source_log = raw / "netlist.log"
        report = run.stdout + run.stderr + (source_log.read_text(errors="replace") if source_log.exists() else "")
        (out / "netlist-diagnostics.txt").write_text(report, encoding="utf-8")
        lic = check_license_error(report)
        if lic:
            return "failed", [f"Capture 网表许可证异常：{lic}"]
        files = {"pstchip.dat": "LIBRARY_PARTS", "pstxprt.dat": "EXPANDEDPARTLIST",
                 "pstxnet.dat": "EXPANDEDNETLIST"}
        data = {name: (raw / name).read_text(errors="replace") for name in files if (raw / name).is_file()}
        if run.returncode or re.search(r"\bERROR\s*\(", report, re.I) or set(data) != set(files):
            error = next((line for line in report.splitlines() if "ERROR" in line.upper()), "")
            return "failed", [f"Capture PCB 网表生成失败，退出码 {run.returncode}。{error}"]
        for name, content in data.items():
            if not re.search(r"(?mi)^FILE_TYPE\s*=\s*" + files[name] + r"\s*;", content) or not re.search(r"(?mi)^END\s*\.\s*\Z", content):
                return "failed", [f"{name} 缺少网表文件头或结束标记"]
        for name in files:
            shutil.copy2(raw / name, out / name)
        try:
            parts, pins = parse_pst(data["pstxprt.dat"], data["pstxnet.dat"])
        except ValueError as error:
            return "partial", [f"原始网表已保留。结构化解析待核实，{error}"]
        self.write_json(out / "connectivity.json", {"components": parts, "connections": pins})
        csv_file(out / "schematic-components.csv", parts, ["refdes", "primitive"])
        csv_file(out / "schematic-connections.csv", pins, ["net", "refdes", "pin"])
        return "success", [f"Capture PST 网表，{len(parts)} 个器件，{len(pins)} 条引脚连接"]

    def board(self, item, work, out):
        board = self.copy_source(item, work)
        notes = []
        ipc_ok = False
        plot_ok = False
        deferred = False
        try:
            pcb = self.board_ipc(board, work, out)
            box = pcb["outline_bounds_mm"]
            if box:
                notes.append(f"板框 {box['width']:g} × {box['height']:g} mm，{len(pcb['components'])} 个器件")
                ipc_ok = True
            else:
                notes.append("IPC-2581 缺少可直接计算外接尺寸的直线板框。")
        except Exception as error:
            logging.exception("IPC-2581 结构化报告失败")
            notes.append(f"IPC-2581 报告失败。{error}")

        formal_brd = self.root / item["entry"]["source_path"]
        if self.options.get("defer_allegro_when_editing", False):
            editing, reason = detect_user_allegro_editing(formal_brd)
            if editing:
                deferred = True
                logging.info("降级策略触发，暂缓 Allegro 出图：%s", reason)
                notes.append(f"降级暂缓 Allegro 布局/铜层出图（{reason}）；待编辑实例关闭后自动补导。")

        if not deferred:
            try:
                self.progress("Allegro · 提取布线与约束")
                notes.extend(self.board_plot(board, work, item["entry"]["source_sha256"], out))
                plot_ok = True
            except Exception as error:
                logging.exception("PCB Editor 布局出图失败")
                folder = self.prepare(item)
                notes.append(f"PCB 布局自动出图失败。{error}")
                fallback = folder / "layout-top.pdf"
                if fallback.is_file():
                    check_pdf(fallback, 1)
                    copy_schematic_pdf(fallback, out / "layout-top-unverified.pdf")
                    notes.append("已接收手动顶面 PDF，文件本身缺少可核验的板档哈希。")
                else:
                    notes.append(f"使用 staging 板档从 PCB Editor 导出顶面 PDF 到 {fallback}。")

        if ipc_ok and plot_ok:
            return "success", notes
        if deferred:
            return "deferred", notes
        if not ipc_ok and not plot_ok:
            return "failed", notes
        return "partial", notes

    def board_ipc(self, board, work, out):
        raw = board.parent / "ipc2581.xml"
        env, _ = isolated_cadence_env(work / "ipc_env", staged_lib=work / "LIB")
        run = self.invoke([str(self.bin / "ipc2581_out.exe"), board.name, "-o", raw.stem,
                           "-n", "-p", "-c", "-l", "-O", "-I", "-R", "-D", "-M", "-S",
                           "-k", "-e", "-u", "MILLIMETER"], board.parent, self.timeout, env=env)
        lic = check_license_error(run.stdout + "\n" + run.stderr)
        if lic:
            raise ValueError(f"ipc2581_out 许可证异常：{lic}")
        if run.returncode or "a2ipc2581 complete." not in run.stdout or not raw.is_file():
            raise ValueError(f"ipc2581_out 退出码 {run.returncode}，未得到完整 XML")
        shutil.copy2(raw, out / raw.name)
        try:
            tree = ET.parse(raw)
        except ET.ParseError:
            # The local 17.4 writer labels the stream UTF-8 but emits the
            # Windows ANSI code page for non-ASCII owner names.
            tree = ET.ElementTree(ET.fromstring(raw.read_bytes().decode("mbcs", errors="strict")))
        data = parse_ipc(tree)
        self.write_json(out / "board.json", data)
        csv_file(out / "board-components.csv", data["components"],
                 ["refdes", "package", "x_mm", "y_mm", "rotation_deg", "layer"])
        csv_file(out / "board-layers.csv", data["layers"],
                 ["sequence", "name", "type", "side", "thickness_mm"])
        csv_file(out / "board-net-pins.csv", data["net_pins"], ["net", "refdes", "pin"])
        csv_file(out / "board-drills.csv", data["holes"],
                 ["layer", "name", "x_mm", "y_mm", "diameter_mm", "plating", "refdes", "net"])
        return data

    def board_plot(self, source, work, source_sha256, out):
        # Run PCB Editor -nograph inside a strictly isolated HOME/TEMP/TMP/CDS_SITE worker
        # with PID, active drawing path, input hash, and unique output filename verification.
        cwd = source.parent
        report, constraints_tsv, plotted, pid, iso_env = export_allegro(
            exe=self.bin / "allegro.exe",
            product=self.options["pcb_product"],
            work=work,
            staged_brd=source,
            staged_lib=work / "LIB",
            source_sha256=source_sha256,
            formal_root=self.root,
            skill_source=SCRIPTS / "pcb_review.il",
            timeout=self.timeout,
        )
        logging.info("Allegro 独立隔离进程验证通过 pid=%s 输出=%s", pid, plotted.name)
        shutil.copy2(report, out / "board-status.tsv")
        shutil.copy2(constraints_tsv, out / "board-constraints.tsv")
        cns = parse_constraints_tsv(constraints_tsv.read_text(encoding="utf-8", errors="replace"))
        self.write_json(out / "board-constraints.json", cns)
        write_constraint_csvs(out, cns)
        lines = [line.split("\t") for line in report.read_text(errors="replace").splitlines()]
        drc = next(row[1:] for row in lines if row[0] == "drc")
        frame = next(row[1:] for row in lines if row[0] == "frame")
        nets = [{"net": name, "unrouted_connections": int(count)}
                for tag, *args in lines if tag == "net" for name, count in [args]]
        routes = [{"net": name, "object_type": kind, "layer": layer, "bounds_native": bounds}
                  for tag, *args in lines if tag == "route" for name, kind, layer, bounds in [args]]
        csv_file(out / "board-unrouted.csv", nets, ["net", "unrouted_connections"])
        csv_file(out / "board-routing.csv", routes, ["net", "object_type", "layer", "bounds_native"])
        notes = [
            f"PCB Editor 本次重新计算 DRC，返回 {drc[0]}，标记数 {drc[1]}。未布通连接 {sum(r['unrouted_connections'] for r in nets)}。",
            f"Constraint Manager：Physical CSet {len(cns['csets']['physical'])} 个（{'、'.join(cns['csets']['physical'])}），Spacing CSet {len(cns['csets']['spacing'])} 个，差分对 {len(cns['diffpairs'])} 组，实际布线总长 {sum(n['routing_metrics']['total_etch_length_mm'] for n in cns['nets'].values()):.3f} mm，过孔 {sum(n['routing_metrics']['via_count'] for n in cns['nets'].values())} 个（详查 board-constraints.json）。",
            f"图面均从顶面向下看，+X 向右、+Y 向上，底面图保持顶视坐标，未镜像。共同定位角点 ({frame[0]}, {frame[1]}) 和 ({frame[2]}, {frame[3]})，单位见 board-status.tsv。",
        ]
        copper = []
        for tag, *args in lines:
            if tag == "film":
                film, name = args
            elif tag == "copper":
                film, order, layer = args
                name = f"copper-{int(order):02d}-{re.sub(r'[^A-Za-z0-9_.-]', '_', layer)}"
                copper.append(f"{name}.pdf = {layer}")
            else:
                continue
            self.progress(f"生成 PCB 图纸 · {name}")
            args = [str(self.bin / "pdf_out.exe"), plotted.name, "-o", name,
                    "-f", film, "-B", "-P", "-a"]
            if tag == "film":
                args.append("-r")
            run = self.invoke(args, cwd, self.timeout, env=iso_env)
            lic = check_license_error(run.stdout + "\n" + run.stderr)
            if lic:
                raise ValueError(f"pdf_out 许可证异常：{lic}")
            pdf = cwd / (name + ".pdf")
            if run.returncode or "pdf_out complete." not in run.stdout or not pdf.is_file():
                raise ValueError(f"胶片 {film} 未生成 PDF")
            check_pdf(pdf, 1)
            shutil.copy2(pdf, out / pdf.name)
        notes.append("铜层图：" + "，".join(copper) if copper else "板档未发现走线、铜形或过孔，铜层图不适用。")
        if not any(row[:3] == ["film", "REVIEW_BOTTOM", "layout-bottom"] for row in lines):
            notes.append("板档没有底面放置器件，底面布局图不适用。")
        return notes


def parse_ipc(tree):
    root = tree.getroot()
    for element in root.iter():
        element.tag = element.tag.rsplit("}", 1)[-1]
    if root.tag != "IPC-2581" or len(root.findall("./Ecad/CadData/Step")) != 1:
        raise ValueError("IPC-2581 根元素或板级 Step 无法唯一识别")
    cad = root.find("./Ecad/CadData")
    if root.find("./Ecad/CadHeader").get("units") != "MILLIMETER":
        raise ValueError("IPC-2581 未使用 MILLIMETER")
    step = cad.find("Step")
    definitions = {p.get("name"): p.attrib for p in cad.findall("Layer")}
    layers = []
    for layer in cad.findall(".//StackupLayer"):
        name = layer.get("layerOrGroupRef")
        definition = definitions.get(name, {})
        layers.append({"sequence": int(layer.get("sequence")), "name": name,
                       "type": definition.get("layerFunction"), "side": definition.get("side"),
                       "thickness_mm": float(layer.get("thickness"))})
    if not layers:
        raise ValueError("IPC-2581 缺少叠层")
    components = []
    for component in step.findall("Component"):
        location, xform = component.find("Location"), component.find("Xform")
        components.append({
            "refdes": component.get("refDes"), "package": component.get("packageRef"),
            "layer": component.get("layerRef"),
            "x_mm": float(location.get("x")) if location is not None else None,
            "y_mm": float(location.get("y")) if location is not None else None,
            "rotation_deg": float(xform.get("rotation", "0")) if xform is not None else 0.0,
        })
    net_pins = [{"net": net.get("name"), "refdes": pin.get("componentRef"), "pin": pin.get("pin")}
                for net in step.findall("LogicalNet") for pin in net.findall("PinRef")]
    outline = step.find("Profile")
    bounds = None
    if outline is not None and not outline.findall(".//PolyStepCurve"):
        points = [(float(p.get("x")), float(p.get("y"))) for p in outline.iter()
                  if p.tag in {"PolyStepSegment", "PolyBegin"}]
        if points:
            xs, ys = zip(*points)
            bounds = {"min_x": min(xs), "min_y": min(ys), "max_x": max(xs), "max_y": max(ys),
                      "width": max(xs) - min(xs), "height": max(ys) - min(ys)}
    holes = [{"layer": layer.get("layerRef"), "name": hole.get("name"),
              "x_mm": float(hole.get("x")), "y_mm": float(hole.get("y")),
              "diameter_mm": float(hole.get("diameter")), "plating": hole.get("platingStatus"),
              "refdes": record.get("componentRef"), "net": record.get("net")}
             for layer in step.findall("LayerFeature") for record in layer.findall("Set")
             for hole in record.findall("Hole")]
    datum = step.find("Datum")
    return {"units": "mm", "datum": dict(datum.attrib) if datum is not None else None,
            "coordinate_system": "Native IPC-2581 coordinates, top-down view",
            "outline_bounds_mm": bounds, "layers": sorted(layers, key=lambda layer: layer["sequence"]),
            "components": components, "net_pins": net_pins, "holes": holes}


def parse_pst(parts_text, nets_text):
    parts = [{"refdes": refdes, "primitive": primitive} for refdes, primitive in
             re.findall(r"(?m)^PART_NAME\s*\n\s*(\S+)\s+'([^']+)'\s*:", parts_text)]
    if len(parts) != len(re.findall(r"(?m)^PART_NAME\s*$", parts_text)):
        raise ValueError("PART_NAME 记录格式不一致")
    refs = {p["refdes"] for p in parts}
    pins = []
    for section in re.split(r"(?m)^NET_NAME\s*\n", nets_text)[1:]:
        name = re.match(r"\s*'([^']+)'", section)
        nodes = re.findall(r"(?m)^NODE_NAME[ \t]+(\S+)[ \t]+(\S+)[ \t]*$", section)
        if not name or len(nodes) != section.count("NODE_NAME") or any(ref not in refs for ref, _ in nodes):
            raise ValueError("NET_NAME 或 NODE_NAME 记录格式不一致")
        pins.extend({"net": name[1], "refdes": ref, "pin": pin} for ref, pin in nodes)
    return parts, pins


_BOOL_KEYS = {"allow_etch", "same_net"}


def _parse_cns_scalar(key, value):
    if value == "":
        return None
    if key in _BOOL_KEYS:
        if value == "t":
            return True
        if value == "nil":
            return False
    try:
        num = float(value)
        return int(num) if num.is_integer() and "." not in value and "e" not in value.lower() else num
    except ValueError:
        return value


def _parse_generic_scalar(value):
    if value == "":
        return None
    try:
        num = float(value)
        return int(num) if num.is_integer() and "." not in value and "e" not in value.lower() else num
    except ValueError:
        return value


def _arc_length(x1, y1, x2, y2, cx, cy, radius, is_clockwise):
    a1 = math.atan2(y1 - cy, x1 - cx)
    a2 = math.atan2(y2 - cy, x2 - cx)
    delta = (a1 - a2) % (2.0 * math.pi) if is_clockwise else (a2 - a1) % (2.0 * math.pi)
    if delta == 0.0 and abs(x1 - x2) < 1e-9 and abs(y1 - y2) < 1e-9:
        delta = 2.0 * math.pi
    return radius * delta


def _split_members(raw):
    return [item for item in raw.split(",") if item] if raw else []


def _uniform_layers(layer_map):
    vals = list(layer_map.values())
    return len(vals) <= 1 or all(v == vals[0] for v in vals[1:])


def _short_layer(layer):
    return layer.split("/", 1)[-1] if "/" in layer else layer


def parse_constraints_tsv(text):
    units = None
    accuracy = None
    etch_layers = []
    global_options = {}
    design_properties = {}
    drc_modes = {d: {} for d in ("physical", "spacing", "sameNet", "electrical", "design")}
    design_values = {}
    phys_csets = {}
    spac_csets = {}
    same_csets = {}
    ecsets = {}
    diffpairs = {}
    matchgroups = {}
    netclasses = {}
    netgroups = {}
    buses = {}
    xnets = {}
    regions = {}
    class_tables = []
    class_table_props = {}
    nets = {}
    routing_acc = {}

    def ensure_net(name):
        if name not in nets:
            nets[name] = {
                "name": name, "diffpair": None, "ecset": None, "xnet": None,
                "unrouted_connections": 0, "properties": {}, "electrical_constraints": {},
            }
            routing_acc[name] = {
                "length_by_layer": {}, "widths": set(), "widths_by_layer": {},
                "line_count": 0, "arc_count": 0, "via_names": {}, "via_count": 0,
                "shape_count": 0, "shape_layers": {},
            }
        return nets[name], routing_acc[name]

    def ensure_cset(store, name, **extra):
        if name not in store:
            store[name] = {"layers": {}, **extra}
        return store[name]

    for raw_line in text.splitlines():
        if not raw_line or raw_line == "done":
            continue
        parts = raw_line.split("\t")
        tag = parts[0]
        if tag == "units" and len(parts) >= 3:
            units = parts[1]
            accuracy = _parse_generic_scalar(parts[2])
        elif tag == "layers" and len(parts) >= 2:
            etch_layers = _split_members(parts[1])
        elif tag == "global_option" and len(parts) >= 3:
            global_options[parts[1]] = (True if parts[2] == "t" else (False if parts[2] in ("", "nil") else _parse_generic_scalar(parts[2])))
        elif tag == "design_prop" and len(parts) >= 3:
            design_properties[parts[1]] = _parse_generic_scalar(parts[2])
        elif tag == "mode" and len(parts) >= 4:
            drc_modes.setdefault(parts[1], {})[parts[2]] = parts[3]
        elif tag == "design_value" and len(parts) >= 3:
            design_values[parts[1]] = _parse_generic_scalar(parts[2])
        elif tag == "cset_via" and len(parts) >= 3:
            cs = ensure_cset(phys_csets, parts[1], allowed_vias=[])
            cs["allowed_vias"] = _split_members(parts[2])
        elif tag == "cset_physical" and len(parts) >= 5:
            cs = ensure_cset(phys_csets, parts[1], allowed_vias=[])
            cs["layers"].setdefault(parts[2], {})[parts[3]] = _parse_cns_scalar(parts[3], parts[4])
        elif tag == "cset_spacing" and len(parts) >= 5:
            cs = ensure_cset(spac_csets, parts[1])
            cs["layers"].setdefault(parts[2], {})[parts[3]] = _parse_cns_scalar(parts[3], parts[4])
        elif tag == "cset_samenet" and len(parts) >= 5:
            cs = ensure_cset(same_csets, parts[1])
            cs["layers"].setdefault(parts[2], {})[parts[3]] = _parse_cns_scalar(parts[3], parts[4])
        elif tag == "ecset" and len(parts) >= 2:
            ecsets.setdefault(parts[1], {"values": {}, "properties": {}})
        elif tag == "ecset_value" and len(parts) >= 4:
            ecsets.setdefault(parts[1], {"values": {}, "properties": {}})["values"][parts[2]] = parts[3]
        elif tag == "ecset_prop" and len(parts) >= 4:
            ecsets.setdefault(parts[1], {"values": {}, "properties": {}})["properties"][parts[2]] = _parse_generic_scalar(parts[3])
        elif tag == "diffpair" and len(parts) >= 3:
            diffpairs.setdefault(parts[1], {"name": parts[1], "member_nets": [], "properties": {}})["member_nets"] = _split_members(parts[2])
        elif tag == "diffpair_prop" and len(parts) >= 4:
            diffpairs.setdefault(parts[1], {"name": parts[1], "member_nets": [], "properties": {}})["properties"][parts[2]] = _parse_generic_scalar(parts[3])
        elif tag == "matchgroup" and len(parts) >= 3:
            matchgroups.setdefault(parts[1], {"name": parts[1], "members": [], "properties": {}})["members"] = _split_members(parts[2])
        elif tag == "matchgroup_prop" and len(parts) >= 4:
            matchgroups.setdefault(parts[1], {"name": parts[1], "members": [], "properties": {}})["properties"][parts[2]] = _parse_generic_scalar(parts[3])
        elif tag == "netclass" and len(parts) >= 4:
            nc = netclasses.setdefault(parts[1], {"name": parts[1], "type": None, "members": [], "properties": {}})
            nc["type"] = parts[2] or None
            nc["members"] = _split_members(parts[3])
        elif tag == "netclass_prop" and len(parts) >= 4:
            netclasses.setdefault(parts[1], {"name": parts[1], "type": None, "members": [], "properties": {}})["properties"][parts[2]] = _parse_generic_scalar(parts[3])
        elif tag == "netgroup" and len(parts) >= 3:
            netgroups.setdefault(parts[1], {"name": parts[1], "members": [], "properties": {}})["members"] = _split_members(parts[2])
        elif tag == "netgroup_prop" and len(parts) >= 4:
            netgroups.setdefault(parts[1], {"name": parts[1], "members": [], "properties": {}})["properties"][parts[2]] = _parse_generic_scalar(parts[3])
        elif tag == "bus" and len(parts) >= 3:
            buses.setdefault(parts[1], {"name": parts[1], "members": [], "properties": {}})["members"] = _split_members(parts[2])
        elif tag == "bus_prop" and len(parts) >= 4:
            buses.setdefault(parts[1], {"name": parts[1], "members": [], "properties": {}})["properties"][parts[2]] = _parse_generic_scalar(parts[3])
        elif tag == "xnet" and len(parts) >= 3:
            xnets.setdefault(parts[1], {"name": parts[1], "members": [], "properties": {}})["members"] = _split_members(parts[2])
        elif tag == "xnet_prop" and len(parts) >= 4:
            xnets.setdefault(parts[1], {"name": parts[1], "members": [], "properties": {}})["properties"][parts[2]] = _parse_generic_scalar(parts[3])
        elif tag == "region" and len(parts) >= 3:
            regions.setdefault(parts[1], {"name": parts[1], "members": [], "properties": {}})["members"] = _split_members(parts[2])
        elif tag == "region_prop" and len(parts) >= 4:
            regions.setdefault(parts[1], {"name": parts[1], "members": [], "properties": {}})["properties"][parts[2]] = _parse_generic_scalar(parts[3])
        elif tag == "class_table" and len(parts) >= 4:
            key = f"{parts[1]}:{parts[2]}"
            class_tables.append({"type": parts[1], "name": parts[2] or None, "raw": parts[3], "properties": class_table_props.setdefault(key, {})})
        elif tag == "class_table_prop" and len(parts) >= 4:
            class_table_props.setdefault(parts[1], {})[parts[2]] = _parse_generic_scalar(parts[3])
        elif tag == "net_info" and len(parts) >= 6:
            net, _ = ensure_net(parts[1])
            net["diffpair"] = parts[2] or None
            net["ecset"] = parts[3] or None
            net["xnet"] = parts[4] or None
            net["unrouted_connections"] = int(parts[5]) if parts[5].isdigit() else 0
        elif tag == "net_prop" and len(parts) >= 4:
            net, _ = ensure_net(parts[1])
            net["properties"][parts[2]] = _parse_generic_scalar(parts[3])
        elif tag == "net_electrical" and len(parts) >= 5:
            net, _ = ensure_net(parts[1])
            net["electrical_constraints"].setdefault(parts[2], {})[parts[3]] = parts[4]
        elif tag == "seg_line" and len(parts) >= 8:
            _, acc = ensure_net(parts[1])
            layer = _short_layer(parts[2])
            width = float(parts[3])
            x1, y1, x2, y2 = float(parts[4]), float(parts[5]), float(parts[6]), float(parts[7])
            length = math.hypot(x2 - x1, y2 - y1)
            acc["length_by_layer"][layer] = acc["length_by_layer"].get(layer, 0.0) + length
            acc["widths"].add(round(width, 4))
            acc["widths_by_layer"].setdefault(layer, set()).add(round(width, 4))
            acc["line_count"] += 1
        elif tag == "seg_arc" and len(parts) >= 12:
            _, acc = ensure_net(parts[1])
            layer = _short_layer(parts[2])
            width = float(parts[3])
            x1, y1, x2, y2 = float(parts[4]), float(parts[5]), float(parts[6]), float(parts[7])
            cx, cy, radius = float(parts[8]), float(parts[9]), float(parts[10])
            is_cw = parts[11] == "t"
            length = _arc_length(x1, y1, x2, y2, cx, cy, radius, is_cw)
            acc["length_by_layer"][layer] = acc["length_by_layer"].get(layer, 0.0) + length
            acc["widths"].add(round(width, 4))
            acc["widths_by_layer"].setdefault(layer, set()).add(round(width, 4))
            acc["arc_count"] += 1
        elif tag == "via" and len(parts) >= 8:
            _, acc = ensure_net(parts[1])
            vname = parts[2]
            acc["via_count"] += 1
            acc["via_names"][vname] = acc["via_names"].get(vname, 0) + 1
        elif tag == "shape" and len(parts) >= 4:
            _, acc = ensure_net(parts[1])
            layer = _short_layer(parts[2])
            acc["shape_count"] += 1
            acc["shape_layers"][layer] = acc["shape_layers"].get(layer, 0) + 1

    # Check layer uniformity across CSets
    for store in (phys_csets, spac_csets, same_csets):
        for cs in store.values():
            # Ignore 'vias' which Allegro only returns on TOP.
            normalized = {}
            for lyr, kvs in cs["layers"].items():
                normalized[lyr] = {k: v for k, v in kvs.items() if k != "vias"}
            cs["uniform_across_layers"] = _uniform_layers(normalized)

    design_constraints = {}
    all_design_keys = list(dict.fromkeys(list(drc_modes.get("design", {}).keys()) + list(design_values.keys())))
    for key in all_design_keys:
        design_constraints[key] = {
            "mode": drc_modes.get("design", {}).get(key),
            "value": design_values.get(key),
        }

    # Build net -> netclass lookup
    net_to_classes = {}
    for nc_name, nc in netclasses.items():
        for member in nc["members"]:
            net_to_classes.setdefault(member, []).append(nc_name)

    def resolve_cset(prop_key, net_name, net_obj, dp_name):
        if prop_key in net_obj["properties"] and net_obj["properties"][prop_key]:
            return str(net_obj["properties"][prop_key]), f"net:{net_name}"
        if dp_name and dp_name in diffpairs:
            dp_props = diffpairs[dp_name]["properties"]
            if prop_key in dp_props and dp_props[prop_key]:
                return str(dp_props[prop_key]), f"diffpair:{dp_name}"
        for nc_name in net_to_classes.get(net_name, []):
            nc_props = netclasses[nc_name]["properties"]
            if prop_key in nc_props and nc_props[prop_key]:
                return str(nc_props[prop_key]), f"netclass:{nc_name}"
        return "DEFAULT", "default"

    # Finalize per-net effective CSets and routing metrics
    for name, net_obj in nets.items():
        dp_name = net_obj["diffpair"]
        phys_name, phys_src = resolve_cset("PHYSICAL_CONSTRAINT_SET", name, net_obj, dp_name)
        spac_name, spac_src = resolve_cset("SPACING_CONSTRAINT_SET", name, net_obj, dp_name)
        same_name, same_src = resolve_cset("SAME_NET_SPACING_CONSTRAINT_SET", name, net_obj, dp_name)
        net_obj["effective_csets"] = {
            "physical": phys_name, "physical_source": phys_src,
            "spacing": spac_name, "spacing_source": spac_src,
            "sameNet": same_name, "sameNet_source": same_src,
        }
        acc = routing_acc[name]
        len_by_layer = {k: round(v, 4) for k, v in sorted(acc["length_by_layer"].items())}
        total_len = round(sum(acc["length_by_layer"].values()), 4)
        net_obj["routing_metrics"] = {
            "total_etch_length_mm": total_len,
            "length_by_layer_mm": len_by_layer,
            "segment_count": acc["line_count"] + acc["arc_count"],
            "line_segment_count": acc["line_count"],
            "arc_segment_count": acc["arc_count"],
            "widths_mm": sorted(acc["widths"]),
            "widths_by_layer_mm": {k: sorted(v) for k, v in sorted(acc["widths_by_layer"].items())},
            "via_count": acc["via_count"],
            "via_names": dict(sorted(acc["via_names"].items())),
            "shape_count": acc["shape_count"],
            "shape_layers": dict(sorted(acc["shape_layers"].items())),
        }

    # Enrich diff pairs with resolved CSet details & skew metrics
    def dp_resolve(prop_key, dp_obj):
        if prop_key in dp_obj["properties"] and dp_obj["properties"][prop_key]:
            return str(dp_obj["properties"][prop_key])
        return "DEFAULT"

    for dp_name, dp_obj in diffpairs.items():
        phys_name = dp_resolve("PHYSICAL_CONSTRAINT_SET", dp_obj)
        spac_name = dp_resolve("SPACING_CONSTRAINT_SET", dp_obj)
        same_name = dp_resolve("SAME_NET_SPACING_CONSTRAINT_SET", dp_obj)
        dp_obj["effective_physical_cset"] = phys_name
        dp_obj["effective_spacing_cset"] = spac_name
        dp_obj["effective_samenet_cset"] = same_name
        cs = phys_csets.get(phys_name, {})
        first_layer = etch_layers[0] if etch_layers else next(iter(cs.get("layers", {})), None)
        lvals = cs.get("layers", {}).get(first_layer, {}) if first_layer else {}
        dp_obj["resolved_physical_summary"] = {
            "layer_ref": first_layer,
            "uniform_across_layers": cs.get("uniform_across_layers"),
            "width_min": lvals.get("width_min"),
            "width_max": lvals.get("width_max"),
            "neckwidth_min": lvals.get("neckwidth_min"),
            "necklength_max": lvals.get("necklength_max"),
            "dp_primary_gap": lvals.get("dp_primary_gap"),
            "dp_neck_gap": lvals.get("dp_neck_gap"),
            "dp_min_gap": lvals.get("dp_min_gap"),
            "dp_coupled_plus": lvals.get("dp_coupled_plus"),
            "dp_coupled_minus": lvals.get("dp_coupled_minus"),
            "allowed_vias": cs.get("allowed_vias", []),
        }
        member_metrics = {}
        lengths = []
        total_vias = 0
        for m in dp_obj["member_nets"]:
            if m in nets:
                rm = nets[m]["routing_metrics"]
                member_metrics[m] = {
                    "total_etch_length_mm": rm["total_etch_length_mm"],
                    "widths_mm": rm["widths_mm"],
                    "via_count": rm["via_count"],
                    "via_names": rm["via_names"],
                }
                lengths.append(rm["total_etch_length_mm"])
                total_vias += rm["via_count"]
        dp_obj["member_metrics"] = member_metrics
        dp_obj["length_delta_mm"] = round(max(lengths) - min(lengths), 4) if len(lengths) >= 2 else None
        dp_obj["max_member_length_mm"] = round(max(lengths), 4) if lengths else 0.0
        dp_obj["total_vias"] = total_vias

    return {
        "units": units,
        "accuracy": accuracy,
        "etch_layers": etch_layers,
        "global_options": global_options,
        "design_properties": design_properties,
        "drc_modes": drc_modes,
        "design_constraints": design_constraints,
        "csets": {
            "physical": phys_csets,
            "spacing": spac_csets,
            "sameNet": same_csets,
            "electrical": ecsets,
        },
        "diffpairs": dict(sorted(diffpairs.items())),
        "matchgroups": dict(sorted(matchgroups.items())),
        "netclasses": dict(sorted(netclasses.items())),
        "netgroups": dict(sorted(netgroups.items())),
        "buses": dict(sorted(buses.items())),
        "xnets": dict(sorted(xnets.items())),
        "regions": dict(sorted(regions.items())),
        "class_tables": class_tables,
        "nets": dict(sorted(nets.items())),
    }


def write_constraint_csvs(out, cns):
    # 1. Physical CSets per layer
    phys_fields = [
        "cset", "layer", "width_min", "width_max", "neckwidth_min", "necklength_max",
        "dp_primary_gap", "dp_neck_gap", "dp_min_gap", "dp_coupled_plus", "dp_coupled_minus",
        "bbvia_stagger_min", "bbvia_stagger_max", "allow_etch", "allow_ts", "allow_padconnect",
        "allowed_vias",
    ]
    phys_rows = []
    for cname, cs in cns["csets"]["physical"].items():
        vias = ",".join(cs.get("allowed_vias", []))
        for layer, kvs in cs["layers"].items():
            row = {"cset": cname, "layer": layer, "allowed_vias": vias}
            for f in phys_fields[2:-1]:
                row[f] = kvs.get(f)
            phys_rows.append(row)
    csv_file(out / "board-csets-physical.csv", phys_rows, phys_fields)

    # 2. Spacing & Same-Net CSets
    spac_rows = []
    for domain in ("spacing", "sameNet"):
        modes = cns["drc_modes"].get(domain, {})
        for cname, cs in cns["csets"][domain].items():
            for layer, kvs in cs["layers"].items():
                for param, val in kvs.items():
                    spac_rows.append({
                        "domain": domain, "cset": cname, "layer": layer,
                        "constraint": param, "value": val, "mode": modes.get(param),
                    })
    csv_file(out / "board-csets-spacing.csv", spac_rows,
             ["domain", "cset", "layer", "constraint", "value", "mode"])

    # 3. Diff pairs with rules vs actual routing
    dp_rows = []
    for dp_name, dp in cns["diffpairs"].items():
        rs = dp.get("resolved_physical_summary", {})
        other_props = {
            k: v for k, v in dp.get("properties", {}).items()
            if k not in ("PHYSICAL_CONSTRAINT_SET", "SPACING_CONSTRAINT_SET", "SAME_NET_SPACING_CONSTRAINT_SET")
        }
        mm = dp.get("member_metrics", {})
        widths = sorted({w for m in mm.values() for w in m.get("widths_mm", [])})
        dp_rows.append({
            "diffpair": dp_name,
            "member_nets": ",".join(dp.get("member_nets", [])),
            "physical_cset": dp.get("effective_physical_cset"),
            "width_min_mm": rs.get("width_min"),
            "dp_primary_gap_mm": rs.get("dp_primary_gap"),
            "dp_neck_gap_mm": rs.get("dp_neck_gap"),
            "allowed_vias": ",".join(rs.get("allowed_vias", [])),
            "constraints": json.dumps(other_props, ensure_ascii=False) if other_props else "",
            "member_lengths_mm": "; ".join(f"{k}={v['total_etch_length_mm']}" for k, v in mm.items()),
            "length_delta_mm": dp.get("length_delta_mm"),
            "actual_widths_mm": ",".join(str(w) for w in widths),
            "member_vias": "; ".join(f"{k}={v['via_count']}" for k, v in mm.items()),
        })
    csv_file(out / "board-diffpairs.csv", dp_rows, [
        "diffpair", "member_nets", "physical_cset", "width_min_mm", "dp_primary_gap_mm",
        "dp_neck_gap_mm", "allowed_vias", "constraints", "member_lengths_mm",
        "length_delta_mm", "actual_widths_mm", "member_vias",
    ])

    # 4. Per-net effective constraints & routing metrics
    net_rows = []
    for nname, n in cns["nets"].items():
        ec = n.get("effective_csets", {})
        rm = n.get("routing_metrics", {})
        el = n.get("electrical_constraints", {})
        net_rows.append({
            "net": nname,
            "diffpair": n.get("diffpair") or "",
            "physical_cset": ec.get("physical"),
            "physical_cset_source": ec.get("physical_source"),
            "spacing_cset": ec.get("spacing"),
            "spacing_cset_source": ec.get("spacing_source"),
            "samenet_cset": ec.get("sameNet"),
            "ecset": n.get("ecset") or "",
            "electrical_constraints": json.dumps(el, ensure_ascii=False) if el else "",
            "total_etch_length_mm": rm.get("total_etch_length_mm"),
            "widths_mm": ",".join(str(w) for w in rm.get("widths_mm", [])),
            "via_count": rm.get("via_count"),
            "via_names": ",".join(f"{k}:{v}" for k, v in rm.get("via_names", {}).items()),
            "shape_count": rm.get("shape_count"),
            "unrouted_connections": n.get("unrouted_connections"),
        })
    csv_file(out / "board-net-constraints.csv", net_rows, [
        "net", "diffpair", "physical_cset", "physical_cset_source", "spacing_cset",
        "spacing_cset_source", "samenet_cset", "ecset", "electrical_constraints",
        "total_etch_length_mm", "widths_mm", "via_count", "via_names", "shape_count",
        "unrouted_connections",
    ])
