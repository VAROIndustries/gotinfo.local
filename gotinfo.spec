# -*- mode: python ; coding: utf-8 -*-
# Builds gotinfo.exe, gotsys.exe and gothack.exe into one folder (dist/gotinfo) sharing the same runtime files.
from PyInstaller.utils.hooks import collect_all

datas, binaries, hiddenimports = [], [], ['psutil', 'psutil._pswindows', 'netetw', 'gpuwin', 'gotinfo']
for pkg in ('textual', 'rich'):  # textual imports widgets dynamically
    d, b, h = collect_all(pkg)
    datas += d; binaries += b; hiddenimports += h


def app(script, name):
    a = Analysis([script], binaries=binaries, datas=datas, hiddenimports=hiddenimports, excludes=['tkinter'])
    return a, EXE(PYZ(a.pure), a.scripts, [], exclude_binaries=True, name=name, console=True, upx=False)


a1, e1 = app('gotinfo.py', 'gotinfo')
a2, e2 = app('gotsys.py', 'gotsys')
a3, e3 = app('gothack.py', 'gothack')
coll = COLLECT(e1, e2, e3, a1.binaries, a1.datas, a2.binaries, a2.datas, a3.binaries, a3.datas, upx=False, name='gotinfo')
