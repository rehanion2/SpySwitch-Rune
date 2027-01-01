# -*- mode: python ; coding: utf-8 -*-
from PyInstaller.utils.hooks import collect_submodules

hiddenimports = ['agent_exits', 'auto_resume', 'chat_handoff', 'clean_endpoint', 'deps', 'desktop_brand', 'doctor', 'ip_probe', 'netguard', 'opencode_extras', 'opencode_extras_js', 'opencode_service', 'pacing', 'proxy_chain', 'spyhop_common', 'spyhop_firewall', 'spyhop_tray', 'subagent_guard', 'tor_manager', 'vpn_detect', 'warp_keeper', 'wg_manager', 'zen_guard', 'zen_hop', 'zen_lane', 'zen_proxy']
hiddenimports += collect_submodules('pystray')
hiddenimports += collect_submodules('webview')


a = Analysis(
    ['C:/Users/rehanion/Documents/SpySwitch/SPYHOP/work/spyhop-2.1.11-fix/src/spyhop_app.py'],
    pathex=['C:/Users/rehanion/Documents/SpySwitch/SPYHOP/work/spyhop-2.1.11-fix/src'],
    binaries=[],
    datas=[('C:/Users/rehanion/Documents/SpySwitch/SPYHOP/work/spyhop-2.1.11-fix/src', 'src')],
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=['numpy', 'yaml', 'unittest', 'charset_normalizer', 'tkinter', 'matplotlib', 'scipy', 'pandas', 'pytest'],
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [('pyi-enable-onefile-parent-verification', '', 'OPTION')],
    name='spyhop-core',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    version='C:/Users/rehanion/Documents/SpySwitch/SPYHOP/work/spyhop-2.1.11-fix/core-version.txt',
    icon=['C:/Users/rehanion/Documents/SpySwitch/SPYHOP/work/spyhop-2.1.11-fix/src/assets/spyhop.ico'],
)
