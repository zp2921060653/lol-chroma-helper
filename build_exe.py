# -*- coding: utf-8 -*-
"""一键打包 Windows 单文件 GUI（PyInstaller）。

用法：python build_exe.py
产物：dist/LoLChromaHelper.exe
"""
from __future__ import annotations
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
BUILD = ROOT / 'build'
DIST = ROOT / 'dist'
ICON = ROOT / 'assets' / 'app.ico'
EXE_NAME = 'LoLChromaHelper'
VERSION = (1, 0, 0, 0)

VERSION_TEMPLATE = '''# UTF-8
VSVersionInfo(
  ffi=FixedFileInfo(filevers={fver}, prodvers={fver}, mask=0x3f, flags=0x0, OS=0x40004, fileType=0x1, subtype=0x0, date=(0, 0)),
  kids=[
    StringFileInfo([
      StringTable('080404b0', [
        StringStruct('CompanyName', 'LoL Chroma Helper'),
        StringStruct('FileDescription', '英雄联盟 · 炫彩精粹助手'),
        StringStruct('FileVersion', '{verstr}'),
        StringStruct('InternalName', '{exe_name}'),
        StringStruct('LegalCopyright', '仅用于个人游戏辅助'),
        StringStruct('OriginalFilename', '{exe_name}.exe'),
        StringStruct('ProductName', '炫彩精粹助手'),
        StringStruct('ProductVersion', '{verstr}'),
      ])
    ]),
    VarFileInfo([VarStruct('Translation', [2052, 1200])])
  ]
)
'''


def main():
    sys.stdout.reconfigure(encoding='utf-8')
    if not ICON.exists():
        print('图标不存在，先生成 assets/app.ico …')
        subprocess.run([sys.executable, str(ROOT / 'make_icon.py')], cwd=str(ROOT), check=True)
    BUILD.mkdir(parents=True, exist_ok=True)
    version_file = BUILD / 'version_info.txt'
    version_file.write_text(
        VERSION_TEMPLATE.format(fver=VERSION, verstr='.'.join(map(str, VERSION)), exe_name=EXE_NAME),
        encoding='utf-8',
    )
    cmd = [
        sys.executable, '-m', 'PyInstaller',
        '--noconfirm', '--clean', '--onefile', '--windowed',
        '--name', EXE_NAME,
        '--icon', str(ICON),
        '--add-data', f'{ICON};assets',
        '--version-file', str(version_file),
        '--distpath', str(DIST),
        '--workpath', str(BUILD / 'pyinstaller'),
        '--specpath', str(BUILD),
        str(ROOT / 'gui_app.py'),
    ]
    print('执行：', ' '.join(cmd))
    subprocess.run(cmd, cwd=str(ROOT), check=True)
    exe = DIST / (EXE_NAME + '.exe')
    if not exe.exists():
        raise SystemExit('打包未生成预期的 exe：' + str(exe))
    print(f'打包完成：{exe}（{exe.stat().st_size / (1024 * 1024):.1f} MB）')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
