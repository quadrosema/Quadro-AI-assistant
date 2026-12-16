"""Open the manual QR/status panel, or use --status without opening any windows."""
import argparse
import json
from pathlib import Path
import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--status', action='store_true', help='Read connection status only; no account/browser activation')
    parser.add_argument('--background', action='store_true', help='Reconnect an existing saved link without showing a window')
    args = parser.parse_args()
    if args.status:
        from core.whatsapp_connection import status
        result = status()
        print(json.dumps(result, indent=2))
        return 0 if result.get('verified') else 1
    if args.background:
        from core.whatsapp_startup import saved_link
        if not saved_link():
            print('WhatsApp needs manual pairing. Open the connection panel normally.')
            return 1
    from PySide6.QtWidgets import QApplication
    from core.whatsapp_connection import PROJECT
    from interfaces.single_instance import SingleInstance
    from core.whatsapp_companion import Companion
    from interfaces.whatsapp_pairing import PairingPanel
    app = QApplication(sys.argv[:1])
    app.setApplicationName('Jarvis WhatsApp Connection')
    app.setQuitOnLastWindowClosed(False)
    instance = SingleInstance(PROJECT / 'services' / 'whatsapp')
    if not instance.acquire(activate_existing=not args.background):
        return 0
    companion = None
    try:
        companion = Companion()
        companion.start()
        panel = PairingPanel(companion)
        instance.activated.connect(panel.restore)
        app.aboutToQuit.connect(panel.cleanup)
        if not args.background:
            panel.show()
        return app.exec()
    except Exception as exc:
        print(f'WhatsApp connection panel could not start ({type(exc).__name__}). Check Chromium and services/whatsapp/install.ps1. No credentials were printed.')
        return 1
    finally:
        if companion:
            companion.close()
        instance.release()


if __name__ == '__main__':
    sys.exit(main())
