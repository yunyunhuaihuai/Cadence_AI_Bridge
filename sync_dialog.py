"""Interactive RealTimeSync entry. Tk stays on the main thread."""
import ctypes
import hashlib
import json
import logging
import queue
import threading
import time
import tkinter as tk
from tkinter import ttk

import export
from pathlib import Path
import mirror_publish


def signature(lib, inputs):
    raw = json.dumps([lib, inputs], sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(raw.encode()).hexdigest()


def differences(lib, inputs, state):
    labels = []
    if lib != state.get("sources", {}):
        labels.append("元件库")
    for module, name in (("SCH", "原理图"), ("PCB", "PCB")):
        def select(rows):
            return [r for r in rows if r.get("module") == module]
        if select(inputs) != select(state.get("review_sources", [])):
            labels.append(name)
    return "、".join(labels) or "工程数据"


class Dialog:
    def __init__(self, root):
        self.root = root
        root.withdraw()
        self.events = queue.Queue()
        self.answer = queue.Queue()
        self.mode = "idle"
        self.started = None
        self.confirmed = False
        root.resizable(False, False)
        root.configure(bg="white")
        root.protocol("WM_DELETE_WINDOW", self.close)
        root.bind("<Escape>", lambda _: self.close())
        body = tk.Frame(root, bg="white", padx=23, pady=18)
        body.pack(fill="both", expand=True)
        def label(size, color, weight="normal"):
            w = tk.Label(body, anchor="w", justify="left", bg="white", fg=color,
                         font=("Microsoft YaHei UI", size, weight), wraplength=root.winfo_fpixels("3.6i"))
            w.pack(fill="x", pady=3)
            return w
        self.head = label(10, "#096862", "bold")
        self.title = label(14, "#14283e", "bold")
        self.info = label(10, "#43566a")
        self.bar = ttk.Progressbar(body, length=root.winfo_fpixels("3.6i"))
        self.footer = label(9, "#536981")
        self.actions = tk.Frame(body, bg="white")
        for text, yes in (("立即上传", True), ("暂不上传", False)):
            tk.Button(self.actions, text=text, width=10, pady=5, bd=0, cursor="hand2",
                      font=("Microsoft YaHei UI", 10), fg="white" if yes else "#23374c",
                      bg="#087a70" if yes else "#e9eff5", command=lambda y=yes: self.choose(y)
                      ).pack(side="right", padx=4)
        root.after(40, self.poll)

    def confirm_save(self, cfg, state):
        """Only prompt on meaningful Cadence inputs. Never publish on a dismissed prompt."""
        if cfg.get("sync_enabled") or not cfg.get("publish_dir"):
            raise ValueError("交互监听仅支持本地镜像发布")
        lib = Path(cfg["source_lib"])
        if not lib.is_dir():
            raise FileNotFoundError(lib)
        project = export.review.Project(cfg, export.AUTO, export.digest, export.invoke, export.write_json)
        token = export.AUTO / "state" / (cfg["project"] + ".declined")
        def scan():
            return export.files_scan(lib), [item["inputs"] for item in project.scan()]
        for attempt in range(3):
            try:
                data, inputs = scan()
                break
            except OSError:
                if attempt == 2:
                    raise
                time.sleep(.45)
        if data == state.get("sources") and inputs == state.get("review_sources"):
            token.unlink(missing_ok=True)
            return False
        key = signature(data, inputs)
        if token.exists() and token.read_text(encoding="ascii") == key:
            return False
        if not self.ask(cfg["project"], differences(data, inputs, state)):
            token.write_text(key, encoding="ascii")
            logging.info("用户暂不上传，跳过本次解析与发布")
            return False
        token.unlink(missing_ok=True)
        self.confirmed = True
        logging.info("用户确认上传，开始检查最新保存内容")
        return True

    def ask(self, project, changes):
        self.events.put(("ask", project, changes))
        return self.answer.get()

    def progress(self, text, done=None, total=None):
        self.events.put(("progress", text, done, total))

    def finish(self, summary):
        if not self.confirmed and not summary.get("fatal_error"):
            return
        if not summary.get("did_work") and not summary.get("fatal_error"):
            self.events.put(("end", "没有需要写入的变化", "", False))
            return
        err = summary.get("fatal_error") or summary.get("mirror_error")
        level, detail = mirror_publish.classify_manifest_for_notification(summary.get("manifest") or {})
        if err or level == "error":
            self.events.put(("end", "同步异常，请查看日志", str(err or detail)[:105], True))
            return
        note = "网络上传进度请查看 Google Drive。" if mirror_publish.is_drive_fs_running() else "Google Drive 未运行，请启动客户端完成上传。"
        if level == "warning":
            note = "部分导出有已知限制。" + note
        self.events.put(("end", f"已写入同步目录 · 更新 {summary['total_updated']} 个文件", note, False))

    def position(self):
        from ctypes.wintypes import RECT
        r = self.root
        r.update_idletasks()
        area = RECT()
        if ctypes.windll.user32.SystemParametersInfoW(48, 0, ctypes.byref(area), 0):
            width = max(r.winfo_reqwidth(), round(r.winfo_fpixels("4.1i")))
            height = r.winfo_reqheight()
            x = max(0, (area.left + area.right - width) // 2)
            y = max(0, (area.top + area.bottom - height) // 2 - 14)
            r.geometry(f"{width}x{height}+{x}+{y}")

    def choose(self, yes):
        if self.mode != "ask":
            return
        self.mode = "working" if yes else "idle"
        self.actions.pack_forget()
        if yes:
            self.started = time.monotonic()
            self.bar.pack(before=self.footer, fill="x", pady=10)
            self.root.attributes("-topmost", False)
            self.show_progress("正在检查文件稳定性", None, None)
        else:
            self.root.withdraw()
        self.answer.put(yes)

    def close(self):
        if self.mode == "ask":
            self.choose(False)
        elif self.mode == "working":
            self.root.withdraw()
        elif self.mode == "end":
            self.root.destroy()

    def show_progress(self, text, done, total):
        self.title.config(text=text)
        self.info.config(text="正在准备工程审查资料" if not total else f"已处理 {done} / {total} 个输出文件")
        self.bar.stop()
        if total:
            self.bar.config(mode="determinate", maximum=total, value=done)
        else:
            self.bar.config(mode="indeterminate", maximum=100)
            self.bar.start(14)
        self.position()

    def poll(self):
        while not self.events.empty():
            event, *args = self.events.get()
            if event == "ask":
                project, changes = args
                self.mode = "ask"
                self.bar.stop()
                self.bar.pack_forget()
                self.root.title("Cadence 同步 · " + project)
                self.head.config(text=project)
                self.title.config(text="保存后上传审查资料？")
                self.info.config(text=f"检测到{changes}变化。确认后解析最新保存的工程，将结果写入 Google Drive 同步目录。")
                self.footer.config(text="选择暂不上传将跳过本次解析和发布。")
                self.actions.pack(fill="x", pady=(12, 0))
                self.position()
                self.root.attributes("-topmost", True)
                self.root.deiconify()
            elif event == "progress":
                self.show_progress(*args)
                # Give the last file counter one paint cycle before the result.
                if args[2] and args[1] == args[2]:
                    break
            elif event == "end":
                title, detail, failed = args
                self.mode = "end"
                self.bar.stop()
                self.bar.pack_forget()
                self.title.config(text=title, fg="#af3029" if failed else "#087a70")
                self.info.config(text=detail)
                self.footer.config(text="窗口将自动关闭")
                self.position()
                if failed:
                    self.root.title("Cadence 同步异常")
                    self.root.deiconify()
                self.root.after(8000 if failed else 2300, self.root.destroy)
                return
            elif event == "quit":
                self.root.destroy()
                return
        if self.mode == "working":
            self.footer.config(text=f"已用 {time.monotonic()-self.started:.0f} 秒   ·   关闭窗口后继续处理")
        self.root.after(60, self.poll)


def main():
    ctypes.windll.user32.SetProcessDPIAware()
    root = tk.Tk()
    ui = Dialog(root)
    root.report_callback_exception = lambda *exc: (logging.error("窗口异常", exc_info=exc), ui.answer.put(False), root.destroy())
    def worker():
        try:
            export.main(dialog=ui)
        except Exception as exc:
            logging.exception("交互同步失败")
            ui.finish({"fatal_error": str(exc)})
        finally:
            ui.events.put(("quit",))
    threading.Thread(target=worker, daemon=False).start()
    root.mainloop()


if __name__ == "__main__":
    main()
