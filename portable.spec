# PyInstaller recipe for Windows x64. Run from the public source directory.
from pathlib import Path
import sys
import imageio_ffmpeg

from PyInstaller.utils.hooks import copy_metadata

root = Path(SPECPATH).resolve()
tools = root / "wechat-tools"
analysis = root / "AnalysisTool"
vendor = tools / "lib"
sys.path.insert(0, str(vendor))

licenses = [("licenses/pilk/LICENSE", str(vendor / "pilk-0.2.4.dist-info" / "LICENSE"), "DATA")]
python_license = Path(sys.base_prefix) / "LICENSE.txt"
if python_license.is_file():
    licenses.append(("licenses/CPython/LICENSE.txt", str(python_license), "DATA"))


def collect_entry(script, *, exporter=False):
    return Analysis(
        [str(script)],
        pathex=[str(tools), str(analysis), str(vendor)],
        hiddenimports=["sqlcipher3._sqlite3", "zstandard.backend_c", "pilk._pilk"] if exporter else [],
        datas=copy_metadata("Pillow") + copy_metadata("pycryptodome") + copy_metadata("imageio-ffmpeg") if exporter else [],
        excludes=["cryptography", "imageio_ffmpeg", "numpy", "pytest", "IPython"],
    )


def executable(entry, pyz, name, console):
    return EXE(pyz, entry.scripts, [], exclude_binaries=True, name=name,
               console=console, upx=False)


gui = collect_entry(tools / "gui.py", exporter=True)
cli = collect_entry(tools / "export_wechat.py", exporter=True)
watch = collect_entry(tools / "antirevoke.py", exporter=True)
viewer = collect_entry(analysis / "wechat_analysis.py")
gui_pyz, cli_pyz, watch_pyz, viewer_pyz = [PYZ(entry.pure) for entry in (gui, cli, watch, viewer)]

ffmpeg = Path(imageio_ffmpeg.get_ffmpeg_exe()).resolve(strict=True)
coll = COLLECT(
    [("ffmpeg.exe", str(ffmpeg), "BINARY")],
    executable(gui, gui_pyz, "WeChatExpotter", False),
    executable(cli, cli_pyz, "WeChatExportCLI", True),
    executable(watch, watch_pyz, "WeChatAntiRevoke", True),
    executable(watch, watch_pyz, "WeChatAntiRevokeWatch", False),
    executable(viewer, viewer_pyz, "AnalysisTool", False),
    executable(viewer, viewer_pyz, "AnalysisToolCLI", True),
    gui.binaries, gui.datas, cli.binaries, cli.datas, watch.binaries, watch.datas,
    viewer.binaries, viewer.datas, licenses,
    upx=False, name="wechat-expotter-windows-x64",
)
