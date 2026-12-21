# -*- mode: python ; coding: utf-8 -*-
import glob, os
from PyInstaller.utils.hooks import collect_data_files, collect_submodules, copy_metadata

block_cipher = None
native_bins = []
for mod in ("studio_core", "gdrive_ops", "engine_core", "license_api", "rf_shield"):
    for so_f in glob.glob(f"{mod}*.so"):
        native_bins.append((so_f, "."))

datas = [("templates", "templates")]
for pkg in ("certifi", "googleapiclient", "httplib2", "gdown", "webview"):
    try:
        datas += collect_data_files(pkg)
    except Exception:
        pass

for dist_name in (
    "gdown", "cryptography", "requests", "urllib3", "certifi", "flask", "werkzeug", "jinja2",
    "google-api-python-client", "google-auth", "google-auth-oauthlib",
    "google-auth-httplib2", "httplib2", "pywebview", "tqdm", "filelock",
    "beautifulsoup4", "playwright",
):
    try:
        datas += copy_metadata(dist_name)
    except Exception:
        pass

hiddenimports = [
    "studio_core", "gdrive_ops", "engine_core", "license_api", "rf_shield",
    "flask", "jinja2", "werkzeug", "requests", "urllib3", "certifi",
    "gdown", "httplib2", "google_auth_httplib2", "google_auth_oauthlib",
    "googleapiclient", "googleapiclient.discovery", "googleapiclient.http",
    "playwright", "playwright.sync_api",
    "webview", "webview.platforms.cocoa",
    "objc", "Cocoa", "AppKit", "Foundation", "WebKit", "Quartz", "Security",
]
for pkg in ("gdown", "webview", "googleapiclient", "google_auth_oauthlib", "google.auth"):
    try:
        hiddenimports += collect_submodules(pkg)
    except Exception:
        pass

icon_file = "app.icns" if os.path.exists("app.icns") else None
a = Analysis(
    ["app.py"], pathex=["."], binaries=native_bins, datas=datas, hiddenimports=hiddenimports,
    hookspath=[], hooksconfig={}, runtime_hooks=[],
    excludes=["tkinter", "matplotlib", "numpy", "scipy", "pandas"],
    win_no_prefer_redirects=False, win_private_assemblies=False, cipher=block_cipher, noarchive=False,
)
pyz = PYZ(a.pure, a.zipped_data, cipher=block_cipher)
exe = EXE(
    pyz, a.scripts, [], exclude_binaries=True, name="ROOT FILM - Auto Drive Studio",
    debug=False, bootloader_ignore_signals=False, strip=False, upx=False, console=False,
    disable_windowed_traceback=False, argv_emulation=False, target_arch=None,
    codesign_identity=None, entitlements_file=None, icon=icon_file,
)
coll = COLLECT(exe, a.binaries, a.zipfiles, a.datas, strip=False, upx=False, upx_exclude=[], name="ROOT FILM - Auto Drive Studio")
app = BUNDLE(
    coll, name="ROOT FILM - Auto Drive Studio.app", icon=icon_file,
    bundle_identifier="vn.rootfilm.autodrivestudio",
    info_plist={
        "CFBundleName": "ROOT FILM - Auto Drive Studio",
        "CFBundleDisplayName": "ROOT FILM - Auto Drive Studio",
        "CFBundleVersion": "3.2.7",
        "CFBundleShortVersionString": "3.2.7",
        "NSHighResolutionCapable": True,
        "LSMinimumSystemVersion": "12.0",
    },
)
