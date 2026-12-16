"""Windows sign-in entry point. Keeps the GUI hidden and boot errors inspectable."""
import os
import sys
import traceback
from pathlib import Path


def main():
    root = Path(__file__).resolve().parent
    os.chdir(root)
    log_path = root / "data" / "startup.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with log_path.open("a", encoding="utf-8", buffering=1) as log:
        # pythonw.exe has no console streams. Give boot diagnostics and
        # faulthandler a real writable stream before main.py is imported.
        sys.stdout = sys.stderr = log
        try:
            from gui_live import main as run_gui
            sys.argv = [str(root / "gui_live.py"), "--hidden"]
            run_gui()
        except BaseException:
            traceback.print_exc(file=log)
            raise


if __name__ == "__main__":
    main()
