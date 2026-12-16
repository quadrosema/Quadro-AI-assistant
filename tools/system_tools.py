# tools/system_tools.py
"""
Windows system tools for Jarvis V2.

COM / STA Architecture
──────────────────────
A single persistent daemon thread (_com_thread) owns the STA COM apartment:
  • comtypes.CoInitialize() is called ONCE when the thread starts.
  • comtypes.CoUninitialize() is called ONCE when the thread exits cleanly.
  • All pycaw / pywinauto calls are dispatched via queue.Queue, eliminating
    the per-call CoInitialize/CoUninitialize cycling that caused
    RPC_E_CHANGED_MODE errors on shared asyncio thread-pool threads.

GC Safety
──────────
Exception handlers in each _raw function call traceback.clear_frames() to
break the reference cycle between the exception's __traceback__ attribute and
the local stack frame. Without this, the GC holds COM proxy objects alive
after the function returns, causing Win32 Access Violations when it later
calls Release() on a destroyed STA apartment.
"""

import asyncio
import json
import re
import queue
import threading
import traceback
import uuid
import psutil
import gc
import comtypes
import pywinauto
from tools.windows_apps import open_application_raw
from core.control_policy import background_block
from core.agent_contracts import current_execution
from langchain_core.tools import tool
from pycaw.pycaw import AudioUtilities, IAudioEndpointVolume
from comtypes import CLSCTX_ALL
from ctypes import cast, POINTER


# ── Persistent STA COM Worker Thread ─────────────────────────────────────────

_com_queue: queue.Queue = queue.Queue()
_com_results: dict = {}
_com_events: dict = {}
_com_state_lock = threading.Lock()   # guards _com_results and _com_events dicts


def _com_worker() -> None:
    """
    Long-lived STA thread that processes all Win32 COM operations.

    CoInitialize(STA) is called once at thread startup. All work arrives via
    _com_queue as (req_id, fn, args) tuples. Results are stored in _com_results
    and signalled via threading.Event, which async callers wait on via
    loop.run_in_executor so the main event loop is never blocked.
    """
    comtypes.CoInitialize()
    try:
        while True:
            item = _com_queue.get()
            if item is None:          # shutdown sentinel
                break
            req_id, fn, args, action = item
            with _com_state_lock:
                if req_id not in _com_events:
                    continue  # Cancelled/timed out before execution; never run it later.
            try:
                # Re-check when dequeued: background mode may have changed while waiting.
                result = background_block(action) or fn(*args)
            except Exception as exc:
                # Clear frame references to prevent GC from holding COM proxies
                # alive after the exception object is collected.
                traceback.clear_frames(exc.__traceback__)
                result = json.dumps({
                    "status": "error",
                    "action": "com_dispatch",
                    "reason": str(exc),
                })
            with _com_state_lock:
                _com_results[req_id] = result
                event = _com_events.get(req_id)
                if event is not None:
                    event.set()
                else:
                    _com_results.pop(req_id, None)
                
            # Force GC on the COM thread.
            # comtypes creates hidden global proxy objects that can leak across thread
            # boundaries. If the main thread's GC sweeps them, the main thread will
            # call Release() on a COM object it doesn't own, causing a Win32 Access Violation.
            gc.collect()
    finally:
        comtypes.CoUninitialize()


_com_thread = None

def _ensure_com_thread():
    global _com_thread
    if _com_thread is None:
        _com_thread = threading.Thread(target=_com_worker, daemon=True, name="com-worker")
        _com_thread.start()


async def _call_com(fn, *args, action: str) -> str:
    """
    Dispatch a callable to the COM worker thread and await its result.

    Blocks the calling coroutine (non-blocking to the event loop) by waiting
    on a threading.Event via loop.run_in_executor. Includes a 30-second
    safety timeout to prevent permanent suspension if the COM thread hangs.
    """
    blocked = background_block(action)
    if blocked:
        return blocked
    req_id = uuid.uuid4().hex
    _ensure_com_thread()
    event = threading.Event()
    with _com_state_lock:
        _com_events[req_id] = event
    _com_queue.put((req_id, fn, args, action))

    loop = asyncio.get_running_loop()
    try:
        await loop.run_in_executor(None, lambda: event.wait(timeout=30.0))
        with _com_state_lock:
            return _com_results.pop(req_id, json.dumps({
                "status": "error", "action": action,
                "reason": "COM worker did not respond within 30 seconds. An already-started action may still finish.",
            }))
    finally:
        with _com_state_lock:
            _com_events.pop(req_id, None)
            _com_results.pop(req_id, None)


def shutdown_com_worker() -> None:
    """
    Send the shutdown sentinel and join the COM thread.
    Call from JarvisApplication.teardown() for clean process exit.
    """
    global _com_thread
    if _com_thread is not None:
        # Drain the queue to ensure the sentinel is processed immediately
        while not _com_queue.empty():
            try:
                _com_queue.get_nowait()
            except queue.Empty:
                break
                
        _com_queue.put(None)
        _com_thread.join(timeout=5.0)
        _com_thread = None


# ── Raw COM functions (dispatched to _com_thread — no CoInit/CoUninit here) ──

def _set_volume_raw(level: int) -> str:
    """Raw pycaw logic. Executes on the persistent STA COM thread."""
    devices = None
    interface = None
    volume = None
    try:
        devices = AudioUtilities.GetSpeakers()
        # Newer pycaw versions wrap IMMDevice — raw COM object is at ._dev.
        interface = devices._dev.Activate(IAudioEndpointVolume._iid_, CLSCTX_ALL, None)
        volume = cast(interface, POINTER(IAudioEndpointVolume))
        volume.SetMasterVolumeLevelScalar(level / 100.0, None)
        return json.dumps({
            "status": "success",
            "action": "set_volume",
            "reason": f"Master volume set to {level}%.",
        })
    except Exception as exc:
        traceback.clear_frames(exc.__traceback__)
        return json.dumps({
            "status": "error",
            "action": "set_volume",
            "reason": str(exc),
        })
    finally:
        # Explicit del before returning ensures COM proxies are released
        # while the STA apartment is still alive on this thread.
        del volume
        del interface
        del devices


def _focus_window_raw(window_title: str) -> str:
    """Raw pywinauto UIA logic. Executes on the persistent STA COM thread."""
    all_windows = None
    matches = None
    try:
        all_windows = pywinauto.Desktop(backend="win32").windows()
        matches = [w for w in all_windows if window_title.lower() in w.window_text().lower()]
        if not matches:
            return json.dumps({
                "status": "error",
                "action": "focus_window",
                "reason": f"No open window matched the title '{window_title}'.",
            })
        matches[0].set_focus()
        return json.dumps({
            "status": "success",
            "action": "focus_window",
            "reason": f"Focused window: '{matches[0].window_text()}'.",
        })
    except Exception as exc:
        traceback.clear_frames(exc.__traceback__)
        return json.dumps({
            "status": "error",
            "action": "focus_window",
            "reason": str(exc),
        })
    finally:
        del matches
        del all_windows


# ── @tool wrappers ────────────────────────────────────────────────────────────

@tool
async def open_application(app_name: str) -> str:
    """Find and open an installed Windows application by name; ask if ambiguous."""
    return await _call_com(open_application_raw, app_name, action='open_application')


@tool
def kill_process(process_name: str, confirmation: bool = False) -> str:
    """DESTRUCTIVE: Terminate all running processes matching the given name. Requires direct voice command. Set confirmation=True if explicitly confirmed by the user."""
    blocked = background_block('kill_process')
    if blocked:
        return blocked
    killed = []
    try:
        target = process_name.lower().strip()
        if not target.endswith(".exe"):
            target += ".exe"
            
        for proc in psutil.process_iter(["name", "pid"]):
            if proc.info["name"] and target == proc.info["name"].lower():
                proc.terminate()
                killed.append(f"{proc.info['name']} (PID {proc.info['pid']})")
        if not killed:
            return json.dumps({
                "status": "error",
                "action": "kill_process",
                "reason": f"No running process matching '{process_name}' was found.",
            })
        return json.dumps({
            "status": "success",
            "action": "kill_process",
            "reason": f"Terminated: {', '.join(killed)}.",
        })
    except Exception as e:
        return json.dumps({
            "status": "error",
            "action": "kill_process",
            "reason": str(e),
        })


@tool
async def set_volume(level: int) -> str:
    """Set the Windows master volume to a percentage between 0 and 100."""
    execution = current_execution.get()
    goal = execution.user_goal if execution else ''
    if re.search(r'\bspotify\b', goal, re.I) and not re.search(r'\b(master|system|windows|overall|computer)\s+(volume|sound)\b', goal, re.I):
        return json.dumps({'status': 'blocked', 'action': 'set_volume',
            'reason': 'Spotify-specific volume must use spotify_volume. Windows master volume was not changed.'})
    if not 0 <= level <= 100:
        return json.dumps({
            "status": "error",
            "action": "set_volume",
            "reason": f"Volume level {level} is out of range. Must be between 0 and 100.",
        })
    return await _call_com(_set_volume_raw, level, action='set_volume')


@tool
async def focus_window(window_title: str) -> str:
    """Bring a window to the foreground by matching a partial window title string."""
    return await _call_com(_focus_window_raw, window_title, action='focus_window')


# ── [V2.2] Phase 2: Deep Win32 Claws ─────────────────────────────────────────
# Raw functions run exclusively on the persistent STA _com_thread.
# pywin32 (win32gui, win32con, win32process, win32api) must never be called
# from asyncio coroutines or the thread-pool — doing so causes fatal
# RPC_E_CHANGED_MODE COM apartment violations.

import win32gui
import win32con
import win32process
import win32api


# ── Priority class constants exposed to the LLM ───────────────────────────────
_PRIORITY_MAP = {
    "realtime":    win32process.REALTIME_PRIORITY_CLASS,
    "high":        win32process.HIGH_PRIORITY_CLASS,
    "above_normal":win32process.ABOVE_NORMAL_PRIORITY_CLASS,
    "normal":      win32process.NORMAL_PRIORITY_CLASS,
    "below_normal":win32process.BELOW_NORMAL_PRIORITY_CLASS,
    "idle":        win32process.IDLE_PRIORITY_CLASS,
}


def _manage_window_layout_raw(
    partial_title: str,
    action: str,
    x: int = 0,
    y: int = 0,
    width: int = 800,
    height: int = 600,
) -> str:
    """
    Raw win32gui window management. Executes on the persistent STA COM thread.

    action values:
      minimize  — SW_MINIMIZE
      maximize  — SW_MAXIMIZE
      restore   — SW_RESTORE
      move      — SetWindowPos to (x, y, width, height)
    """
    hwnd = None
    try:
        def _enum_callback(h, results):
            title = win32gui.GetWindowText(h)
            if partial_title.lower() in title.lower() and win32gui.IsWindowVisible(h):
                results.append(h)

        matches = []
        win32gui.EnumWindows(_enum_callback, matches)

        if not matches:
            return json.dumps({
                "status": "error",
                "action": "manage_window_layout",
                "reason": f"No visible window matched partial title '{partial_title}'.",
            })

        hwnd = matches[0]
        title = win32gui.GetWindowText(hwnd)
        act = action.lower().strip()

        if act == "minimize":
            win32gui.ShowWindow(hwnd, win32con.SW_MINIMIZE)
        elif act == "maximize":
            win32gui.ShowWindow(hwnd, win32con.SW_MAXIMIZE)
        elif act == "restore":
            win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)
        elif act == "move":
            # SWP_NOZORDER keeps the window's Z-order intact during resize.
            win32gui.SetWindowPos(
        hwnd,
                win32con.HWND_TOP,
                x, y, width, height,
                win32con.SWP_NOZORDER,
            )
        else:
            return json.dumps({
                "status": "error",
                "action": "manage_window_layout",
                "reason": f"Unknown action '{action}'. Valid: minimize, maximize, restore, move.",
            })

        return json.dumps({
            "status": "success",
            "action": "manage_window_layout",
            "reason": f"Action '{act}' applied to window '{title}'.",
        })
    except Exception as exc:
        traceback.clear_frames(exc.__traceback__)
        return json.dumps({
            "status": "error",
            "action": "manage_window_layout",
            "reason": str(exc),
        })


def _set_process_priority_raw(process_name: str, priority: str) -> str:
    """
    Raw win32process priority adjustment. Executes on the persistent STA COM thread.

    Finds a running process by exact .exe name via psutil, opens a Win32 handle,
    and adjusts its priority class. Requires the process to be accessible from
    the current user context.
    """
    handle = None
    try:
        target = process_name.lower().strip()
        if not target.endswith(".exe"):
            target += ".exe"

        priority_key = priority.lower().strip()
        if priority_key not in _PRIORITY_MAP:
            return json.dumps({
                "status": "error",
                "action": "set_process_priority",
                "reason": (
                    f"Unknown priority '{priority}'. "
                    f"Valid values: {', '.join(_PRIORITY_MAP.keys())}."
                ),
            })
        priority_class = _PRIORITY_MAP[priority_key]

        # Find target PID via psutil (safe cross-thread read).
        pid = None
        for proc in psutil.process_iter(["name", "pid"]):
            if proc.info["name"] and proc.info["name"].lower() == target:
                pid = proc.info["pid"]
                break

        if pid is None:
            return json.dumps({
                "status": "error",
                "action": "set_process_priority",
                "reason": f"No running process found matching '{process_name}'.",
            })

        # Open the process handle with PROCESS_SET_INFORMATION rights.
        handle = win32api.OpenProcess(
            win32con.PROCESS_SET_INFORMATION | win32con.PROCESS_QUERY_INFORMATION,
            False,
            pid,
        )
        win32process.SetPriorityClass(handle, priority_class)

        return json.dumps({
            "status": "success",
            "action": "set_process_priority",
            "reason": f"Process '{process_name}' (PID {pid}) priority set to '{priority_key}'.",
        })
    except Exception as exc:
        traceback.clear_frames(exc.__traceback__)
        return json.dumps({
            "status": "error",
            "action": "set_process_priority",
            "reason": str(exc),
        })
    finally:
        # Explicitly close the Win32 handle to prevent resource leaks.
        if handle is not None:
            try:
                win32api.CloseHandle(handle)
            except Exception:
                pass


# ── @tool wrappers for Phase 2 ────────────────────────────────────────────────

@tool
async def manage_window_layout(
    partial_title: str,
    action: str,
    x: int = 0,
    y: int = 0,
    width: int = 800,
    height: int = 600,
) -> str:
    """
    Manipulate the position or state of an open Windows application window.

    Use this tool to minimize, maximize, restore, or move/resize a window.
    Find the target window by supplying a partial match of its title bar text.

    Parameters
    ----------
    partial_title : str
        A partial, case-insensitive substring of the target window's title bar text.
        Example: "Visual Studio Code", "Discord", "Chrome".
    action : str
        The operation to perform. Must be one of:
        - "minimize"  — Minimizes the window to the taskbar.
        - "maximize"  — Maximizes the window to fill the screen.
        - "restore"   — Restores the window to its previous normal size.
        - "move"      — Moves and resizes the window to the specified x, y, width, height.
    x : int, optional
        Left edge screen coordinate in pixels. Only used when action is "move". Default 0.
    y : int, optional
        Top edge screen coordinate in pixels. Only used when action is "move". Default 0.
    width : int, optional
        Window width in pixels. Only used when action is "move". Default 800.
    height : int, optional
        Window height in pixels. Only used when action is "move". Default 600.

    Returns a JSON status dict indicating success or failure with a reason string.
    """
    return await _call_com(
        _manage_window_layout_raw, partial_title, action, x, y, width, height,
        action='manage_window_layout'
    )


@tool
async def set_process_priority(process_name: str, priority: str, confirmation: bool = False) -> str:
    """
    Adjust the CPU scheduling priority class of a running Windows process.

    Use this to boost active workloads (e.g., a build tool) or throttle background
    tasks (e.g., an indexer) that are hogging CPU cycles.

    Parameters
    ----------
    process_name : str
        The exact executable filename of the target process, with or without '.exe'.
        Example: "python.exe", "chrome", "blender.exe".
    priority : str
        The target priority class. Must be one of:
        - "realtime"     — Highest. Preempts nearly everything. Use with extreme caution.
        - "high"         — Above normal OS scheduling. Suitable for time-sensitive tasks.
        - "above_normal" — Slightly elevated. A safe boost for active workloads.
        - "normal"       — The Windows default for most applications.
        - "below_normal" — Slightly reduced. Good for non-urgent background tasks.
        - "idle"         — Lowest. The process only runs when the CPU has nothing else to do.

    Returns a JSON status dict indicating success or failure with a reason string.
    """
    return await _call_com(_set_process_priority_raw, process_name, priority, action='set_process_priority')

