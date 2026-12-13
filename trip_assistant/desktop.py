"""Local desktop controls. The browser and API stay on loopback."""

import tkinter as tk
import webbrowser
from pathlib import Path
from queue import SimpleQueue
from threading import Event, Thread
from tkinter import messagebox, ttk

from . import APP_TITLE
from .launcher import AMAP_KEYS, QWEN_KEYS, LaunchError, missing_keys, save_keys, serve

ENV = Path(".env")


class Desktop:
    def __init__(self, root):
        self.root = root
        self.stop = Event()
        self.events = SimpleQueue()
        self.worker = None
        self.url = None
        self.closing = False
        root.title(APP_TITLE)
        root.protocol("WM_DELETE_WINDOW", self.close)
        box = ttk.Frame(root, padding=24)
        box.pack(fill="both", expand=True)
        ttk.Label(box, text=APP_TITLE, font=("Microsoft YaHei UI", 18, "bold")).pack(anchor="w")
        self.status = ttk.Label(box, text="选择使用方式", wraplength=350)
        self.status.pack(anchor="w", pady=12)
        self.actions = ttk.Frame(box)
        self.actions.pack(fill="x")
        self.button("规划自己的行程 · 无需密钥", self.local)
        self.button("体验千问示例 · 固定数据", lambda: self.start(False))
        self.button("千问与高德 · 真实规划", self.live)
        self.control = ttk.Button(box, command=self.finish)
        root.after(150, self.poll)

    def button(self, label, command):
        ttk.Button(self.actions, text=label, command=command, width=42).pack(fill="x", pady=4)

    def local(self):
        from shutil import copyfile

        path = Path(".trip-local.html").resolve()
        copyfile(Path(__file__).with_name("local.html"), path)
        webbrowser.open(path.as_uri())

    def live(self):
        try:
            if not missing_keys(ENV):
                self.start(True)
                return
        except LaunchError as error:
            messagebox.showerror(APP_TITLE, str(error))
            return
        self.settings()

    def settings(self):
        dialog = tk.Toplevel(self.root)
        dialog.title("设置真实规划")
        dialog.transient(self.root)
        dialog.grab_set()
        form = ttk.Frame(dialog, padding=22)
        form.pack(fill="both", expand=True)
        ttk.Label(form, text="密钥保存在本机。真实查询会使用服务商额度。").pack(anchor="w")
        entries = {}
        for name, label, url in (
            ("TRIP_QWEN_API_KEY", "百炼 · 北京地域通用 API Key", QWEN_KEYS),
            ("TRIP_AMAP_API_KEY", "高德 · Web 服务 Key", AMAP_KEYS),
        ):
            ttk.Button(form, text="查看申请步骤 · " + label,
                       command=lambda link=url: webbrowser.open(link)).pack(fill="x", pady=(14, 4))
            entry = ttk.Entry(form, show="*", width=46)
            entry.pack(fill="x")
            entries[name] = entry

        def submit():
            values = {key: entry.get().strip() for key, entry in entries.items()}
            if not all(values.values()) or any(len(v.split()) != 1 for v in values.values()):
                messagebox.showerror(APP_TITLE, "请填写两项密钥，检查是否含有空格。", parent=dialog)
                return
            try:
                save_keys(ENV, values)
            except LaunchError as error:
                messagebox.showerror(APP_TITLE, str(error), parent=dialog)
                return
            dialog.destroy()
            self.start(True)

        ttk.Button(form, text="保存并打开", command=submit).pack(fill="x", pady=(18, 0))

    def start(self, live):
        self.actions.pack_forget()
        self.status.config(text="正在启动，请稍候…")
        self.stop.clear()

        def launch():
            try:
                serve(live=live, open_browser=False, ready=self.events.put, stop=self.stop)
            except Exception:
                self.events.put("启动失败，请检查本机权限或密钥设置后重试。")

        self.worker = Thread(target=launch)
        self.worker.start()

    def finish(self):
        self.stop.set()
        self.status.config(text="正在停止服务…")
        self.control.pack_forget()

    def close(self):
        self.closing = True
        self.finish()

    def poll(self):
        if not self.events.empty():
            result = self.events.get()
            if result.startswith("http://127.0.0.1:") and not self.stop.is_set():
                self.url = result
                self.status.config(text="服务已启动，请保留此窗口。\n" + result)
                self.control.config(text="停止服务，返回首页")
                self.control.pack(fill="x", pady=6)
                self.reopen = ttk.Button(self.root, text="重新打开页面",
                                         command=lambda: webbrowser.open(self.url))
                self.reopen.pack(pady=(0, 16))
                webbrowser.open(result)
            elif not self.stop.is_set():
                messagebox.showerror(APP_TITLE, result)
        if not self.worker or not self.worker.is_alive():
            if self.closing:
                self.root.destroy()
                return
            if self.worker:
                if self.url:
                    self.reopen.destroy()
                    self.url = None
                self.control.pack_forget()
                self.actions.pack(fill="x")
                self.status.config(text="选择使用方式")
                self.worker = None
        self.root.after(150, self.poll)


if __name__ == "__main__":
    root = tk.Tk()
    desktop = Desktop(root)
    desktop.button("更换密钥", desktop.settings)
    root.mainloop()
