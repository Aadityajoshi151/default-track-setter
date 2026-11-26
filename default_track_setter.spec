# PyInstaller spec — build with:  pyinstaller default_track_setter.spec
# Produces a folder build (fast startup). On macOS also a .app bundle.
import os
import re
import sys

APP = "DefaultTrackSetter"
# The version lives in the script (the Build workflow stamps it from the release tag)
with open(os.path.join(SPECPATH, "default_track_setter.py"), encoding="utf-8") as fh:
    VERSION = re.search(r'^VERSION = "([^"]+)"', fh.read(), re.M).group(1)

# Qt modules the app never touches — keeps the bundle much smaller
EXCLUDES = [
    "PySide6.QtNetwork",   # update checks use urllib, not Qt "PySide6.QtQml", "PySide6.QtQuick", "PySide6.QtQuickWidgets",
    "PySide6.QtWebEngineCore", "PySide6.QtWebEngineWidgets", "PySide6.QtWebChannel",
    "PySide6.QtMultimedia", "PySide6.QtMultimediaWidgets", "PySide6.Qt3DCore",
    "PySide6.QtCharts", "PySide6.QtDataVisualization", "PySide6.QtPdf",
    "PySide6.QtSql", "PySide6.QtTest", "PySide6.QtBluetooth", "PySide6.QtPositioning",
    "PySide6.QtSensors", "PySide6.QtSerialPort", "PySide6.QtOpenGL", "PySide6.QtSvg",
    "tkinter", "unittest", "pydoc",
]

a = Analysis(
    ["default_track_setter.py"],
    excludes=EXCLUDES,
    noarchive=False,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name=APP,
    console=False,          # no terminal window on Windows/macOS
    upx=False,
    argv_emulation=False,
)

coll = COLLECT(exe, a.binaries, a.datas, name=APP, upx=False)

if sys.platform == "darwin":
    app = BUNDLE(
        coll,
        name="Default Track Setter.app",
        bundle_identifier="io.github.aadityajoshi151.defaulttracksetter",
        info_plist={
            "CFBundleShortVersionString": VERSION,
            "CFBundleVersion": VERSION,
            "NSHighResolutionCapable": True,
            "LSMinimumSystemVersion": "11.0",
        },
    )
