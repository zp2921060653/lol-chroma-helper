#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""兼容旧导入路径：Lcu 现在来自 lcu_client，自动发现本机客户端，不再硬编码目录。"""
import json
import sys

from lcu_client import Lcu, LcuError


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    try:
        lcu = Lcu()
    except Exception as exc:
        print(f"连接失败：{type(exc).__name__}: {exc}", file=sys.stderr)
        raise SystemExit(1)
    for path in sys.argv[1:]:
        status, data = lcu.call(path)
        print("===", status, path)
        out = json.dumps(data, ensure_ascii=False, indent=2)
        print(out[:6000] + ("\n...[truncated]" if len(out) > 6000 else ""))
