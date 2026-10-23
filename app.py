"""Windows desktop application. Run with --demo for a mutation-free preview."""
from __future__ import annotations
import argparse
import ctypes
from datetime import datetime
import json
import os
from pathlib import Path
import queue
import sys
import tempfile
import threading
import time
import traceback
import tkinter as tk
from tkinter import ttk, messagebox, filedialog
import webbrowser

from core import (APP_NAME, VERSION, Store, Winget, inventory, official_links, notification_delta,
                  now, demo_scan, diagnostic_files, export_diagnostics, BackendError,
                  record_failure, failure_text)

BG = "#f4f6fa"
WHITE = "#ffffff"
INK = "#16223b"
MUTED = "#63718a"
BLUE = "#245be8"
NAV = "#111f38"
LINE = "#e0e6f0"
GREEN = "#157552"


def asset(name):
    return Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent)) / name


def friendly_time(value):
    if not value:
        return "검사 기록 없음"
    try:
        return datetime.fromisoformat(value).astimezone().strftime("%m월 %d일 %H:%M")
    except (ValueError, TypeError):
        return str(value)


class Application(tk.Tk):
    def __init__(self, store, instance=None, background=False, demo=False, quit_after=None):
        super().__init__()
        self.store, self.instance, self.demo = store, instance, demo
        self.settings = store.settings()
        self.scan_state = demo_scan() if demo else store.read("scan", {}) or {}
        self.winget = Winget(store)
        self.events = queue.Queue()
        self.busy = False
        self.installing = False
        self.stop_queue = threading.Event()
        self.selected = set()
        self.results = {}
        self.current_page = "updates"
        self.next_scan = time.monotonic() + 30
        self.shutdown = False
        self.tray = None
        self.details_cache = {}
        self.icon_requests = queue.Queue()
        self.icon_pending = set()
        self.icon_images = {}
        self.row_images = {}
        self.program_icon_items = {}
        self.title(APP_NAME + (" · 미리보기" if demo else ""))
        self.geometry("1220x810")
        self.minsize(1040, 700)
        self.configure(bg=BG)
        self.option_add("*Font", ("Malgun Gothic", 10))
        try:
            self.iconbitmap(str(asset("app.ico")))
        except tk.TclError:
            pass
        self.configure_styles()
        self.fallback_icon = self.make_fallback_icon()
        threading.Thread(target=self.icon_worker, daemon=True, name="local-app-icons").start()
        self.create_layout()
        self.protocol("WM_DELETE_WINDOW", self.close_window)
        self.report_callback_exception = self.tk_error
        if not demo:
            try:
                from native import Tray
                self.tray = Tray(lambda action: self.events.put(("tray", action)), asset("app.ico"))
                if not self.tray.available:
                    self.store.log.error("Tray unavailable: %s", self.tray.error)
            except Exception:
                self.store.log.exception("Tray initialization failed")
        self.show_page("updates")
        if background and self.tray and self.tray.available:
            self.withdraw()
        if not demo:
            active = store.read("active-install", {})
            if active:
                active.update(time=now(), status="이전 설치 확인 필요",
                              message="지난 실행에서 설치 결과를 기록하지 못했습니다. 실제 버전과 재부팅 상태를 확인하세요.")
                store.history(active)
                store.write("active-install", {})
            if background:
                self.after(30000, lambda: self.start_scan(automatic=True) if self.settings["background"] else None)
            elif self.settings["check_on_launch"]:
                self.after(700, self.start_scan)
        self.after(150, self.poll)
        if quit_after:
            self.after(int(quit_after * 1000), self.quit_app)

    def configure_styles(self):
        style = ttk.Style(self)
        style.theme_use("clam")
        style.configure("TFrame", background=BG)
        style.configure("Card.TFrame", background=WHITE)
        style.configure("TLabel", background=BG, foreground=INK, font=("Malgun Gothic", 10))
        style.configure("TButton", font=("Malgun Gothic", 10), padding=(13, 8), background=WHITE,
                        foreground=INK, bordercolor=LINE, relief="flat")
        style.map("TButton", background=[("active", "#edf2ff")], foreground=[("disabled", "#9ca6b7")])
        style.configure("Primary.TButton", foreground=WHITE, background=BLUE, bordercolor=BLUE)
        style.map("Primary.TButton", background=[("active", "#1849c9"), ("disabled", "#a6b9ee")],
                  foreground=[("disabled", WHITE)])
        style.configure("Treeview", background=WHITE, fieldbackground=WHITE, foreground=INK,
                        rowheight=35, borderwidth=0, font=("Malgun Gothic", 10))
        style.configure("Treeview.Heading", background="#edf1f8", foreground=MUTED,
                        font=("Malgun Gothic", 9, "bold"), padding=(8, 9), relief="flat")
        style.map("Treeview", background=[("selected", "#e4edff")], foreground=[("selected", INK)])
        style.configure("TCheckbutton", background=BG, foreground=INK, padding=5)
        style.configure("TCombobox", padding=7)
        style.configure("TNotebook", background=BG, borderwidth=0)
        style.configure("TNotebook.Tab", padding=(16, 9), font=("Malgun Gothic", 10))
        style.configure("Horizontal.TProgressbar", background=BLUE, troughcolor=LINE, borderwidth=0)
        # These are flat lists. Remove the empty expand-arrow area before icons.
        style.layout("Treeview.Item", [("Treeitem.padding", {"sticky": "nswe", "children": [
            ("Treeitem.image", {"side": "left", "sticky": ""}),
            ("Treeitem.text", {"side": "left", "sticky": ""})]})])

    def make_fallback_icon(self):
        icon = tk.PhotoImage(master=self, width=24, height=24)
        icon.put(WHITE, to=(0, 0, 24, 24))
        icon.put("#96a5bc", to=(3, 3, 21, 21))
        icon.put("#edf2fa", to=(4, 7, 20, 20))
        icon.put("#b8c6da", to=(7, 10, 17, 12))
        icon.put("#b8c6da", to=(7, 15, 15, 17))
        return icon

    def icon_worker(self):
        try:
            from app_icons import IconCatalog
            catalog = IconCatalog(self.store.root / "icons")
            catalog.add_programs((self.scan_state.get("inventory") or {}).get("programs", []))
            while not self.shutdown:
                try:
                    key = self.icon_requests.get(timeout=1)
                except queue.Empty:
                    continue
                try:
                    if key[0] == "::inventory::":
                        catalog.add_programs(key[1])
                        continue
                    png = catalog.resolve(*key)
                    if png:
                        self.events.put(("icon_ready", (key, png)))
                except Exception:
                    self.store.log.exception("Could not read local icon: %s", key)
        except Exception:
            self.store.log.exception("Local icon catalog unavailable; using generic icons")

    def program_image(self, name, package_id="", checked=None):
        key = (name, package_id)
        if key not in self.icon_pending:
            self.icon_pending.add(key)
            self.icon_requests.put(key)
        icon = self.icon_images.get(key, self.fallback_icon)
        cache_key = (key, checked, str(icon))
        if cache_key not in self.row_images:
            offset = 28 if checked is not None else 0
            image = tk.PhotoImage(master=self, width=offset + 29, height=26)
            image.put(WHITE, to=(0, 0, offset + 29, 26))
            image.tk.call(str(image), "copy", str(icon), "-to", offset + 1, 1)
            if checked is not None:
                image.put(BLUE if checked else "#8794aa", to=(4, 5, 21, 22))
                image.put(BLUE if checked else WHITE, to=(5, 6, 20, 21))
                if checked:
                    for x, y in [(7, 12), (8, 13), (9, 14), (10, 15), (11, 14), (12, 13),
                                 (13, 12), (14, 11), (15, 10), (16, 9), (17, 8)]:
                        image.put(WHITE, to=(x, y, x + 2, y + 2))
            self.row_images[cache_key] = image
        return self.row_images[cache_key]

    def program_tree(self, parent, headings, widths, checkbox=False):
        tree = self.tree(parent, headings, widths)
        tree.configure(show="tree headings")
        tree.heading("#0", text="선택 / 프로그램" if checkbox else "프로그램")
        tree.column("#0", width=360, minwidth=200, stretch=True)
        for col in tree["columns"]:
            tree.column(col, stretch=False)
        return tree

    def create_layout(self):
        self.sidebar = tk.Frame(self, bg=NAV, width=250)
        self.sidebar.pack(side="left", fill="y")
        self.sidebar.pack_propagate(False)
        tk.Label(self.sidebar, text="PC UPDATE", bg=NAV, fg=WHITE,
                 font=("Malgun Gothic", 16, "bold")).pack(anchor="w", padx=22, pady=(30, 0))
        tk.Label(self.sidebar, text="MANAGER  /  " + VERSION, bg=NAV, fg="#91a5c7",
                 font=("Malgun Gothic", 9)).pack(anchor="w", padx=24, pady=(2, 27))
        self.nav_buttons = {}
        for key, title in [("updates", "업데이트"), ("hardware", "내 PC · 드라이버"),
                           ("programs", "설치된 프로그램"), ("history", "설치 기록"),
                           ("settings", "설정"), ("logs", "로그 · 문제 해결")]:
            button = tk.Button(self.sidebar, text=title, anchor="w", command=lambda k=key: self.show_page(k),
                               font=("Malgun Gothic", 11), bg=NAV, fg="#bac7dc", activebackground="#243b60",
                               activeforeground=WHITE, relief="flat", bd=0, padx=23, pady=13, cursor="hand2")
            button.pack(fill="x", padx=10, pady=2)
            self.nav_buttons[key] = button
        tk.Label(self.sidebar, text="선택해서 설치하고\n결과까지 확인하세요.", justify="left", bg=NAV,
                 fg="#91a5c7", font=("Malgun Gothic", 10)).pack(side="bottom", anchor="w", padx=24, pady=27)
        self.main = tk.Frame(self, bg=BG)
        self.main.pack(side="left", fill="both", expand=True, padx=28, pady=23)
        top = tk.Frame(self.main, bg=BG)
        top.pack(fill="x", pady=(0, 8))
        self.heading = tk.Label(top, text="", bg=BG, fg=INK, font=("Malgun Gothic", 23, "bold"), anchor="w")
        self.heading.pack(side="left")
        self.scan_button = ttk.Button(top, text="지금 검사", style="Primary.TButton", command=self.start_scan)
        self.scan_button.pack(side="right")
        self.subtitle = tk.Label(self.main, text="", bg=BG, fg=MUTED, anchor="w", justify="left")
        self.subtitle.pack(fill="x", pady=(0, 17))
        self.content = tk.Frame(self.main, bg=BG)
        self.content.pack(fill="both", expand=True)
        footer = tk.Frame(self.main, bg=BG)
        footer.pack(side="bottom", fill="x", pady=(12, 0), before=self.content)
        self.progress = ttk.Progressbar(footer, mode="indeterminate", length=100)
        self.progress.pack(side="right", padx=(10, 0))
        self.status_var = tk.StringVar(value="미리보기 · 설치와 시스템 변경이 비활성화되어 있습니다." if self.demo else "준비됨 · 자동 설치하지 않습니다.")
        tk.Label(footer, textvariable=self.status_var, anchor="w", bg=BG, fg=MUTED,
                 font=("Malgun Gothic", 9), wraplength=720).pack(side="left", fill="x", expand=True)

    def tk_error(self, exc_type, value, tb):
        self.store.log.error("GUI error", exc_info=(exc_type, value, tb))
        messagebox.showerror("오류", "화면 처리 중 오류가 발생했습니다. 로그에서 자세한 내용을 확인하세요.\n\n" + str(value), parent=self)

    def show_page(self, page):
        self.current_page = page
        self.program_icon_items = {}
        for widget in self.content.winfo_children():
            widget.destroy()
        for key, button in self.nav_buttons.items():
            button.configure(bg="#243b60" if key == page else NAV, fg=WHITE if key == page else "#bac7dc")
        titles = {"updates": ("업데이트", "필요한 항목을 선택하세요. 선택한 프로그램만 순서대로 설치합니다."),
                  "hardware": ("내 PC · 드라이버", "현재 장치 정보를 확인하고 공식 도구에서 호환 드라이버를 확인하세요."),
                  "programs": ("설치된 프로그램", "Windows 설치 목록과 Store / MSIX 앱 목록입니다. 포터블 앱은 누락될 수 있습니다."),
                  "history": ("설치 기록", "설치 결과와 설치 후 버전, 실패 원인을 확인하세요."),
                  "settings": ("설정", "자동 검사 · 알림 · 로그인 시 자동 실행을 각각 설정할 수 있습니다."),
                  "logs": ("로그 · 문제 해결", "오류 내용을 확인하고 개인 경로를 가린 진단 파일을 저장하세요.")}
        self.heading.config(text=titles[page][0])
        self.subtitle.config(text=titles[page][1])
        getattr(self, "page_" + page)()

    def label(self, parent, text, muted=False, **kwargs):
        options = dict(text=text, bg=parent.cget("bg"), fg=MUTED if muted else INK, anchor="w", justify="left")
        options.update(kwargs)
        return tk.Label(parent, **options)

    def banner(self, text, error=False):
        frame = tk.Frame(self.content, bg="#fff0ed" if error else "#eaf0ff")
        frame.pack(fill="x", pady=(0, 12))
        tk.Label(frame, text=text, bg=frame.cget("bg"), fg="#9a351f" if error else "#244b99",
                 justify="left", anchor="w", wraplength=870, padx=14, pady=10).pack(fill="x")

    def tree(self, parent, columns, widths, height=None):
        frame = tk.Frame(parent, bg=WHITE)
        frame.pack(fill="both", expand=True)
        tree = ttk.Treeview(frame, columns=list(range(len(columns))), show="headings", selectmode="extended",
                            height=height or 6)
        for index, (heading, width) in enumerate(zip(columns, widths)):
            tree.heading(str(index), text=heading)
            tree.column(str(index), width=width, minwidth=45, stretch=index == 1)
        vs = ttk.Scrollbar(frame, orient="vertical", command=tree.yview)
        hs = ttk.Scrollbar(frame, orient="horizontal", command=tree.xview)
        tree.configure(yscrollcommand=vs.set, xscrollcommand=hs.set)
        tree.grid(row=0, column=0, sticky="nsew")
        vs.grid(row=0, column=1, sticky="ns")
        hs.grid(row=1, column=0, sticky="ew")
        frame.rowconfigure(0, weight=1)
        frame.columnconfigure(0, weight=1)
        tree.tag_configure("ignored", foreground="#9b7380")
        tree.tag_configure("failure", foreground="#ac3e29")
        tree.tag_configure("success", foreground=GREEN)
        return tree

    def page_updates(self):
        error = self.scan_state.get("software_error")
        if error:
            self.banner("업데이트 검사 실패 · 이전 목록은 참고용입니다. 설치하려면 다시 검사하세요.\n" + error[:260], True)
        elif self.demo:
            self.banner("미리보기 데이터입니다. 체크박스와 화면을 살펴볼 수 있으며 실제 설치는 실행되지 않습니다.")
        cards = tk.Frame(self.content, bg=BG)
        cards.pack(fill="x", pady=(0, 15))
        updates = self.scan_state.get("updates", [])
        ignored = {x.casefold() for x in self.settings["ignored"]}
        for title, value, note in [("업데이트 후보", str(len(updates)), "WinGet 지원 프로그램"),
                                   ("알림 · 설치 제외", str(sum(p["id"].casefold() in ignored for p in updates)), "제외 설정은 이 앱에 적용"),
                                   ("마지막 정상 검사", friendly_time(self.scan_state.get("software_time")), "최신 여부는 검사 시점 기준")]:
            card = tk.Frame(cards, bg=WHITE, padx=16, pady=13)
            card.pack(side="left", fill="both", expand=True, padx=(0, 9))
            self.label(card, title, muted=True, font=("Malgun Gothic", 9)).pack(anchor="w")
            self.label(card, value, font=("Malgun Gothic", 18, "bold")).pack(anchor="w", pady=5)
            self.label(card, note, muted=True, font=("Malgun Gothic", 8)).pack(anchor="w")
        tools = tk.Frame(self.content, bg=BG)
        tools.pack(fill="x", pady=(0, 9))
        for title, command in [("전체 선택", lambda: self.select_all(True)), ("선택 해제", lambda: self.select_all(False)),
                               ("선택 행 제외 / 해제", self.toggle_ignored), ("변경 내용 · 출처", self.show_details)]:
            ttk.Button(tools, text=title, command=command).pack(side="left", padx=(0, 6))
        self.update_tree = self.program_tree(self.content, ["현재 버전", "업데이트 버전", "상태"], [135, 140, 165], checkbox=True)
        for p in updates:
            is_ignored = p["id"].casefold() in ignored
            status = self.results.get(p["id"], "제외됨" if is_ignored else "설치 가능")
            self.update_tree.insert("", "end", iid=p["id"], text=p["name"],
                                    image=self.program_image(p["name"], p["id"], p["id"] in self.selected),
                                    values=(p["current"], p["latest"], status), tags=("ignored",) if is_ignored else ())
        self.update_tree.bind("<Button-1>", self.toggle_click)
        self.update_tree.bind("<space>", self.toggle_focused)
        self.update_tree.bind("<Double-1>", lambda event: self.show_details() if not self.checkbox_hit(event) else None)
        bottom = tk.Frame(self.content, bg=BG)
        bottom.pack(side="bottom", fill="x", pady=(12, 0), before=self.update_tree.master)
        self.selection_var = tk.StringVar()
        tk.Label(bottom, textvariable=self.selection_var, bg=BG, fg=MUTED).pack(side="left")
        self.install_button = ttk.Button(bottom, text="선택 항목 업데이트", style="Primary.TButton", command=self.review_install)
        self.install_button.pack(side="right")
        self.stop_button = ttk.Button(bottom, text="남은 설치 중단", command=self.stop_remaining)
        self.stop_button.pack(side="right", padx=8)
        self.refresh_selection()
        if not updates:
            if error:
                self.status_var.set("검사에 실패했습니다. '업데이트 없음'으로 판단하지 않았습니다.")
            elif self.scan_state.get("software_time"):
                self.status_var.set("WinGet 지원 항목에서 업데이트를 찾지 못했습니다. 드라이버와 미지원 앱은 별도 확인하세요.")
            else:
                self.status_var.set("검사를 시작하면 업데이트 가능한 프로그램이 표시됩니다.")

    def refresh_selection(self):
        if self.current_page != "updates":
            return
        rows = {p["id"]: p for p in self.scan_state.get("updates", [])}
        ignored = {x.casefold() for x in self.settings["ignored"]}
        self.selected &= set(rows)
        self.selected = {x for x in self.selected if x.casefold() not in ignored}
        for iid in self.update_tree.get_children():
            package = rows[iid]
            self.update_tree.item(iid, image=self.program_image(package["name"], iid, iid in self.selected))
            if iid in self.results:
                self.update_tree.set(iid, "2", self.results[iid])
        self.selection_var.set(f"{len(self.selected)}개 선택 · 설치 전 목록을 한 번 더 확인합니다.")
        allowed = bool(self.selected) and not self.busy and not self.demo and not self.scan_state.get("software_error")
        self.install_button.configure(state="normal" if allowed else "disabled")
        self.stop_button.configure(state="normal" if self.installing and not self.stop_queue.is_set() else "disabled")

    def checkbox_hit(self, event):
        iid = self.update_tree.identify_row(event.y)
        if iid and self.update_tree.identify_column(event.x) == "#0":
            box = self.update_tree.bbox(iid, "#0")
            return bool(box and 0 <= event.x - box[0] <= 27)
        return False

    def toggle_click(self, event):
        if self.checkbox_hit(event):
            self.toggle_id(self.update_tree.identify_row(event.y))

    def toggle_focused(self, event=None):
        iid = self.update_tree.focus()
        if iid:
            self.toggle_id(iid)
        return "break"

    def toggle_id(self, iid):
        if self.installing or iid.casefold() in {x.casefold() for x in self.settings["ignored"]}:
            return
        if iid in self.selected:
            self.selected.remove(iid)
        else:
            self.selected.add(iid)
        self.refresh_selection()

    def select_all(self, enabled):
        if self.installing:
            return
        ignored = {x.casefold() for x in self.settings["ignored"]}
        self.selected = {p["id"] for p in self.scan_state.get("updates", []) if p["id"].casefold() not in ignored} if enabled else set()
        self.refresh_selection()

    def toggle_ignored(self):
        if self.installing:
            return
        focused = self.update_tree.selection()
        if not focused:
            messagebox.showinfo("제외 설정", "프로그램 이름을 눌러 행을 선택한 뒤 사용하세요.", parent=self)
            return
        ignored = {x.casefold() for x in self.settings["ignored"]}
        remove = all(i.casefold() in ignored for i in focused)
        for iid in focused:
            if remove:
                ignored.discard(iid.casefold())
            else:
                ignored.add(iid.casefold())
                self.selected.discard(iid)
        self.settings = self.store.update_settings(ignored=sorted(ignored))
        self.show_page("updates")

    def show_details(self):
        selection = self.update_tree.selection()
        if not selection:
            messagebox.showinfo("상세 정보", "프로그램 이름을 눌러 행을 선택하세요.", parent=self)
            return
        package = next((p for p in self.scan_state.get("updates", []) if p["id"] == selection[0]), None)
        if not package:
            return
        dialog = tk.Toplevel(self)
        dialog.title(package["name"] + " · 변경 내용 / 출처")
        dialog.geometry("850x650")
        dialog.configure(bg=BG)
        self.label(dialog, f"{package['name']}   {package['current']} → {package['latest']}", font=("Malgun Gothic", 14, "bold"), padx=20, pady=18).pack(fill="x")
        self.label(dialog, "WinGet 배포 정보입니다. 변경 내용이 제공되지 않은 경우 확인할 수 없습니다.", muted=True, padx=20).pack(fill="x")
        text = self.textbox(dialog)
        text.insert("end", "공식 배포 정보 조회 중…")
        def worker():
            try:
                output = "미리보기에서는 배포 정보를 조회하지 않습니다." if self.demo else self.winget.details(package)
                self.details_cache[package["id"]] = output
            except Exception as exc:
                output = "상세 정보 조회 실패\n" + str(exc)
            self.events.put(("details", (text, output)))
        threading.Thread(target=worker, daemon=True).start()
        ttk.Button(dialog, text="선택한 HTTPS 주소 열기", command=lambda: self.open_selected_url(text)).pack(pady=10)

    def open_selected_url(self, text):
        import re
        try:
            selected = text.get("sel.first", "sel.last").strip()
        except tk.TclError:
            messagebox.showinfo("주소 열기", "본문에서 HTTPS 주소 전체를 선택한 뒤 누르세요.", parent=text.winfo_toplevel())
            return
        if re.fullmatch(r"https://[^\s<>\"']+", selected):
            webbrowser.open(selected)

    def review_install(self):
        if self.busy or self.scan_state.get("software_error"):
            return
        try:
            age = time.time() - datetime.fromisoformat(self.scan_state["software_time"]).timestamp()
        except (ValueError, KeyError, TypeError):
            age = 86401
        if age > 86400:
            messagebox.showinfo("재검사 필요", "검사 기록이 오래됐습니다. 지금 검사한 뒤 다시 선택하세요.", parent=self)
            return
        packages = [dict(p) for p in self.scan_state.get("updates", []) if p["id"] in self.selected]
        if not packages:
            return
        dialog = tk.Toplevel(self)
        self.review_dialog = dialog
        dialog.title("선택한 업데이트 확인")
        width = min(900, max(660, self.winfo_screenwidth() - 100))
        height = min(740, max(550, self.winfo_screenheight() - 140))
        dialog.geometry(f"{width}x{height}")
        dialog.minsize(660, 550)
        dialog.configure(bg=BG)
        dialog.transient(self)
        dialog.grab_set()
        dialog.columnconfigure(0, weight=1)
        dialog.rowconfigure(1, weight=1, minsize=65)
        self.label(dialog, f"선택한 {len(packages)}개 항목을 업데이트합니다", font=("Malgun Gothic", 16, "bold"),
                   padx=20, pady=16).grid(row=0, column=0, sticky="ew")
        listing = tk.Frame(dialog, bg=WHITE)
        listing.grid(row=1, column=0, sticky="nsew", padx=20, pady=(0, 8))
        text = tk.Text(listing, height=4, bg=WHITE, fg=INK, relief="flat", wrap="word", padx=12, pady=10)
        scrollbar = ttk.Scrollbar(listing, command=text.yview)
        text.configure(yscrollcommand=scrollbar.set)
        scrollbar.pack(side="right", fill="y")
        text.pack(fill="both", expand=True)
        text.insert("end", "\n".join(f"• {p['name']}\n   {p['current']} → {p['latest']}\n   {p['id']} / winget\n" for p in packages))
        text.configure(state="disabled")
        note = ("선택한 프로그램과 필요한 구성 요소를 WinGet으로 설치합니다. 설치창·관리자 권한 요청이 나타날 수 있습니다.\n"
                "작업을 저장하세요. 앱은 프로그램을 강제 종료하거나 자동 재부팅하지 않습니다.\n"
                "라이선스·변경 내용은 업데이트 목록의 '변경 내용 · 출처'에서 확인하세요.")
        note_label = self.label(dialog, note, muted=True, padx=20, pady=10, wraplength=width-50, font=("Malgun Gothic", 9))
        note_label.grid(row=2, column=0, sticky="ew")
        # Reserve the action area first. Only the package list expands/shrinks.
        footer = tk.Frame(dialog, bg=BG)
        footer.grid(row=3, column=0, sticky="ew", padx=20, pady=(4, 16))
        footer.columnconfigure(0, weight=1)
        accepted = tk.BooleanVar(value=False)
        checkbox = tk.Checkbutton(footer, text="선택 항목과 안내를 확인했고 해당 패키지 이용 약관에 동의합니다.", variable=accepted,
                                  bg=BG, fg=INK, activebackground=BG, anchor="w", justify="left", wraplength=width-65,
                                  command=lambda: install.configure(state="normal" if accepted.get() else "disabled"))
        checkbox.grid(row=0, column=0, sticky="ew", pady=(0, 12))
        buttons = tk.Frame(footer, bg=BG)
        buttons.grid(row=1, column=0, sticky="ew")
        install = ttk.Button(buttons, text="업데이트 시작", style="Primary.TButton", state="disabled",
                             command=lambda: (dialog.destroy(), self.begin_install(packages)))
        install.pack(side="right")
        ttk.Button(buttons, text="취소", command=dialog.destroy).pack(side="right", padx=8)
        dialog.start_button, dialog.accept_variable = install, accepted
        def resize(event):
            if event.widget is dialog:
                note_label.configure(wraplength=max(400, event.width-50))
                checkbox.configure(wraplength=max(400, event.width-65))
        dialog.bind("<Configure>", resize)

    def begin_install(self, packages):
        if self.busy or self.demo:
            return
        self.busy = self.installing = True
        self.stop_queue.clear()
        self.results = {p["id"]: "대기 중" for p in packages}
        self.set_busy_ui(True)
        self.refresh_selection()
        def worker():
            records = []
            for index, package in enumerate(packages):
                if self.stop_queue.is_set():
                    break
                self.events.put(("install_start", (package["id"], f"{index + 1}/{len(packages)} · {package['name']} 설치 중. 설치창 또는 권한 요청을 확인하세요.")))
                try:
                    record = self.winget.install(package)
                except Exception as exc:
                    self.store.log.exception("Install queue error")
                    record = {**package, "time": now(), "status": "실패", "message": str(exc), "after": "", "code": None}
                    self.store.history(record)
                records.append(record)
                self.events.put(("install_result", record))
                if record["status"] in ("재부팅 필요", "재부팅 후 확인 필요"):
                    self.stop_queue.set()
            done = {r["id"] for r in records}
            for package in packages:
                if package["id"] not in done:
                    self.events.put(("install_skipped", package["id"]))
            self.events.put(("install_done", records))
        threading.Thread(target=worker, daemon=True, name="install-queue").start()

    def stop_remaining(self):
        self.stop_queue.set()
        self.status_var.set("현재 설치가 끝나면 남은 항목을 중단합니다. 진행 중인 설치는 강제 종료하지 않습니다.")
        self.refresh_selection()

    def page_hardware(self):
        inv = self.scan_state.get("inventory") or {}
        if self.scan_state.get("inventory_error"):
            self.banner("PC 정보 조회 실패 · 이전 정보가 표시될 수 있습니다.\n" + self.scan_state["inventory_error"][:240], True)
        elif inv.get("warnings"):
            self.banner("일부 PC 정보를 읽지 못했습니다: " + " / ".join(inv["warnings"])[:300], True)
        self.label(self.content, "BIOS와 드라이버의 최신 여부는 공식 도구에서 확인합니다. 검색 숫자로 판정하거나 자동 설치하지 않습니다.", muted=True, wraplength=880).pack(anchor="w", pady=(0, 10))
        notebook = ttk.Notebook(self.content)
        notebook.pack(fill="both", expand=True)
        spec = tk.Frame(notebook, bg=WHITE, padx=18, pady=15)
        drivers = tk.Frame(notebook, bg=BG)
        support = tk.Frame(notebook, bg=BG)
        notebook.add(spec, text="PC 사양")
        notebook.add(drivers, text="설치된 드라이버")
        notebook.add(support, text="공식 업데이트 도구")
        text = tk.Text(spec, bg=WHITE, fg=INK, relief="flat", font=("Malgun Gothic", 11), wrap="word")
        text.pack(fill="both", expand=True)
        comp = inv.get("computer") or {}
        memory = comp.get("MemoryBytes")
        lines = [f"PC 모델    {comp.get('Manufacturer') or '확인 불가'}  {comp.get('Model') or ''}",
                 f"메모리      {int(memory) / 1024**3:.1f} GB" if memory else "메모리      확인 불가"]
        for key, title, fields in [("os", "Windows", ["Caption", "Version", "OSArchitecture"]),
                                    ("cpu", "CPU", ["Name"]), ("board", "메인보드", ["Manufacturer", "Product", "Version"]),
                                    ("bios", "BIOS", ["Manufacturer", "SMBIOSBIOSVersion"]),
                                    ("gpus", "그래픽카드", ["Name", "DriverVersion"]), ("disks", "저장장치", ["Model", "InterfaceType"])]:
            for item in inv.get(key, []):
                lines.append(title + "\n" + "  ".join(str(item.get(f) or "") for f in fields))
        text.insert("end", "\n\n".join(lines))
        text.configure(state="disabled")
        tree = self.tree(drivers, ["장치", "제조사", "현재 버전", "클래스", "INF"], [290, 140, 160, 100, 130])
        for driver in inv.get("drivers", []):
            tree.insert("", "end", values=tuple(driver.get(key) or "" for key in ["DeviceName", "DriverProviderName", "DriverVersion", "DeviceClass", "InfName"]))
        tree.bind("<Double-1>", lambda e: self.driver_detail(tree, inv))
        links = official_links(inv)
        linktree = self.tree(support, ["장치 / 모델", "현재 정보", "공식 도구"], [330, 230, 270])
        for index, item in enumerate(links):
            linktree.insert("", "end", iid=str(index), values=(item["device"], item["current"], item["title"]))
        def open_link():
            ids = linktree.selection()
            if ids:
                webbrowser.open(links[int(ids[0])]["url"])
        linktree.bind("<Double-1>", lambda e: open_link())
        row = tk.Frame(support, bg=BG)
        row.pack(side="bottom", fill="x", pady=12, before=linktree.master)
        ttk.Button(row, text="선택한 공식 페이지 열기", command=open_link).pack(side="left")
        ttk.Button(row, text="Windows Update 열기", command=lambda: os.startfile("ms-settings:windowsupdate")).pack(side="left", padx=8)
        self.label(support, "노트북·완제품은 PC 제조사 드라이버를 우선 확인하세요. BIOS는 모델과 보드 리비전 확인이 필요합니다.", muted=True, wraplength=870).pack(side="bottom", anchor="w", pady=(0, 10), before=linktree.master)

    def driver_detail(self, tree, inv):
        selected = tree.selection()
        if not selected:
            return
        index = tree.index(selected[0])
        data = inv.get("drivers", [])[index]
        dialog = tk.Toplevel(self)
        dialog.title("장치 식별 정보")
        dialog.geometry("800x450")
        dialog.configure(bg=BG)
        text = self.textbox(dialog)
        text.insert("end", json.dumps(data, ensure_ascii=False, indent=2))
        text.configure(state="disabled")

    def page_programs(self):
        programs = (self.scan_state.get("inventory") or {}).get("programs", [])
        row = tk.Frame(self.content, bg=BG)
        row.pack(fill="x", pady=(0, 12))
        search = tk.StringVar()
        self.label(row, f"{len(programs)}개 감지  ·  검색", muted=True).pack(side="left", padx=(0, 12))
        ttk.Entry(row, textvariable=search, width=40).pack(side="left", fill="x", expand=True)
        tree = self.program_tree(self.content, ["현재 버전", "게시자", "설치 종류"], [160, 250, 130])
        self.program_list_tree = tree
        def render(*args):
            tree.delete(*tree.get_children())
            query = search.get().casefold()
            self.program_icon_items = {}
            for index, item in enumerate(programs):
                if query in (str(item.get("Name")) + " " + str(item.get("Publisher"))).casefold():
                    name = item.get("Name") or "이름 확인 불가"
                    iid = str(index)
                    self.program_icon_items[iid] = (name, "")
                    tree.insert("", "end", iid=iid, text=name, image=self.program_image(name),
                                values=tuple(item.get(k) or "" for k in ["Version", "Publisher", "Kind"]))
        search.trace_add("write", render)
        render()
        self.label(self.content, "목록에 있는 모든 프로그램의 업데이트를 지원하는 것은 아닙니다. Store 앱은 Microsoft Store에서도 확인하세요.", muted=True, wraplength=880).pack(anchor="w", pady=10)

    def page_history(self):
        records = list(reversed(self.store.read("history", []) or []))
        tree = self.tree(self.content, ["일시", "프로그램", "결과", "설치 후 버전"], [145, 310, 180, 180])
        for index, item in enumerate(records):
            tag = "failure" if item["status"] == "실패" else "success" if item["status"] == "성공" else ""
            tree.insert("", "end", iid=str(index), values=(friendly_time(item.get("time")), item.get("name"), item.get("status"), item.get("after")), tags=(tag,))
        detail_frame = tk.Frame(self.content, bg=WHITE)
        detail_frame.pack(side="bottom", fill="x", pady=(12, 0), before=tree.master)
        details = tk.Text(detail_frame, height=10, relief="flat", bg=WHITE, fg=INK, font=("Malgun Gothic", 10), wrap="word", padx=12, pady=10)
        scrollbar = ttk.Scrollbar(detail_frame, command=details.yview)
        details.configure(yscrollcommand=scrollbar.set)
        scrollbar.pack(side="right", fill="y")
        details.pack(fill="both", expand=True)
        def select(event=None):
            ids = tree.selection()
            if not ids:
                return
            item = records[int(ids[0])]
            details.configure(state="normal")
            details.delete("1.0", "end")
            details.insert("end", f"{item.get('name')}  ·  {item.get('id')}\n"
                           f"{item.get('current')} → {item.get('latest')}  /  결과: {item.get('status')}\n\n")
            if item.get("status") == "실패":
                details.insert("end", failure_text(record_failure(item, self.store)))
            else:
                details.insert("end", f"{item.get('message', '')}\n설치 후 버전: {item.get('after') or '확인되지 않음'}")
            details.configure(state="disabled")
        tree.bind("<<TreeviewSelect>>", select)
        if records:
            tree.selection_set("0")
            select()

    def installation_result_dialog(self, records, summary):
        dialog = tk.Toplevel(self)
        dialog.title("업데이트 결과")
        dialog.geometry("850x650")
        dialog.minsize(660, 480)
        dialog.configure(bg=BG)
        dialog.transient(self)
        dialog.columnconfigure(0, weight=1)
        dialog.rowconfigure(1, weight=1)
        self.label(dialog, summary, font=("Malgun Gothic", 14, "bold"), padx=20, pady=16,
                   wraplength=790).grid(row=0, column=0, sticky="ew")
        frame = tk.Frame(dialog, bg=WHITE)
        frame.grid(row=1, column=0, sticky="nsew", padx=20)
        text = tk.Text(frame, wrap="word", bg=WHITE, fg=INK, bd=0, padx=12, pady=12)
        scroll = ttk.Scrollbar(frame, command=text.yview)
        text.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")
        text.pack(fill="both", expand=True)
        failures = [r for r in records if r.get("status") == "실패"]
        for record in failures:
            detail = record_failure(record, self.store)
            text.insert("end", f"{record['name']} · 실패\n{failure_text(detail)}\n\n" + "─" * 35 + "\n\n")
        if not failures:
            text.insert("end", "\n".join(f"{r['name']} · {r['status']}\n{r.get('message', '')}\n" for r in records))
        text.configure(state="disabled")
        ttk.Button(dialog, text="확인", style="Primary.TButton", command=dialog.destroy).grid(row=2, column=0, sticky="e", padx=20, pady=15)

    def page_settings(self):
        panel = tk.Frame(self.content, bg=BG)
        panel.pack(fill="both", expand=True)
        try:
            from native import startup_value, startup_command
            registered = startup_value()
            startup = bool(registered)
            current_path = registered == startup_command()
        except Exception:
            startup, current_path = False, True
        variables = {}
        options = [("startup", "Windows 로그인 시 자동 실행", startup, "이 앱의 자동 실행 등록만 변경합니다. 다음 로그인부터 적용됩니다."),
                   ("background", "백그라운드에서 주기적으로 검사", self.settings["background"], "트레이에서 실행 중일 때 검사합니다. 자동 설치는 하지 않습니다."),
                   ("notifications", "새 업데이트와 설치 결과 알림", self.settings["notifications"], "같은 버전은 반복해서 알리지 않습니다. Windows 알림 설정에 따라 표시되지 않을 수 있습니다."),
                   ("close_to_tray", "창을 닫으면 트레이에 유지", self.settings["close_to_tray"], "완전히 종료하려면 트레이 메뉴 또는 아래 '완전히 종료'를 사용하세요."),
                   ("check_on_launch", "창을 열어 실행할 때 바로 검사", self.settings["check_on_launch"], "자동 실행으로 시작하면 백그라운드 검사 설정에 따라 30초 뒤 검사합니다.")]
        for key, title, value, note in options:
            variable = tk.BooleanVar(value=value)
            variables[key] = variable
            ttk.Checkbutton(panel, text=title, variable=variable).pack(anchor="w", pady=(7, 0))
            self.label(panel, note, muted=True, font=("Malgun Gothic", 9), wraplength=860).pack(anchor="w", padx=28, pady=(0, 4))
        if not current_path:
            self.label(panel, "자동 실행 경로가 현재 EXE와 다릅니다. 설정을 저장하면 현재 위치로 갱신합니다.", fg="#a15020").pack(anchor="w", padx=28)
        row = tk.Frame(panel, bg=BG)
        row.pack(fill="x", pady=14)
        self.label(row, "자동 검사 주기").pack(side="left", padx=(5, 15))
        interval = tk.StringVar(value=str(self.settings["interval_minutes"]))
        ttk.Combobox(row, textvariable=interval, values=[30, 60, 180, 360, 720, 1440], width=10, state="readonly").pack(side="left")
        self.label(row, "분", muted=True).pack(side="left", padx=8)
        buttons = tk.Frame(panel, bg=BG)
        buttons.pack(fill="x", pady=12)
        def save():
            if self.demo:
                messagebox.showinfo("미리보기", "미리보기에서는 자동 실행이나 실제 설정을 변경하지 않습니다.", parent=self)
                return
            try:
                from native import set_startup
                set_startup(variables["startup"].get())
                changes = {k: v.get() for k, v in variables.items() if k != "startup"}
                changes["interval_minutes"] = int(interval.get())
                self.settings = self.store.update_settings(**changes)
                self.next_scan = time.monotonic() + self.settings["interval_minutes"] * 60
                self.status_var.set("설정을 저장했습니다. 자동 실행은 다음 로그인부터 적용됩니다.")
                messagebox.showinfo("저장 완료", "설정을 저장했습니다.\nWindows 작업 관리자에서 이 앱의 시작 항목을 별도로 차단했다면 확인하세요.", parent=self)
            except Exception as exc:
                self.store.log.exception("Settings save failed")
                messagebox.showerror("설정 저장 실패", str(exc), parent=self)
        ttk.Button(buttons, text="설정 저장", style="Primary.TButton", command=save).pack(side="left", padx=(5, 8))
        ttk.Button(buttons, text="알림 테스트", command=self.test_notification).pack(side="left", padx=4)
        ttk.Button(buttons, text="제외 목록 관리", command=self.manage_ignored).pack(side="left", padx=4)
        ttk.Button(buttons, text="완전히 종료", command=self.quit_app).pack(side="right")
        available = bool(self.tray and self.tray.available)
        text = f"트레이: {'실행 중' if available else '사용 불가 / 미리보기'}  ·  백그라운드 검사: {'켜짐' if self.settings['background'] else '꺼짐'}"
        self.label(panel, text, muted=True, pady=15).pack(anchor="w")
        old_startup = Path(os.environ.get("APPDATA", "")) / "Microsoft/Windows/Start Menu/Programs/Startup/PC_Update_Checker_Auto_Service.vbs"
        if old_startup.exists():
            self.label(panel, "기존 v0.5 자동 실행 항목이 남아 있습니다. 중복 검사를 피하려면 기존 프로그램에서 자동 실행을 해제하세요.", fg="#a15020", wraplength=870).pack(anchor="w")

    def manage_ignored(self):
        dialog = tk.Toplevel(self)
        dialog.title("알림 · 설치 제외 목록")
        dialog.geometry("600x420")
        dialog.configure(bg=BG)
        self.label(dialog, "선택 후 해제하면 다음 검사부터 다시 알림·설치 대상에 포함됩니다.", muted=True, padx=16, pady=16).pack(fill="x")
        listing = tk.Listbox(dialog, selectmode="extended", font=("Malgun Gothic", 11), bd=0)
        listing.pack(fill="both", expand=True, padx=16)
        for value in self.settings["ignored"]:
            listing.insert("end", value)
        def remove():
            selected = {listing.get(i) for i in listing.curselection()}
            self.settings = self.store.update_settings(ignored=[x for x in self.settings["ignored"] if x not in selected])
            dialog.destroy()
            self.status_var.set("제외 목록을 갱신했습니다.")
        ttk.Button(dialog, text="선택 항목 제외 해제", command=remove).pack(pady=14)

    def test_notification(self):
        if self.demo or not self.tray or not self.tray.available:
            messagebox.showinfo("알림", "트레이 알림을 사용할 수 없습니다. 앱 창은 계속 사용할 수 있습니다.", parent=self)
            return
        sent = self.tray.notify(APP_NAME, "알림 테스트입니다. 클릭하면 업데이트 목록이 열립니다.")
        self.status_var.set("Windows에 알림을 요청했습니다. 집중 지원·알림 설정에 따라 표시가 제한될 수 있습니다." if sent else "알림 요청에 실패했습니다. 로그를 확인하세요.")

    def textbox(self, parent, height=None):
        frame = tk.Frame(parent, bg=WHITE)
        frame.pack(fill="both", expand=True, padx=16, pady=12)
        text = tk.Text(frame, bg=WHITE, fg=INK, relief="flat", wrap="word", font=("Malgun Gothic", 10),
                       padx=12, pady=12, height=height or 15)
        scroll = ttk.Scrollbar(frame, command=text.yview)
        text.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")
        text.pack(fill="both", expand=True)
        return text

    def page_logs(self):
        tools = tk.Frame(self.content, bg=BG)
        tools.pack(fill="x", pady=(0, 10))
        ttk.Button(tools, text="진단 파일 미리보기 · 저장", style="Primary.TButton", command=self.diagnostics_dialog).pack(side="left")
        ttk.Button(tools, text="로그 폴더 열기", command=lambda: os.startfile(self.store.root / "logs")).pack(side="left", padx=8)
        ttk.Button(tools, text="앱 설치 관리자 받기", command=lambda: webbrowser.open("https://apps.microsoft.com/detail/9nblggh4nns1")).pack(side="left")
        self.label(self.content, "로그는 PC에 저장됩니다. 서버 전송은 하지 않으며, 진단 ZIP을 저장해 지원 담당자에게 전달할 수 있습니다.", muted=True, wraplength=870).pack(anchor="w", pady=5)
        text = self.textbox(self.content)
        path = self.store.root / "logs/application.log"
        text.insert("end", path.read_text(encoding="utf-8", errors="replace")[-60000:] if path.exists() else "아직 오류 로그가 없습니다.")
        text.configure(state="disabled")

    def diagnostics_dialog(self):
        files = diagnostic_files(self.store)
        dialog = tk.Toplevel(self)
        dialog.title("진단 파일 미리보기")
        dialog.geometry("880x670")
        dialog.configure(bg=BG)
        self.label(dialog, "가려진 내용을 확인한 뒤 ZIP으로 저장하세요.", font=("Malgun Gothic", 14, "bold"), padx=18, pady=18).pack(fill="x")
        self.label(dialog, "개인 경로·이메일 등을 가렸습니다. 설치 로그에 다른 개인정보가 남을 수 있으므로 공유 전 내용을 확인하세요.\n전체 설치 프로그램 목록과 장치 ID는 기본 진단 파일에서 제외됩니다.", muted=True, padx=18, wraplength=830).pack(fill="x")
        names = list(files)
        selected = tk.StringVar(value=names[0])
        combo = ttk.Combobox(dialog, values=names, textvariable=selected, state="readonly")
        combo.pack(fill="x", padx=18, pady=(12, 0))
        text = self.textbox(dialog)
        def render(event=None):
            text.configure(state="normal")
            text.delete("1.0", "end")
            text.insert("end", files[selected.get()])
            text.configure(state="disabled")
        combo.bind("<<ComboboxSelected>>", render)
        render()
        def save():
            path = filedialog.asksaveasfilename(parent=dialog, title="진단 ZIP 저장", defaultextension=".zip",
                                               initialfile="PCUpdateManager-diagnostics-" + datetime.now().strftime("%Y%m%d-%H%M") + ".zip",
                                               filetypes=[("ZIP 파일", "*.zip")])
            if path:
                try:
                    export_diagnostics(self.store, path, files)
                    messagebox.showinfo("저장 완료", "진단 파일을 저장했습니다. 자동 전송하지 않았습니다.\n" + path, parent=dialog)
                except Exception as exc:
                    messagebox.showerror("저장 실패", str(exc), parent=dialog)
        ttk.Button(dialog, text="확인한 내용으로 ZIP 저장", style="Primary.TButton", command=save).pack(pady=12)

    def set_busy_ui(self, busy):
        self.scan_button.configure(state="disabled" if busy or self.demo else "normal")
        if busy:
            self.progress.start(12)
        else:
            self.progress.stop()
            self.progress["value"] = 0

    def start_scan(self, automatic=False):
        if self.busy or self.demo or self.shutdown:
            return
        self.busy = True
        self.set_busy_ui(True)
        self.refresh_selection()
        self.status_var.set("PC 정보와 업데이트 목록을 검사하고 있습니다…")
        previous = dict(self.scan_state)
        def worker():
            state = previous
            state["time"] = now()
            try:
                state["inventory"] = inventory()
                state["inventory_time"] = now()
                state["inventory_error"] = ""
            except Exception as exc:
                self.store.log.exception("Inventory scan failed")
                state["inventory_error"] = str(exc)
            self.events.put(("status", "WinGet에서 업데이트 가능한 프로그램을 확인하고 있습니다…"))
            try:
                state["updates"] = self.winget.scan()
                state["software_time"] = now()
                state["software_error"] = ""
            except Exception as exc:
                self.store.log.exception("Software scan failed")
                state["software_error"] = str(exc)
            try:
                self.store.write("scan", state)
            except Exception as exc:
                self.store.log.exception("Scan persistence failed")
                self.events.put(("status", "검사 결과를 저장하지 못했습니다: " + str(exc)))
            self.events.put(("scan_done", state))
        threading.Thread(target=worker, daemon=True, name="scan").start()

    def maybe_notify(self):
        if self.scan_state.get("software_error") or not self.settings["notifications"]:
            return
        fresh, tokens = notification_delta(self.scan_state.get("updates", []), self.settings)
        if fresh and self.tray and self.tray.available:
            names = ", ".join(p["name"] for p in fresh[:3])
            sent = self.tray.notify(f"새 업데이트 {len(fresh)}개", names[:155] + "\n클릭해서 설치할 항목을 선택하세요.")
            if sent:
                self.settings = self.store.update_settings(notified=tokens)
            else:
                self.store.log.warning("Notification request failed")
        elif not fresh:
            self.settings = self.store.update_settings(notified=tokens)

    def poll(self):
        if self.shutdown:
            return
        try:
            if self.instance and self.instance.requested():
                self.show_window()
            while True:
                kind, data = self.events.get_nowait()
                if kind == "status":
                    self.status_var.set(data)
                elif kind == "icon_ready":
                    key, png = data
                    try:
                        icon = tk.PhotoImage(master=self, data=png, format="png")
                        scale = max(1, (max(icon.width(), icon.height()) + 23) // 24)
                        self.icon_images[key] = icon.subsample(scale, scale) if scale > 1 else icon
                        if self.current_page == "updates":
                            self.refresh_selection()
                        elif self.current_page == "programs":
                            for iid, icon_key in self.program_icon_items.items():
                                if icon_key == key and self.program_list_tree.exists(iid):
                                    self.program_list_tree.item(iid, image=self.program_image(*icon_key))
                    except tk.TclError:
                        self.store.log.exception("Could not display local program icon")
                elif kind == "scan_done":
                    self.scan_state = data
                    self.icon_requests.put(("::inventory::", (data.get("inventory") or {}).get("programs", [])))
                    self.icon_pending &= set(self.icon_images)
                    self.busy = False
                    self.results.clear()
                    self.next_scan = time.monotonic() + self.settings["interval_minutes"] * 60
                    self.set_busy_ui(False)
                    # Preserve settings drafts, dialogs, and history selections.
                    if self.current_page in ("updates", "hardware", "programs"):
                        self.show_page(self.current_page)
                    self.status_var.set("검사 실패 항목이 있습니다. 업데이트 화면과 로그를 확인하세요." if data.get("software_error") or data.get("inventory_error")
                                        else f"검사 완료 · 업데이트 후보 {len(data.get('updates', []))}개 · 자동 설치하지 않습니다.")
                    self.maybe_notify()
                elif kind == "details":
                    widget, output = data
                    if widget.winfo_exists():
                        widget.delete("1.0", "end")
                        widget.insert("end", output)
                        widget.configure(state="disabled")
                elif kind == "install_start":
                    package_id, status = data
                    self.results[package_id] = "설치 중"
                    self.status_var.set(status)
                    self.refresh_selection()
                elif kind == "install_result":
                    self.results[data["id"]] = data["status"]
                    self.selected.discard(data["id"])
                    self.refresh_selection()
                elif kind == "install_skipped":
                    self.results[data] = "중단됨 · 설치 안 함"
                    self.refresh_selection()
                elif kind == "install_done":
                    self.busy = self.installing = False
                    self.set_busy_ui(False)
                    self.refresh_selection()
                    summary = " / ".join(f"{status} {sum(r['status'] == status for r in data)}개" for status in dict.fromkeys(r["status"] for r in data)) or "설치한 항목이 없습니다."
                    self.status_var.set("설치 작업 종료 · " + summary + " · 설치 기록에서 확인하세요.")
                    if self.settings["notifications"] and self.tray:
                        self.tray.notify("업데이트 작업 결과", summary)
                    if self.current_page == "history":
                        self.show_page("history")
                    if self.state() != "withdrawn":
                        self.installation_result_dialog(data, summary)
                elif kind == "tray":
                    if data == "show":
                        self.show_window()
                    elif data == "scan":
                        self.start_scan()
                    elif data == "exit":
                        self.quit_app()
                    elif data == "tray_error":
                        self.store.log.error("Tray callback failed")
        except queue.Empty:
            pass
        except Exception:
            self.store.log.exception("Event dispatch error")
        if not self.shutdown:
            if self.settings["background"] and time.monotonic() >= self.next_scan and not self.busy:
                self.start_scan(automatic=True)
            self.after(150, self.poll)

    def show_window(self):
        self.deiconify()
        self.lift()
        self.focus_force()
        if self.current_page != "updates":
            self.show_page("updates")

    def close_window(self):
        if self.settings["close_to_tray"] and self.tray and self.tray.available:
            self.withdraw()
        else:
            self.quit_app()

    def quit_app(self):
        if self.installing:
            self.stop_queue.set()
            messagebox.showinfo("설치 진행 중", "현재 설치가 끝나기 전에는 종료할 수 없습니다.\n현재 설치 후 남은 항목은 중단합니다.", parent=self)
            return
        self.shutdown = True
        if self.tray:
            self.tray.close()
        self.destroy()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--background", action="store_true")
    parser.add_argument("--demo", action="store_true")
    parser.add_argument("--data-dir")
    parser.add_argument("--quit-after", type=float, help=argparse.SUPPRESS)
    parser.add_argument("--verify-runtime", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        pass
    if args.verify_runtime:
        import native
        # No registry or startup writes. Exercise 64-bit native callbacks and notification ABI.
        probe = native.Tray(lambda action: None, asset("app.ico"))
        result = {"version": VERSION, "tk": tk.TkVersion, "frozen": bool(getattr(sys, "frozen", False)),
                  "tray": bool(probe.available), "tray_error": probe.error, "nid_size": ctypes.sizeof(native.NID)}
        probe.close()
        if args.data_dir:
            root = Path(args.data_dir)
            root.mkdir(parents=True, exist_ok=True)
            (root / "runtime-check.json").write_text(json.dumps(result, indent=2), encoding="utf-8")
        return 0 if result["tray"] else 1
    temporary = tempfile.TemporaryDirectory(prefix="PCUpdateManager-preview-") if args.demo and not args.data_dir else None
    store = Store(args.data_dir or (temporary.name if temporary else None))
    instance = None
    try:
        if not args.demo:
            from native import SingleInstance
            instance = SingleInstance()
            if instance.existing:
                return 0
        app = Application(store, instance, args.background, args.demo, args.quit_after)
        app.mainloop()
        return 0
    except Exception:
        store.log.exception("Application startup failed")
        ctypes.windll.user32.MessageBoxW(None, "앱 시작에 실패했습니다.\n" + traceback.format_exc()[-1200:] + "\n로그: " + str(store.root / "logs"), APP_NAME, 0x10)
        return 1
    finally:
        if instance:
            instance.close()
        # Rotating log handlers may still hold files on Windows. Demo files live
        # under TEMP; no installed application data is modified in demo mode.
        if temporary:
            for handler in list(store.log.handlers):
                handler.close()
                store.log.removeHandler(handler)
            temporary.cleanup()


if __name__ == "__main__":
    raise SystemExit(main())
