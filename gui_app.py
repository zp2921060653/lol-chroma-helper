# -*- coding: utf-8 -*-
"""英雄联盟炫彩精粹助手：中文桌面图形界面（只读查询 + 用户勾选后逐件购买）。

所有游戏数据通过本机客户端官方 LCU 接口获取。购买复用 buyer.py 的逐单实时复核逻辑。
"""
from __future__ import annotations

import contextlib
import ctypes
import json
import os
import queue
import sys
import threading
import time
import traceback
from pathlib import Path


class _NullStream:
    """--windowed 打包后 stdout/stderr 为 None，供导入阶段安全使用。"""
    encoding = "utf-8"
    errors = "replace"

    def write(self, s):
        return len(s or "")

    def flush(self):
        pass

    def reconfigure(self, **kwargs):
        pass

    def isatty(self):
        return False

    def writable(self):
        return True


# buyer.py 在导入时调用 reconfigure，必须先替换。
if sys.stdout is None:
    sys.stdout = _NullStream()
if sys.stderr is None:
    sys.stderr = _NullStream()

import tkinter as tk
from tkinter import ttk, messagebox

import buyer as buyer_core
import gui_data
import lcu_client
from gui_logic import (
    SCOPE_ALL,
    SCOPE_ELIGIBLE,
    SCOPE_OWNED,
    SCOPE_OWNED_SKIN,
    SCOPES,
    filter_rows,
    format_wallet,
    normalize_selection,
    select_visible,
    deselect_visible,
    selection_summary,
    toggle_selection,
)

APP_TITLE = "英雄联盟 · 炫彩精粹助手"
APP_DIR = Path(sys.executable).resolve().parent if getattr(sys, "frozen", False) else Path(__file__).resolve().parent
RESOURCE_DIR = Path(getattr(sys, "_MEIPASS", APP_DIR))


def _choose_data_dir():
    """优先把日志/报告保存在程序旁（便携）；不可写时回退到用户本地目录。"""
    candidates = [APP_DIR]
    local_app = os.environ.get("LOCALAPPDATA")
    if local_app:
        candidates.append(Path(local_app) / "LoLChromaHelper")
    else:
        candidates.append(Path.home() / "LoLChromaHelper")
    for d in candidates:
        try:
            runs = d / "runs"
            runs.mkdir(parents=True, exist_ok=True)
            probe = d / ".lol_chroma_write_test"
            probe.write_text("ok", encoding="utf-8")
            probe.unlink()
            return d, runs
        except OSError:
            continue
    return APP_DIR, APP_DIR / "runs"


DATA_DIR, RUNS_DIR = _choose_data_dir()
# buyer.main 使用模块级 BASE / LOCK_FILE 决定默认目录和排他锁位置。
buyer_core.BASE = DATA_DIR
buyer_core.LOCK_FILE = DATA_DIR / ".buyer.lock"

# ---------------------------------------------------------------- 配色
BG = "#091322"
PANEL = "#0f1e33"
PANEL_LIGHT = "#152b46"
BORDER = "#223a57"
TABLE_BG = "#0b192c"
INPUT_BG = "#0a1525"
TEXT = "#e8e2d2"
MUTED = "#8ea4bd"
GOLD = "#c8aa6e"
GOLD_BRIGHT = "#e8d3a2"
BLUE = "#5ab9ff"
GREEN = "#56d6a0"
DANGER = "#ff7b7b"
WARN = "#ffbe6b"
FONT = "Microsoft YaHei UI" if os.name == "nt" else "TkDefaultFont"
MONO = "Consolas" if os.name == "nt" else "TkFixedFont"

SCOPE_HINTS = {
    SCOPE_ELIGIBLE: "仅显示经实时核验可买的未拥有炫彩：具备蓝色精粹单项报价，且原皮肤/英雄已拥有。",
    SCOPE_OWNED_SKIN: "查询你已拥有原皮肤的全部炫彩（包含已拥有与未拥有）；勾选「仅看未拥有」可查漏补缺。",
    SCOPE_ALL: "游戏目录中的全部炫彩，包含已拥有、当前不可购买以及没有蓝色精粹报价的条目。",
    SCOPE_OWNED: "仅显示你已拥有的炫彩皮肤。",
}

OUTCOME_LABELS = {
    "rejected_by_store_rpc": "商店后台拒绝（未成交、未扣款）",
    "already_owned_before_attempt": "下单前已拥有，已跳过",
    "skipped_revalidation": "下单前复核不通过，已跳过",
    "insufficient_funds": "蓝色精粹不足，已停止",
    "reserve_reached": "达到保留余额，已停止",
    "budget_reached": "达到本次花费上限，已停止",
    "uncertain_stop": "订单结果不确定，已停止（不会自动重试）",
    "failed_no_transaction": "下单未成交（未见到账/扣款）",
    "blocked_by_previous_uncertain": "此前有未确认订单，已跳过",
}


def _outcome_label(outcome):
    outcome = str(outcome or "")
    if outcome == "success":
        return "成功"
    if outcome in OUTCOME_LABELS:
        return OUTCOME_LABELS[outcome]
    if outcome.startswith("rejected_http_"):
        return "商店接口返回错误（未成交）"
    return outcome or "未知结果"


def _friendly_item_note(row):
    if row.get("eligible"):
        return "实时可购 · 仅买本炫彩"
    if row.get("owned"):
        return "库存已永久拥有"
    decision = row.get("decision")
    if decision == "no_single_ip_price":
        return "当前没有蓝色精粹单项报价"
    if decision == "catalog_requirement_missing":
        return "需先拥有对应原皮肤/英雄，不支持单独购买"
    if decision == "prerequisite_missing":
        return "需先拥有对应原皮肤/英雄"
    if decision == "expired":
        return "蓝色精粹限时报价已结束"
    if decision == "api_failed":
        return "资格查询失败，可稍后刷新重试"
    if decision == "ambiguous_ip_price":
        return "存在多个蓝粹报价，已保守判定为不可买"
    if decision == "validation_error":
        return "商店校验未通过"
    if decision == "invalid_price":
        return "实时报价异常，已保守跳过"
    return str(row.get("reason") or "")


class GuiLogStream:
    """把 buyer 的 print 输出按行送到界面队列，不带缓冲丢字。"""

    encoding = "utf-8"
    errors = "replace"

    def __init__(self, event_queue, prefix=""):
        self.q = event_queue
        self.prefix = prefix
        self._buf = ""

    def write(self, s):
        if not s:
            return 0
        self._buf += str(s).replace("\r\n", "\n").replace("\r", "\n")
        while "\n" in self._buf:
            line, self._buf = self._buf.split("\n", 1)
            line = line.rstrip()
            if line:
                self.q.put(("log", self.prefix + line[:600]))
        return len(s)

    def flush(self):
        line = self._buf.strip()
        if line:
            self.q.put(("log", self.prefix + line[:600]))
        self._buf = ""

    def reconfigure(self, **kwargs):
        pass

    def isatty(self):
        return False

    def writable(self):
        return True


class App:
    def __init__(self, root):
        self.root = root
        self.events = queue.Queue()
        self.snapshot = None
        self.rows = []
        self.rows_by_id = {}
        self.visible_rows = []
        self.selected_ids = set()
        self.busy = False
        self.refreshing = False
        self._closing = False

        self._setup_window()
        self._setup_style()
        self._build_ui()
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        self.root.after(80, self._poll_events)
        self.root.after(250, self.start_refresh)

    # ------------------------------------------------------------ 窗口与样式
    def _setup_window(self):
        r = self.root
        r.title(APP_TITLE)
        r.configure(bg=BG)
        sw, sh = r.winfo_screenwidth(), r.winfo_screenheight()
        w = min(1320, max(1020, sw - 120))
        h = min(880, max(640, sh - 110))
        x = max(0, (sw - w) // 2)
        y = max(0, (sh - h) // 2 - 10)
        r.geometry(f"{w}x{h}+{x}+{y}")
        r.minsize(1000, 640)
        try:
            r.option_add("*TCombobox*Listbox.background", PANEL_LIGHT)
            r.option_add("*TCombobox*Listbox.foreground", TEXT)
            r.option_add("*TCombobox*Listbox.selectBackground", "#234d79")
            r.option_add("*TCombobox*Listbox.selectForeground", TEXT)
            r.option_add("*TCombobox*Listbox.font", (FONT, 10))
        except tk.TclError:
            pass

    def _setup_style(self):
        style = ttk.Style(self.root)
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass
        style.configure(
            "TCombobox",
            fieldbackground=INPUT_BG, background=PANEL_LIGHT, foreground=TEXT,
            arrowcolor=GOLD, bordercolor=BORDER, lightcolor=INPUT_BG, darkcolor=INPUT_BG,
            selectbackground=INPUT_BG, selectforeground=TEXT, padding=(8, 5),
            font=(FONT, 10),
        )
        style.map(
            "TCombobox",
            fieldbackground=[("disabled", PANEL), ("readonly", INPUT_BG)],
            foreground=[("disabled", MUTED), ("readonly", TEXT)],
            selectbackground=[("readonly", INPUT_BG)], selectforeground=[("readonly", TEXT)],
            arrowcolor=[("disabled", "#51657d")], background=[("active", "#1c3a5c")],
        )
        style.configure(
            "Secondary.TButton", background=PANEL_LIGHT, foreground=TEXT, bordercolor=BORDER,
            lightcolor=PANEL_LIGHT, darkcolor=PANEL_LIGHT, focuscolor=BLUE,
            font=(FONT, 10), padding=(13, 7), relief="flat",
        )
        style.map(
            "Secondary.TButton",
            background=[("disabled", "#0e1b2d"), ("pressed", "#23415f"), ("active", "#22466c")],
            foreground=[("disabled", "#52677f"), ("active", GOLD_BRIGHT)],
            bordercolor=[("disabled", "#14263b"), ("active", "#3d628b")],
        )
        style.configure(
            "Accent.TButton", background=GOLD, foreground="#0a1525", bordercolor=GOLD,
            lightcolor=GOLD, darkcolor=GOLD, focuscolor=GOLD_BRIGHT,
            font=(FONT, 11, "bold"), padding=(18, 8), relief="flat",
        )
        style.map(
            "Accent.TButton",
            background=[("disabled", "#27364a"), ("pressed", "#b39257"), ("active", GOLD_BRIGHT)],
            foreground=[("disabled", "#74849a"), ("active", "#091322")],
            bordercolor=[("disabled", "#27364a")],
        )
        style.configure(
            "Catalog.Treeview", background=TABLE_BG, fieldbackground=TABLE_BG, foreground=TEXT,
            rowheight=31, borderwidth=0, font=(FONT, 10), bordercolor=BORDER,
            lightcolor=TABLE_BG, darkcolor=TABLE_BG,
        )
        style.map(
            "Catalog.Treeview",
            background=[("selected", "#1e4168")],
            foreground=[("selected", "#ffffff")],
        )
        style.configure(
            "Catalog.Treeview.Heading", background="#142b47", foreground=GOLD_BRIGHT,
            font=(FONT, 10, "bold"), relief="flat", padding=(6, 8), borderwidth=0,
        )
        style.map("Catalog.Treeview.Heading", background=[("active", "#1c3a5c")])
        style.configure(
            "Vertical.TScrollbar", background=PANEL_LIGHT, troughcolor=TABLE_BG,
            bordercolor=TABLE_BG, arrowcolor=GOLD, lightcolor=PANEL_LIGHT, darkcolor=PANEL_LIGHT,
        )
        style.configure(
            "Horizontal.TScrollbar", background=PANEL_LIGHT, troughcolor=TABLE_BG,
            bordercolor=TABLE_BG, arrowcolor=GOLD, lightcolor=PANEL_LIGHT, darkcolor=PANEL_LIGHT,
        )
        style.configure(
            "Prog.Horizontal.TProgressbar", troughcolor="#0b192c", background=GOLD,
            bordercolor="#0b192c", lightcolor=GOLD, darkcolor=GOLD,
        )

    # ------------------------------------------------------------ 界面
    def _build_ui(self):
        root = self.root

        # 顶部标题
        header = tk.Frame(root, bg=BG)
        header.pack(fill="x", padx=22, pady=(14, 8))
        tk.Label(header, text="炫彩精粹助手", bg=BG, fg=GOLD_BRIGHT, font=(FONT, 21, "bold")).pack(side="left")
        tk.Label(header, text="  英雄联盟 · 蓝色精粹购买辅助", bg=BG, fg=MUTED, font=(FONT, 10)).pack(side="left", pady=(9, 0))
        self.conn_var = tk.StringVar(value="● 正在准备…")
        self.conn_label = tk.Label(header, textvariable=self.conn_var, bg=BG, fg=MUTED, font=(FONT, 10))
        self.conn_label.pack(side="right", pady=(6, 0))
        tk.Label(header, text="仅使用本机客户端官方接口  ·  不读取或修改游戏内存  ·  不保存登录凭据", bg=BG, fg="#6f88a6", font=(FONT, 9)).pack(side="right", pady=(8, 0), padx=(0, 16))

        # 余额 / 总览卡片
        card = tk.Frame(root, bg=PANEL, highlightthickness=1, highlightbackground=BORDER)
        card.pack(fill="x", padx=22, pady=(0, 10))
        card.grid_columnconfigure(1, weight=1)
        left = tk.Frame(card, bg=PANEL)
        left.grid(row=0, column=0, sticky="w", padx=(16, 24), pady=10)
        tk.Label(left, text="蓝色精粹余额", bg=PANEL, fg=MUTED, font=(FONT, 9)).pack(anchor="w")
        self.wallet_var = tk.StringVar(value="—")
        tk.Label(left, textvariable=self.wallet_var, bg=PANEL, fg=GOLD_BRIGHT, font=(FONT, 23, "bold")).pack(anchor="w")
        right = tk.Frame(card, bg=PANEL)
        right.grid(row=0, column=1, sticky="w", pady=10)
        self.overview_var = tk.StringVar(value="正在读取实时数据…")
        tk.Label(right, textvariable=self.overview_var, bg=PANEL, fg=TEXT, font=(FONT, 11), justify="left").pack(anchor="w")
        self.scanned_var = tk.StringVar(value="")
        tk.Label(right, textvariable=self.scanned_var, bg=PANEL, fg=MUTED, font=(FONT, 9)).pack(anchor="w", pady=(5, 0))
        self.progress_bar = ttk.Progressbar(card, style="Prog.Horizontal.TProgressbar", mode="indeterminate", length=150)
        self.progress_bar.grid(row=0, column=2, sticky="e", padx=(12, 16), pady=14)

        # 筛选条件
        controls = tk.Frame(root, bg=BG)
        controls.pack(fill="x", padx=22, pady=(0, 4))
        row1 = tk.Frame(controls, bg=BG)
        row1.pack(fill="x")
        tk.Label(row1, text="查询范围", bg=BG, fg=MUTED, font=(FONT, 10)).pack(side="left", padx=(0, 6))
        self.scope_var = tk.StringVar(value=SCOPE_ELIGIBLE)
        self.scope_combo = ttk.Combobox(row1, textvariable=self.scope_var, values=list(SCOPES), state="readonly", width=18, font=(FONT, 10))
        self.scope_combo.pack(side="left", padx=(0, 16))
        self.scope_combo.bind("<<ComboboxSelected>>", self._on_scope_changed)
        tk.Label(row1, text="搜索", bg=BG, fg=MUTED, font=(FONT, 10)).pack(side="left", padx=(0, 6))
        self.search_var = tk.StringVar(value="")
        self.search_entry = tk.Entry(
            row1, textvariable=self.search_var, width=24, bg=INPUT_BG, fg=TEXT, insertbackground=GOLD_BRIGHT,
            relief="flat", highlightthickness=1, highlightbackground=BORDER, highlightcolor=GOLD,
            font=(FONT, 10),
        )
        self.search_entry.pack(side="left", padx=(0, 16), ipady=4)
        self.search_var.trace_add("write", self._apply_filter)
        tk.Label(row1, text="价格", bg=BG, fg=MUTED, font=(FONT, 10)).pack(side="left", padx=(0, 6))
        self.price_var = tk.StringVar(value="全部价格")
        self.price_combo = ttk.Combobox(row1, textvariable=self.price_var, values=["全部价格", "2000 蓝色精粹", "10000 蓝色精粹", "其他价格"], state="readonly", width=14, font=(FONT, 10))
        self.price_combo.pack(side="left", padx=(0, 16))
        self.price_combo.bind("<<ComboboxSelected>>", self._on_filter_widget)
        self.only_unowned_var = tk.BooleanVar(value=False)
        self.only_unowned_check = tk.Checkbutton(
            row1, text="仅看未拥有的炫彩", variable=self.only_unowned_var, command=self._apply_filter,
            bg=BG, fg=TEXT, activebackground=BG, activeforeground=GOLD_BRIGHT, selectcolor=INPUT_BG,
            highlightthickness=0, bd=0, font=(FONT, 10), cursor="hand2",
        )
        self.only_unowned_check.pack(side="left", padx=(0, 12))
        self.refresh_btn = ttk.Button(row1, text="↻ 刷新实时数据", style="Secondary.TButton", command=self.start_refresh)
        self.refresh_btn.pack(side="right")

        # 选择与购买操作
        row2 = tk.Frame(controls, bg=BG)
        row2.pack(fill="x", pady=(9, 2))
        self.select_all_btn = ttk.Button(row2, text="全选当前结果", style="Secondary.TButton", command=self._select_all_visible)
        self.select_all_btn.pack(side="left", padx=(0, 8))
        self.deselect_all_btn = ttk.Button(row2, text="取消当前结果", style="Secondary.TButton", command=self._deselect_all_visible)
        self.deselect_all_btn.pack(side="left", padx=(0, 8))
        self.clear_btn = ttk.Button(row2, text="清空已选", style="Secondary.TButton", command=self._clear_selection)
        self.clear_btn.pack(side="left", padx=(0, 14))
        self.list_info_var = tk.StringVar(value="")
        tk.Label(row2, textvariable=self.list_info_var, bg=BG, fg=MUTED, font=(FONT, 9)).pack(side="left", padx=(0, 8))
        self.buy_btn = ttk.Button(row2, text="购买所选炫彩", style="Accent.TButton", command=self._on_buy)
        self.buy_btn.pack(side="right")

        self.scope_hint_var = tk.StringVar(value=SCOPE_HINTS[SCOPE_ELIGIBLE])
        tk.Label(root, textvariable=self.scope_hint_var, bg=BG, fg="#7f97b3", font=(FONT, 9), anchor="w").pack(fill="x", padx=24, pady=(0, 5))

        # 列表
        table_wrap = tk.Frame(root, bg=BORDER, highlightthickness=1, highlightbackground=BORDER)
        table_wrap.pack(fill="both", expand=True, padx=22, pady=(0, 10))
        columns = ("pick", "champion", "name", "parent", "status", "price", "itemId", "note")
        self.tree = ttk.Treeview(table_wrap, columns=columns, show="headings", style="Catalog.Treeview", selectmode="browse")
        headings = {
            "pick": ("选择", 56, "center", False),
            "champion": ("英雄", 96, "w", False),
            "name": ("炫彩皮肤", 300, "w", True),
            "parent": ("原皮肤", 250, "w", True),
            "status": ("状态", 118, "center", False),
            "price": ("价格（蓝色精粹）", 128, "e", False),
            "itemId": ("编号", 76, "center", False),
            "note": ("说明", 250, "w", True),
        }
        for col, (text, width, anchor, stretch) in headings.items():
            self.tree.heading(col, text=text, anchor=anchor)
            minwidth = 140 if stretch else width
            self.tree.column(col, width=width, minwidth=minwidth, anchor=anchor, stretch=stretch)
        vsb = ttk.Scrollbar(table_wrap, orient="vertical", command=self.tree.yview, style="Vertical.TScrollbar")
        hsb = ttk.Scrollbar(table_wrap, orient="horizontal", command=self.tree.xview, style="Horizontal.TScrollbar")
        self.tree.configure(yscrollcommand=vsb.set, xscrollcommand=hsb.set)
        self.tree.grid(row=0, column=0, sticky="nsew")
        vsb.grid(row=0, column=1, sticky="ns")
        hsb.grid(row=1, column=0, sticky="ew")
        table_wrap.grid_rowconfigure(0, weight=1)
        table_wrap.grid_columnconfigure(0, weight=1)
        self.tree.tag_configure("eligible", foreground=TEXT)
        self.tree.tag_configure("owned", foreground="#8b9eb5")
        self.tree.tag_configure("blocked", foreground="#95a5b8")
        self.tree.tag_configure("placeholder", foreground=MUTED)
        self.tree.bind("<Button-1>", self._on_tree_click)
        self.tree.bind("<Double-1>", self._on_tree_double)
        self.tree.bind("<space>", self._on_tree_space)
        self.tree.bind("<MouseWheel>", self._on_tree_wheel)

        # 实时费用汇总
        summary = tk.Frame(root, bg=PANEL, highlightthickness=1, highlightbackground=BORDER)
        summary.pack(fill="x", padx=22, pady=(0, 8))
        inner = tk.Frame(summary, bg=PANEL)
        inner.pack(fill="x", padx=14, pady=8)
        self.summary_var = tk.StringVar(value="已选 0 件   预计花费 0 蓝色精粹   购买后余额 —")
        self.summary_label = tk.Label(inner, textvariable=self.summary_var, bg=PANEL, fg=GOLD_BRIGHT, font=(FONT, 12, "bold"), anchor="w")
        self.summary_label.pack(side="left")
        self.breakdown_var = tk.StringVar(value="")
        tk.Label(inner, textvariable=self.breakdown_var, bg=PANEL, fg=MUTED, font=(FONT, 9), anchor="e").pack(side="right")

        # 日志
        log_head = tk.Frame(root, bg=BG)
        log_head.pack(fill="x", padx=24, pady=(0, 2))
        tk.Label(log_head, text="运行日志（实时核验 / 下单结果）", bg=BG, fg=MUTED, font=(FONT, 9)).pack(side="left")
        log_wrap = tk.Frame(root, bg=BORDER)
        log_wrap.pack(fill="x", padx=22, pady=(0, 6))
        self.log_text = tk.Text(
            log_wrap, height=5, bg="#07101e", fg="#a9bdd2", relief="flat", bd=0, wrap="word",
            font=(MONO, 9), insertbackground=BG, highlightthickness=1, highlightbackground=BORDER,
            padx=8, pady=4, state="disabled",
        )
        log_sb = ttk.Scrollbar(log_wrap, orient="vertical", command=self.log_text.yview, style="Vertical.TScrollbar")
        self.log_text.configure(yscrollcommand=log_sb.set)
        self.log_text.pack(side="left", fill="x", expand=True)
        log_sb.pack(side="right", fill="y")

        # 底部状态
        footer = tk.Frame(root, bg=BG)
        footer.pack(fill="x", padx=24, pady=(0, 8))
        self.status_var = tk.StringVar(value="就绪")
        tk.Label(footer, textvariable=self.status_var, bg=BG, fg=MUTED, font=(FONT, 9), anchor="w").pack(side="left")
        tk.Label(footer, text=f"报告保存位置：{RUNS_DIR}", bg=BG, fg="#5f7895", font=(FONT, 9)).pack(side="right")

    # ------------------------------------------------------------ 事件与状态
    def _set_conn(self, text, color):
        self.conn_var.set(text)
        self.conn_label.configure(fg=color)

    def _append_log(self, text):
        if not hasattr(self, "log_text"):
            return
        try:
            self.log_text.configure(state="normal")
            self.log_text.insert("end", str(text) + "\n")
            line_count = int(self.log_text.index("end-1c").split(".")[0])
            if line_count > 300:
                self.log_text.delete("1.0", f"{line_count - 300}.0")
            self.log_text.see("end")
            self.log_text.configure(state="disabled")
        except tk.TclError:
            pass

    def _poll_events(self):
        if self._closing:
            return
        try:
            while True:
                try:
                    kind, payload = self.events.get_nowait()
                except queue.Empty:
                    break
                try:
                    if kind == "progress":
                        if self.refreshing:
                            self.status_var.set(payload)
                    elif kind == "log":
                        self._append_log(payload)
                    elif kind == "snapshot":
                        self._on_snapshot(payload)
                    elif kind == "refresh_error":
                        self._on_refresh_error(payload)
                    elif kind == "purchase_done":
                        self._on_purchase_done(payload)
                except Exception as exc:
                    self._append_log(f"界面事件处理异常：{type(exc).__name__}: {exc}")
        finally:
            if not self._closing:
                try:
                    self.root.after(80, self._poll_events)
                except tk.TclError:
                    pass

    def _sync_controls(self):
        busy = self.busy
        editable = not busy
        self.scope_combo.configure(state="readonly" if editable else "disabled")
        self.price_combo.configure(state="readonly" if editable else "disabled")
        self.search_entry.configure(state="normal" if editable else "disabled")
        self.only_unowned_check.configure(state="normal" if editable else "disabled")
        self.refresh_btn.configure(state="normal" if editable and not self.refreshing else "disabled")
        selection_enabled = editable and not self.refreshing
        self.select_all_btn.configure(state="normal" if selection_enabled else "disabled")
        self.deselect_all_btn.configure(state="normal" if selection_enabled else "disabled")
        self.clear_btn.configure(state="normal" if selection_enabled else "disabled")
        self._update_buy_button()

    def _update_buy_button(self):
        summary = selection_summary(self.rows, self.selected_ids)
        wallet = self.snapshot["summary"].get("wallet") if self.snapshot else None
        if self.busy:
            self.buy_btn.configure(state="disabled", text="正在购买…")
        elif self.refreshing:
            self.buy_btn.configure(state="disabled", text="正在读取实时数据…")
        elif self.snapshot is None:
            self.buy_btn.configure(state="disabled", text="购买所选炫彩")
        elif summary["count"] == 0:
            self.buy_btn.configure(state="disabled", text="购买所选炫彩")
        elif wallet is not None and summary["total"] > wallet:
            self.buy_btn.configure(state="disabled", text=f"余额不足（差 {summary['total'] - wallet:,}）")
        else:
            self.buy_btn.configure(state="normal", text=f"购买所选（{summary['count']} 件）")

    def _update_selection_summary(self):
        summary = selection_summary(self.rows, self.selected_ids)
        wallet = self.snapshot["summary"].get("wallet") if self.snapshot else None
        count, total = summary["count"], summary["total"]
        if wallet is None:
            after_text = "—"
        else:
            after_text = format_wallet(wallet - total)
        if wallet is not None and total > wallet:
            after_text = f"不足 {format_wallet(total - wallet)}"
        self.summary_var.set(f"已选 {count:,} 件   预计花费 {format_wallet(total)} 蓝色精粹   购买后余额 {after_text}")
        over = wallet is not None and total > wallet
        if over:
            self.summary_label.configure(fg=DANGER)
        elif count:
            self.summary_label.configure(fg=GOLD_BRIGHT)
        else:
            self.summary_label.configure(fg="#c0c9d6")
        by_price = summary["byPrice"]
        if by_price:
            self.breakdown_var.set("   ·   ".join(f"{price:,} × {n} 件" for price, n in sorted(by_price.items())))
        else:
            self.breakdown_var.set("")
        self._update_buy_button()

    # ------------------------------------------------------------ 刷新数据
    def start_refresh(self):
        if self.busy or self.refreshing:
            return
        self.refreshing = True
        try:
            self.progress_bar.configure(mode="indeterminate")
            self.progress_bar.start(12)
        except tk.TclError:
            pass
        self._set_conn("● 正在读取…", GOLD)
        self.status_var.set("正在连接客户端并读取实时数据…")
        self._sync_controls()
        threading.Thread(target=self._refresh_worker, name="chroma-refresh", daemon=True).start()

    def _refresh_worker(self):
        try:
            lcu = lcu_client.Lcu(timeout=15.0)
            snap = gui_data.load_catalog_snapshot(
                lcu, workers=8, progress=lambda msg: self.events.put(("progress", msg))
            )
            self.events.put(("snapshot", snap))
        except BaseException as exc:  # 网络/客户端异常都要交给界面，不能静默卡住
            msg = f"{type(exc).__name__}: {exc}"[:500]
            self.events.put(("refresh_error", msg))

    def _on_snapshot(self, snap):
        self.refreshing = False
        try:
            self.progress_bar.stop()
            self.progress_bar.configure(mode="determinate", value=0)
        except tk.TclError:
            pass
        self.snapshot = snap
        self.rows = list(snap.get("rows") or [])
        self.rows_by_id = {int(r["itemId"]): r for r in self.rows}
        self.selected_ids = normalize_selection(self.selected_ids, self.rows)
        s = snap["summary"]
        self.wallet_var.set(format_wallet(s.get("wallet")))
        self.overview_var.set(
            f"实时可购买 {s.get('eligibleCount', 0):,} 件  ·  已拥有炫彩 {s.get('ownedChromas', 0):,} / {s.get('totalCatalog', 0):,}  ·  "
            f"已拥有皮肤 {s.get('ownedSkinCount', 0):,}  ·  已拥有英雄 {s.get('ownedChampionCount', 0):,}"
        )
        self.scanned_var.set(f"数据时间：{str(s.get('scannedAt', ''))[:19].replace('T', ' ')}  ·  实时只读核验，未下单")
        self._set_conn("● 已连接 · 数据已刷新", GREEN)
        self.status_var.set("实时数据已更新。勾选商品后预计花费会实时计算；下单前还会逐件复核。")
        self._sync_controls()
        self._on_scope_changed()
        self._append_log(
            f"数据刷新完成：可买 {s.get('eligibleCount', 0)} 件，"
            f"已拥有炫彩 {s.get('ownedChromas', 0)} / {s.get('totalCatalog', 0)}，"
            f"已拥有原皮肤的炫彩 {s.get('parentOwnedChromas', 0)} 件。"
        )
        self._update_buy_button()

    def _on_refresh_error(self, msg):
        self.refreshing = False
        try:
            self.progress_bar.stop()
            self.progress_bar.configure(mode="determinate", value=0)
        except tk.TclError:
            pass
        self._set_conn("● 未连接 / 读取失败", DANGER)
        # 读取失败后不沿用旧快照继续允许下单：旧余额/库存可能已过期。
        # 列表保留供查看，但购买与选择按钮会禁用，直到下一次刷新成功。
        self.snapshot = None
        self.wallet_var.set("—")
        self.overview_var.set("实时数据读取失败，请确认客户端已登录并打开商城后点「刷新实时数据」。")
        self.scanned_var.set("")
        self.status_var.set("读取失败：" + msg)
        self._append_log("读取实时数据失败：" + msg)
        self._sync_controls()
        self._update_selection_summary()
        hint = (
            "无法读取英雄联盟客户端数据。\n\n"
            "请确认：\n"
            "1. 已登录客户端并打开商城（保持客户端运行）；\n"
            "2. 当前 Windows 用户与运行客户端的用户一致；\n"
            "3. 如使用 WeGame 或自定义安装路径，可先手动启动客户端后再点「刷新」。\n\n"
            f"详细信息：{msg}"
        )
        messagebox.showwarning("读取客户端失败", hint, parent=self.root)

    # ------------------------------------------------------------ 筛选与渲染
    def _on_scope_changed(self, _event=None):
        if self.scope_var.get() == SCOPE_OWNED and self.only_unowned_var.get():
            self.only_unowned_var.set(False)
        self.scope_hint_var.set(SCOPE_HINTS.get(self.scope_var.get(), ""))
        self._apply_filter()

    def _on_filter_widget(self, _event=None):
        self._apply_filter()

    def _apply_filter(self, *_args):
        scope = self.scope_var.get()
        search = self.search_var.get().strip()
        price_filter = self.price_var.get() or "全部价格"
        visible = filter_rows(self.rows, scope, search, price_filter)
        if self.only_unowned_var.get():
            visible = [r for r in visible if not r.get("owned")]
        self.visible_rows = visible
        self._render_tree()
        self._update_list_info()
        self._update_selection_summary()
        self._sync_controls()

    def _update_list_info(self):
        vis = self.visible_rows
        eligible_n = sum(1 for r in vis if r.get("eligible"))
        unowned_n = sum(1 for r in vis if not r.get("owned"))
        parts = [f"当前结果 {len(vis):,} 件", f"其中可购买 {eligible_n:,} 件"]
        if self.scope_var.get() != SCOPE_OWNED:
            parts.insert(1, f"未拥有 {unowned_n:,} 件")
        self.list_info_var.set("  ·  ".join(parts))

    def _render_tree(self):
        tree = self.tree
        children = tree.get_children()
        if children:
            tree.delete(*children)
        if not getattr(self, "_initialized", False):
            tree.tag_configure("eligible", foreground=TEXT)
            tree.tag_configure("owned", foreground="#8b9eb5")
            tree.tag_configure("blocked", foreground="#95a5b8")
            tree.tag_configure("placeholder", foreground=MUTED)
            self._initialized = True
        if not self.visible_rows:
            if self.snapshot is None:
                msg = "正在读取客户端数据，请稍候…"
            elif self.scope_var.get() == SCOPE_ELIGIBLE:
                msg = "当前没有实时可买的未拥有炫彩"
            else:
                msg = "没有符合条件的结果，请调整筛选"
            tree.insert("", "end", iid="__empty__", values=("", "", msg, "", "", "", "", ""), tags=("placeholder",))
            return
        for row in self.visible_rows:
            iid = str(row["itemId"])
            if row.get("eligible"):
                pick = "☑" if int(row["itemId"]) in self.selected_ids else "☐"
                tag = "eligible"
                price = f"{row['price']:,} 蓝色精粹"
            else:
                pick = "—"
                tag = "owned" if row.get("owned") else "blocked"
                price = "—"
            values = (
                pick,
                row.get("champion") or "—",
                row["name"],
                row.get("parentSkin") or "未知原皮肤",
                row.get("status") or "",
                price,
                row["itemId"],
                _friendly_item_note(row),
            )
            tree.insert("", "end", iid=iid, values=values, tags=(tag,))

    def _refresh_row_glyphs(self):
        for row in self.visible_rows:
            if row.get("eligible"):
                iid = str(row["itemId"])
                if self.tree.exists(iid):
                    self.tree.set(iid, "pick", "☑" if int(row["itemId"]) in self.selected_ids else "☐")

    # ------------------------------------------------------------ 勾选交互
    def _toggle_iid(self, iid):
        if self.busy or self.refreshing:
            return
        if not iid or iid == "__empty__":
            return
        try:
            item_id = int(iid)
        except (TypeError, ValueError):
            return
        row = self.rows_by_id.get(item_id)
        if row is None:
            return
        if not row.get("eligible"):
            self.status_var.set(f"「{row['name']}」当前不可购买：{_friendly_item_note(row)}")
            return
        self.selected_ids = toggle_selection(self.selected_ids, row)
        if self.tree.exists(iid):
            self.tree.set(iid, "pick", "☑" if item_id in self.selected_ids else "☐")
        self._update_selection_summary()

    def _on_tree_click(self, event):
        region = self.tree.identify_region(event.x, event.y)
        if region not in ("cell", "tree"):
            return None
        iid = self.tree.identify_row(event.y)
        col = self.tree.identify_column(event.x)
        if iid and col == "#1":
            self._toggle_iid(iid)
            return "break"
        return None

    def _on_tree_double(self, event):
        iid = self.tree.identify_row(event.y)
        col = self.tree.identify_column(event.x)
        if iid and iid != "__empty__" and col != "#1":
            self._toggle_iid(iid)
            return "break"
        return None

    def _on_tree_space(self, _event=None):
        if self.busy or self.refreshing:
            return "break"
        iid = self.tree.focus()
        if not iid:
            selection = self.tree.selection()
            iid = selection[0] if selection else ""
        self._toggle_iid(iid)
        return "break"

    def _on_tree_wheel(self, event):
        delta = getattr(event, "delta", 0)
        if delta == 0:
            return "break"
        steps = -int(delta / 120) if abs(delta) >= 120 else (-1 if delta > 0 else 1)
        self.tree.yview_scroll(steps * 3, "units")
        return "break"

    def _select_all_visible(self):
        if self.busy or self.refreshing or not self.snapshot:
            return
        eligible = [r for r in self.visible_rows if r.get("eligible")]
        if not eligible:
            self.status_var.set("当前结果中没有可购买的炫彩。")
            return
        self.selected_ids = select_visible(self.selected_ids, self.visible_rows)
        self._refresh_row_glyphs()
        self._update_selection_summary()
        self.status_var.set(f"已全选当前结果中的 {len(eligible)} 件可购买炫彩（预计花费已更新）。")

    def _deselect_all_visible(self):
        if self.busy or self.refreshing or not self.snapshot:
            return
        eligible = [r for r in self.visible_rows if r.get("eligible")]
        if not eligible:
            return
        before = len(self.selected_ids)
        self.selected_ids = deselect_visible(self.selected_ids, self.visible_rows)
        self._refresh_row_glyphs()
        self._update_selection_summary()
        self.status_var.set(f"已取消当前结果中 {before - len(self.selected_ids)} 件已选炫彩。")

    def _clear_selection(self):
        if self.busy or self.refreshing:
            return
        self.selected_ids = set()
        self._refresh_row_glyphs()
        self._update_selection_summary()
        self.status_var.set("已清空全部已选商品。")

    # ------------------------------------------------------------ 购买
    def _on_buy(self):
        if self.busy or self.refreshing or self.snapshot is None:
            return
        summary = selection_summary(self.rows, self.selected_ids)
        if summary["count"] == 0:
            messagebox.showinfo("尚未选择", "请先勾选要购买的炫彩（可点击左侧「选择」列或双击行，也可使用「全选当前结果」）。", parent=self.root)
            return
        wallet = self.snapshot["summary"].get("wallet")
        total = summary["total"]
        if wallet is None:
            messagebox.showwarning("余额未知", "尚未读取到蓝色精粹余额，请先刷新实时数据。", parent=self.root)
            return
        if total > wallet:
            messagebox.showwarning("余额不足", f"已选商品预计花费 {total:,} 蓝色精粹，当前余额仅 {wallet:,}，还差 {total - wallet:,}。\n请减少已选商品。", parent=self.root)
            return
        breakdown = " + ".join(f"{price:,}×{n}" for price, n in sorted(summary["byPrice"].items()))
        msg = (
            f"已选：{summary['count']} 件炫彩\n"
            f"预计花费：{total:,} 蓝色精粹（{breakdown}）\n"
            f"当前余额：{wallet:,} 蓝色精粹\n"
            f"预计购买后余额：{wallet - total:,} 蓝色精粹\n\n"
            "只会尝试购买以上选中的炫彩，不会购买英雄、原皮肤或点券商品。\n"
            "下单前程序会逐件重新核对实时报价、拥有状态、原皮肤依赖与余额；不符合条件的会跳过，订单结果不确定时会立即停止而不会盲目重试。\n\n"
            "确认开始购买吗？"
        )
        if not messagebox.askyesno("确认购买", msg, icon="warning", default=messagebox.NO, parent=self.root):
            self.status_var.set("已取消购买，未下单。")
            return
        self.busy = True
        self._attempted_ids = set(summary["itemIds"])
        self.progress_bar.configure(mode="indeterminate")
        self.progress_bar.start(10)
        self._set_conn("● 正在购买", GOLD)
        self.status_var.set(f"正在购买 {summary['count']} 件：等待实时核验与逐单确认，请保持客户端商店打开…")
        self._append_log(f"确认购买 {summary['count']} 件，预计花费 {total:,} 蓝色精粹（实际以逐单实时核验成交为准）。")
        self._sync_controls()
        threading.Thread(target=self._purchase_worker, args=(list(summary["itemIds"]),), name="chroma-purchase", daemon=True).start()

    def _purchase_worker(self, ids):
        before = {p.name for p in RUNS_DIR.glob("buy-*") if p.is_dir()}
        out_stream = GuiLogStream(self.events)
        err_stream = GuiLogStream(self.events, prefix="⚠ ")
        code = None
        error = None
        argv = [
            "--apply", "--only", ",".join(str(int(i)) for i in ids),
            "--runs-dir", str(RUNS_DIR), "--workers", "8",
        ]
        try:
            with contextlib.redirect_stdout(out_stream), contextlib.redirect_stderr(err_stream):
                code = buyer_core.main(argv)
        except SystemExit as exc:
            code = exc.code if isinstance(exc.code, int) else 1
            error = "购买程序提前退出"
        except BaseException as exc:
            code = -1
            error = f"{type(exc).__name__}: {exc}"[:500]
        finally:
            out_stream.flush()
            err_stream.flush()
        new_dirs = [p for p in RUNS_DIR.glob("buy-*") if p.is_dir() and p.name not in before]
        outdir = max(new_dirs, key=lambda p: p.stat().st_mtime) if new_dirs else None
        report = None
        if outdir is not None:
            rp = outdir / "report.json"
            if rp.exists():
                try:
                    report = json.loads(rp.read_text(encoding="utf-8"))
                except Exception as exc:
                    error = error or f"读取报告失败：{exc}"
        self.events.put(("purchase_done", {
            "code": code, "outdir": str(outdir) if outdir else None, "report": report, "error": error,
        }))

    def _on_purchase_done(self, info):
        self.busy = False
        # 本次尝试过的商品不再保持勾选，避免刷新失败或延迟时被误重复下单；实际库存由随后刷新确认。
        if getattr(self, "_attempted_ids", None):
            self.selected_ids.difference_update(self._attempted_ids)
            self._attempted_ids = set()
            self._refresh_row_glyphs()
            self._update_selection_summary()
        try:
            self.progress_bar.stop()
            self.progress_bar.configure(mode="determinate", value=0)
        except tk.TclError:
            pass
        code = info.get("code")
        report = info.get("report")
        if code == 3:
            self._set_conn("● 已有购买任务在运行", WARN)
            self.status_var.set("已有另一个购买程序正在运行，本次未重复下单。")
            messagebox.showwarning(
                "已有购买任务在运行",
                "检测到已有另一个购买程序正在运行（同一时间只允许一个实例下单）。\n本次没有发送任何订单。请等待它完成，再点「刷新」核对库存和余额。",
                parent=self.root,
            )
        elif report is None:
            self._set_conn("● 购买未完成，请核对", DANGER)
            reason = info.get("error") or f"购买程序退出码 {code}"
            self.status_var.set("购买未完成：" + reason)
            self._append_log("购买程序未生成报告：" + str(reason))
            messagebox.showwarning(
                "购买未完成",
                f"购买程序没有生成报告：{reason}\n\n可能原因：客户端未保持运行/商店未打开、账号切换或存在未确认的旧订单。\n请先查看下方日志，并在客户端核对库存与余额；不要重复下单。点击确定后将自动刷新实时数据。",
                parent=self.root,
            )
            self._set_conn("● 读取中…", GOLD)
        else:
            self._show_purchase_summary(report, code, info)
        self._sync_controls()
        # 购买/失败后都重新只读扫描，确保界面显示的是真实库存与余额。
        self.refreshing = False
        self.start_refresh()

    def _show_purchase_summary(self, report, code, info):
        outcomes = report.get("outcomes") or []
        not_bought = [o for o in outcomes if o.get("outcome") != "success"]
        pending = report.get("pendingUncertain") or []
        missing = report.get("successesMissingFromFinalInventory") or []
        uncertain = any(o.get("outcome") == "uncertain_stop" for o in outcomes) or bool(pending)
        lines = []
        lines.append(f"计划购买：{report.get('plannedCount', 0)} 件")
        lines.append(f"成功购买：{report.get('successCount', 0)} 件，成交花费 {int(report.get('successTotalPrice') or 0):,} 蓝色精粹")
        start = report.get("start") or {}
        fw = report.get("finalWallet")
        sw = start.get("wallet")
        if isinstance(fw, int):
            if isinstance(sw, int):
                lines.append(f"蓝色精粹余额：{sw:,} → {fw:,}（本次减少 {sw - fw:,}）")
            else:
                lines.append(f"蓝色精粹余额：{fw:,}")
        if report.get("finalEligibleRemainingCount") is not None:
            lines.append(f"全商店实时复核：仍有 {report.get('finalEligibleRemainingCount')} 件可购买（含未勾选或限时新增的商品）。")
        if report.get("stopReason"):
            lines.append(f"停止原因：{report.get('stopReason')}")
        if report.get("finalError"):
            lines.append(f"最终复核异常：{report.get('finalError')}")
        if uncertain:
            lines.append("")
            lines.append("⚠ 有订单结果不确定：请先在客户端核对库存与余额，不要重复下单；程序不会自动重试。")
        if missing:
            lines.append("")
            lines.append(f"⚠ 有 {len(missing)} 件标记成功但最终库存未见，请核对：{missing}")
        if not_bought:
            lines.append("")
            lines.append(f"未成交/跳过 {len(not_bought)} 件：")
            for o in not_bought[:8]:
                label = _outcome_label(o.get("outcome"))
                detail = str(o.get("detail") or "").replace("\n", " ")
                if len(detail) > 90:
                    detail = detail[:90] + "…"
                name = str(o.get("name") or o.get("itemId") or "")
                lines.append(f" • {name}：{label}" + (f"（{detail}）" if detail else ""))
            if len(not_bought) > 8:
                lines.append(f" … 其余 {len(not_bought) - 8} 件请查看运行日志与报告。")
        if report.get("successCount", 0) == 0 and not not_bought:
            lines.append("")
            lines.append("本次没有成交。所选商品可能已不满足实时购买条件，或存在未确认的旧订单被保护性跳过。")
        clean_exit = (
            code == 0 and not uncertain and not missing
            and not report.get("stopReason") and not report.get("finalError")
        )
        if clean_exit and int(report.get("successCount") or 0) > 0:
            status = "购买完成" if not not_bought else "购买结束 · 部分未成交"
        elif clean_exit:
            status = "购买流程结束（本次无成交）"
        else:
            status = "购买结果请核对"
        body = "\n".join(lines)
        if info.get("outdir"):
            body += f"\n\n完整报告：{Path(info['outdir']) / 'report.md'}"
        self._set_conn("● " + status, WARN if (uncertain or missing or not_bought) else GREEN)
        self.status_var.set(status + "。正在刷新实时库存与余额…")
        self._append_log(f"本次购买结束：成功 {report.get('successCount', 0)} 件，成交花费 {report.get('successTotalPrice', 0):,} 蓝色精粹。")
        if uncertain or missing:
            messagebox.showwarning("购买结束 · 请核对", body, parent=self.root)
        elif not_bought:
            messagebox.showwarning("购买结束 · 部分未成交", body, parent=self.root)
        else:
            messagebox.showinfo("购买结果", body, parent=self.root)

    # ------------------------------------------------------------ 关闭
    def _on_close(self):
        if self.busy:
            messagebox.showinfo("购买进行中", "正在逐件下单并等待库存/余额确认，请等待本次购买完成后再关闭窗口，以免中断订单核对。", parent=self.root)
            return
        self._closing = True
        try:
            self.root.destroy()
        except tk.TclError:
            pass


def main():
    if os.name == "nt":
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except Exception:
            try:
                ctypes.windll.user32.SetProcessDPIAware()
            except Exception:
                pass
    root = tk.Tk()
    try:
        ico = RESOURCE_DIR / "assets" / "app.ico"
        if ico.exists():
            root.iconbitmap(str(ico))
    except Exception:
        pass
    App(root)
    root.mainloop()


if __name__ == "__main__":
    main()
