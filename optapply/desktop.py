"""The optapply desktop app: the app in a native window (pywebview; Edge WebView2 on Windows).

The server runs in this process on a free loopback port and stops when the window closes. Runs and
scheduled runs are separate processes, so closing the window never interrupts an agent that's working.
"""
import socket
import sys
import threading
import time

from optapply import paths

WINDOW_TITLE = "optapply"


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _quiet_streams() -> None:
    """Started from the shortcut (pythonw), there is no console: send output to a log file instead."""
    if sys.stdout is None or sys.stderr is None:
        log_path = paths.DATA / "logs" / "desktop.log"
        log_path.parent.mkdir(parents=True, exist_ok=True)
        stream = open(log_path, "a", encoding="utf-8", buffering=1)  # noqa: SIM115 - lives as long as the app
        sys.stdout = sys.stdout or stream
        sys.stderr = sys.stderr or stream


def _set_window_icon(window) -> None:
    """WinForms windows take the interpreter's icon; give the title bar and taskbar optapply's own."""
    if sys.platform != "win32":
        return
    try:
        from System.Drawing import Icon  # pythonnet, loaded by pywebview's WinForms backend

        icon = Icon(str(paths.ROOT / "optapply" / "web" / "static" / "icon.ico"))
        form = window.native
        form.Invoke(__import__("System").Action(lambda: setattr(form, "Icon", icon)))
    except Exception as e:  # noqa: BLE001 - cosmetic; never stop the app over an icon
        print(f"window icon: {e}", file=sys.stderr)


def main() -> None:
    _quiet_streams()
    import uvicorn
    import webview

    from optapply.cli import build_app

    port = free_port()
    server = uvicorn.Server(uvicorn.Config(build_app(port, desktop=True), host="127.0.0.1", port=port,
                                           log_level="warning"))
    thread = threading.Thread(target=server.run, name="optapply-server", daemon=True)
    thread.start()
    deadline = time.monotonic() + 15
    while not server.started and thread.is_alive() and time.monotonic() < deadline:
        time.sleep(0.05)
    if not server.started:
        raise SystemExit("optapply: the app's server didn't start; see data/logs/desktop.log")

    window = webview.create_window(WINDOW_TITLE, f"http://127.0.0.1:{port}/", width=1380, height=900,
                                   min_size=(960, 640), background_color="#0f0f0f", text_select=True)
    window.events.shown += lambda: _set_window_icon(window)
    # A fixed storage folder keeps the theme choice between launches.
    webview.start(private_mode=False, storage_path=str(paths.DATA / "webview"))
    server.should_exit = True
    thread.join(timeout=5)


if __name__ == "__main__":
    main()
