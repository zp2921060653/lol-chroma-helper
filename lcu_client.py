#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""英雄联盟客户端本地 LCU 连接层（仅标准库）。

连接发现顺序：显式 --lockfile / --client-dir（或环境变量 LOL_LOCKFILE / LOL_CLIENT_DIR）
→ 常见安装目录的 lockfile → 运行中的 LeagueClientUx 进程参数 → 客户端日志。
凭据只保存在内存里；__repr__、异常与日志均不输出 token/password。
"""
from __future__ import annotations

import base64
import json
import os
import re
import ssl
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path


class LcuError(RuntimeError):
    """无法发现或连接本机 LCU。错误文本不包含认证凭据。"""


def parse_lockfile(path):
    """解析 Riot/LCU lockfile：name:pid:port:password:protocol。"""
    raw = Path(path).read_text(encoding="utf-8", errors="replace").strip()
    parts = raw.split(":", 4)
    if len(parts) != 5:
        raise ValueError("lockfile 格式不是 5 段")
    _, _, port_text, password, protocol = parts
    protocol = protocol.lower()
    port = int(port_text)
    if protocol not in ("http", "https") or not password or not 0 < port < 65536:
        raise ValueError("lockfile 内容不合法")
    return {"protocol": protocol, "port": port, "password": password}


def parse_process_args(text):
    """从 LeagueClientUx 命令行提取端口和 remoting token。"""
    port = re.search(r"--app-port(?:=|\s+)(\d+)", text)
    token = re.search(r"--remoting-auth-token(?:=|\s+)([^\s\"\']+)", text)
    if not port or not token:
        return None
    return {"protocol": "https", "port": int(port.group(1)), "password": token.group(1)}


def _env_path(name):
    value = os.environ.get(name, "").strip().strip(chr(34) + chr(39))
    return Path(value) if value else None


def _candidate_logs(client_dir):
    root = Path(client_dir)
    dirs = []
    for d in (root, root / "logs", root / "Logs", root / "LeagueClient" / "logs", root / "LeagueClient"):
        try:
            key = str(d.resolve()).lower()
        except OSError:
            key = str(d).lower()
        if key not in {str(x).lower() for x in dirs} and d.is_dir():
            dirs.append(d)
    logs = []
    for d in dirs:
        try:
            logs.extend(d.glob("*LeagueClientUx.log"))
        except OSError:
            continue
    try:
        return sorted(set(logs), key=lambda p: p.stat().st_mtime, reverse=True)[:5]
    except OSError:
        return []


def _lockfile_if_valid(path):
    try:
        return parse_lockfile(path) if Path(path).is_file() else None
    except (OSError, ValueError):
        return None


def _known_client_dirs():
    dirs = []
    local = os.environ.get("LOCALAPPDATA")
    if local:
        dirs += [
            Path(local) / "Riot Games" / "League of Legends",
            Path(local) / "Programs" / "Riot Games" / "League of Legends",
        ]
    for env in ("ProgramFiles", "ProgramFiles(x86)", "ProgramW6432"):
        if os.environ.get(env):
            dirs += [
                Path(os.environ[env]) / "Riot Games" / "League of Legends",
                Path(os.environ[env]) / "WeGameApps" / "英雄联盟" / "LeagueClient",
            ]
    # 国服（腾讯/WeGame）与 Riot 客户端常见位置；也覆盖当前已知的 E 盘安装。
    roots = [Path(os.environ.get("SystemDrive", "C:") + "\\")]
    if os.name == "nt":
        for letter in "CDEFGH":
            root = Path(letter + ":\\")
            if root.exists():
                roots.append(root)
    for root in roots:
        dirs += [
            root / "Riot Games" / "League of Legends",
            root / "WeGameApps" / "英雄联盟" / "LeagueClient",
            root / "WeGameApps" / "英雄联盟",
            root / "腾讯游戏" / "英雄联盟" / "LeagueClient",
            root / "Program Files" / "WeGameApps" / "英雄联盟" / "LeagueClient",
        ]
    dirs += [Path("/Applications/League of Legends.app/Contents/LoL"), Path("/opt/riot/League of Legends")]
    seen, out = set(), []
    for d in dirs:
        key = str(d).lower()
        if key not in seen:
            seen.add(key)
            out.append(d)
    return out


def _windows_process_connections():
    """查询运行中的 LeagueClientUx.exe 命令行（不落盘、不输出）。"""
    script = (
        "[Console]::OutputEncoding=[System.Text.Encoding]::UTF8; "
        "Get-CimInstance Win32_Process -Filter \"Name='LeagueClientUx.exe'\" "
        "| ForEach-Object { $_.CommandLine } | ConvertTo-Json -Compress"
    )
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    for exe in ("powershell", "pwsh"):
        try:
            cp = subprocess.run([exe, "-NoProfile", "-NonInteractive", "-Command", script],
                                capture_output=True, timeout=8, creationflags=flags)
            text = cp.stdout.decode("utf-8", errors="replace").strip()
            if not text:
                continue
            try:
                rows = json.loads(text)
            except ValueError:
                continue
            if isinstance(rows, str):
                rows = [rows]
            for row in rows if isinstance(rows, list) else []:
                conn = parse_process_args(str(row or ""))
                if conn:
                    yield conn
            return
        except (OSError, subprocess.SubprocessError):
            continue


def _unix_process_connections():
    try:
        cp = subprocess.run(["ps", "-axww", "-o", "command="], capture_output=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return
    for line in cp.stdout.decode("utf-8", errors="replace").splitlines():
        if "LeagueClientUx" not in line:
            continue
        conn = parse_process_args(line)
        if conn:
            yield conn


def _iter_candidates(client_dir=None, lockfile=None):
    """按优先级产生 (来源说明, 连接字典)；不包含凭据内容。"""
    seen = set()

    def emit(source, conn):
        if not conn:
            return None
        key = (conn["protocol"], conn["port"], conn["password"])
        if key in seen:
            return None
        seen.add(key)
        return source, conn

    explicit_lock = Path(lockfile) if lockfile else _env_path("LOL_LOCKFILE")
    explicit_dir = Path(client_dir) if client_dir else _env_path("LOL_CLIENT_DIR")
    if explicit_lock:
        conn = _lockfile_if_valid(explicit_lock)
        if not conn:
            raise LcuError(f"无法读取有效的 lockfile：{explicit_lock}")
        got = emit(f"lockfile {explicit_lock}", conn)
        if got:
            yield got
        return
    if explicit_dir:
        if not explicit_dir.is_dir():
            raise LcuError(f"客户端目录不存在：{explicit_dir}")
        got = emit(f"lockfile {explicit_dir / 'lockfile'}", _lockfile_if_valid(explicit_dir / "lockfile"))
        if got:
            yield got
        for log in _candidate_logs(explicit_dir):
            try:
                head = log.read_text(encoding="utf-8", errors="replace")[:20000]
            except OSError:
                continue
            got = emit(f"日志 {log.name}", parse_process_args(head))
            if got:
                yield got
        return
    dirs = _known_client_dirs()
    for d in dirs:
        got = emit(f"lockfile {d / 'lockfile'}", _lockfile_if_valid(d / "lockfile"))
        if got:
            yield got
    # 运行中的进程最可靠，尤其适合 WeGame 写入日志较慢或自定义安装路径的情况。
    proc_iter = _windows_process_connections() if os.name == "nt" else _unix_process_connections()
    for conn in proc_iter:
        got = emit("运行中的 LeagueClientUx 进程", conn)
        if got:
            yield got
    for d in dirs:
        for log in _candidate_logs(d):
            try:
                head = log.read_text(encoding="utf-8", errors="replace")[:20000]
            except OSError:
                continue
            got = emit(f"日志 {log.parent} / {log.name}", parse_process_args(head))
            if got:
                yield got


class Lcu:
    """本机 LCU 客户端。Lcu() 自动发现；clone() 供只读扫描线程复用同一连接。"""

    def __init__(self, base=None, password=None, timeout=20.0, client_dir=None, lockfile=None):
        self.timeout = float(timeout)
        if base is not None or password is not None:
            if not base or not password:
                raise LcuError("base 和 password 必须同时提供")
            self._init_transport(base.rstrip("/"), password)
            return
        errors = []
        found = None
        for source, conn in _iter_candidates(client_dir=client_dir, lockfile=lockfile):
            base_url = f"{conn['protocol']}://127.0.0.1:{conn['port']}"
            try:
                self._init_transport(base_url, conn["password"])
                status, _ = self.call("/lol-gameflow/v1/gameflow-phase", timeout=3.0)
                if status == 200:
                    found = source
                    break
                errors.append(f"{source}: HTTP {status}")
            except Exception as exc:  # 不把可能导致凭据泄露的底层文本带到最终错误里
                errors.append(f"{source}: {type(exc).__name__}")
        if not found:
            detail = "；".join(errors[:4]) if errors else "未找到可用的 lockfile、客户端进程或日志"
            raise LcuError("无法连接本机英雄联盟客户端（请确认已登录且客户端正在运行）。" + detail)
        self.source = found

    def _init_transport(self, base, password):
        self.base = base
        self.password = password
        auth = base64.b64encode(("riot:" + password).encode("utf-8")).decode("ascii")
        self.auth = "Basic " + auth
        self.ctx = ssl._create_unverified_context()
        self.opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}),
            urllib.request.HTTPSHandler(context=self.ctx),
        )

    def clone(self):
        obj = object.__new__(Lcu)
        obj.timeout = self.timeout
        obj._init_transport(self.base, self.password)
        obj.source = self.source
        return obj

    def __repr__(self):
        return "<Lcu 本机连接（凭据已隐藏）>"

    def call(self, path, method="GET", body=None, timeout=None):
        """返回 (HTTP 状态码, 解析后的 JSON 或文本)。非 2xx 不抛 HTTPError；网络异常向上抛。"""
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = urllib.request.Request(self.base + path, data=data, method=method, headers={
            "Authorization": self.auth,
            "Content-Type": "application/json",
            "Accept": "application/json",
        })
        try:
            with self.opener.open(req, timeout=self.timeout if timeout is None else timeout) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
                status = getattr(resp, "status", None) or resp.getcode()
                try:
                    return status, json.loads(raw) if raw else None
                except ValueError:
                    return status, raw
        except urllib.error.HTTPError as e:
            raw = e.read().decode("utf-8", errors="replace")
            try:
                payload = json.loads(raw) if raw else None
            except ValueError:
                payload = raw
            return e.code, payload


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser(description="LCU 连接诊断（只读，不显示凭据）")
    ap.add_argument("--client-dir", help="LeagueClient 安装目录（含 lockfile 或日志）")
    ap.add_argument("--lockfile", help="显式 lockfile 路径")
    ap.add_argument("paths", nargs="*", help="要 GET 的接口路径；留空则仅检查连接")
    ns = ap.parse_args()
    sys.stdout.reconfigure(encoding="utf-8")
    try:
        client = Lcu(client_dir=ns.client_dir, lockfile=ns.lockfile)
    except Exception as exc:
        print(f"连接失败：{type(exc).__name__}: {exc}", file=sys.stderr)
        raise SystemExit(1)
    print(f"已连接 LCU（来源：{getattr(client, 'source', '显式地址')}）")
    for path in ns.paths:
        status, data = client.call(path)
        print("===", status, path)
        out = json.dumps(data, ensure_ascii=False, indent=2)
        print(out[:6000] + ("\n...[truncated]" if len(out) > 6000 else ""))
