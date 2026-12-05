"""Windows Explorer launch check against a disposable desktop with empty settings."""
import json
import os
from pathlib import Path
import shutil
import sys
import time
import uuid

import psutil
import win32com.client
import win32con
import win32gui
import win32process
from win32com.shell import shell, shellcon

ROOT=Path(__file__).resolve().parents[1]


def check(out):
    import run_tests
    shortcuts=win32com.client.Dispatch("WScript.Shell")
    desktop=Path(shortcuts.SpecialFolders("Desktop"))
    real=shortcuts.CreateShortcut(str(desktop/"J.A.R.V.I.S.lnk"))
    if not (desktop/"J.A.R.V.I.S.lnk").is_file():
        raise RuntimeError("Desktop link is missing")
    target=Path(real.TargetPath)
    if (not target.is_file() or target.name.lower()!="pythonw.exe" or
        Path(real.Arguments.strip('"')).resolve()!=ROOT/"main.py" or Path(real.WorkingDirectory).resolve()!=ROOT):
        raise RuntimeError("Desktop link does not resolve to this installation")
    sandbox=run_tests.prepare_workspace()
    marker=str(sandbox/"main.py").casefold()
    def mine():
        found=[]
        for proc in psutil.process_iter(["name","cmdline"]):
            try:
                if (proc.info["name"] or "").casefold().startswith("pythonw") and any(
                        str(a).casefold()==marker for a in proc.info.get("cmdline") or []):
                    found.append(proc)
            except (OSError,psutil.Error):
                continue
        return found
    try:
        (sandbox/"config/api_keys.json").write_text('{"keys_setup_done":false}',encoding="utf8")
        source=sandbox/"core/single_instance.py"
        source.write_text(source.read_text(encoding="utf8").replace("JARVIS_Upgraded_Assistant_SingleInstance",
                          "JARVIS_Disposable_"+uuid.uuid4().hex),encoding="utf8")
        local=sandbox/"J.A.R.V.I.S.lnk"
        shutil.copy2(desktop/local.name,local)
        test=shortcuts.CreateShortcut(str(local))
        test.Arguments='"'+str(sandbox/"main.py")+'"'
        test.WorkingDirectory=str(sandbox)
        test.Save()
        # Start the actual Windows shell association with the installed interpreter.
        # Empty setup keeps the voice and provider supervisor waiting for configuration.
        os.environ.pop("PYTHONPATH",None)
        os.environ.pop("QT_QPA_PLATFORM",None)
        os.environ["JARVIS_DISABLE_INDEXING"]="1"
        start=time.monotonic()
        shell.ShellExecuteEx(lpFile=str(local), nShow=win32con.SW_SHOWNOACTIVATE)
        windows=[]
        while time.monotonic()-start < 35 and not windows:
            pids={p.pid for p in mine()}
            def inspect(hwnd,_):
                _,pid=win32process.GetWindowThreadProcessId(hwnd)
                if pid in pids and win32gui.IsWindowVisible(hwnd):
                    title=win32gui.GetWindowText(hwnd)
                    if title:
                        windows.append((hwnd,title))
            win32gui.EnumWindows(inspect,None)
            if not windows:
                time.sleep(.1)
        evidence={"shortcut":local.name,"installed_target_exists":True,"arguments_point_to_checkout":True,
                  "mode":"Windows shell launch of copied shortcut with an empty disposable configuration",
                  "window_titles":[title for _,title in windows],"visible":bool(windows),
                  "seconds":time.monotonic()-start}
        out.write_text(json.dumps(evidence,indent=2),encoding="utf8")
        return bool(windows)
    finally:
        for proc in mine():
            try:
                proc.terminate()
                proc.wait(timeout=5)
            except psutil.NoSuchProcess:
                pass
        os.chdir(ROOT)
        shutil.rmtree(sandbox,ignore_errors=True)


if __name__=="__main__":
    sys.exit(0 if check(Path(sys.argv[1]).resolve()) else 1)
