# PyInstaller recipe for the downloadable Windows app. Build with packaging\build.ps1.
#
# One folder ("Voice Pilot\Voice Pilot.exe" plus its libraries), zipped for download.
# Not included: the speech model (downloaded on first run into %LOCALAPPDATA%) and the
# Claude Code that a Claude plan sign-in needs (about 300 MB): the app runs on an
# Anthropic API key.
from PyInstaller.utils.hooks import collect_dynamic_libs, collect_submodules

ROOT = SPECPATH + "\\.."

hidden = (
    ["pynput.keyboard._win32", "pynput.mouse._win32", "pynput._util.win32",
     "keyring.backends.Windows", "win32timezone", "comtypes.client", "comtypes.stream"]
    + collect_submodules("voicepilot")
)

a = Analysis(
    [ROOT + "\\packaging\\voice_pilot.py"],
    pathex=[ROOT],
    binaries=collect_dynamic_libs("sherpa_onnx"),
    datas=[(ROOT + "\\assets", "assets"), (ROOT + "\\LICENSE", "."), (ROOT + "\\NOTICE", ".")],
    hiddenimports=hidden,
    excludes=["claude_agent_sdk", "tkinter", "pytest", "pip", "PyInstaller"],
    noarchive=False,
)
pyz = PYZ(a.pure)
exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="Voice Pilot",
    icon=ROOT + "\\assets\\icon.ico",
    console=False,
    upx=False,
)
coll = COLLECT(exe, a.binaries, a.datas, name="Voice Pilot", upx=False)
