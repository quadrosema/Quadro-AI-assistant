# senses/observer.py
"""
System telemetry observer for Jarvis V2.

Architecture Changes
────────────────────
1. Non-blocking window title via SendMessageTimeoutW (50ms hard cap).
   The old GetWindowTextW sent WM_GETTEXT as a blocking SendMessage, which
   hangs forever if the foreground window is not pumping messages. Over time
   this would exhaust the asyncio thread pool and deadlock the entire process.

2. Decoupled alert injection. Observer no longer calls graph.ainvoke().
   Instead, threshold breaches are written to a thread-safe module-level
   buffer (_pending_alerts). The fetch_context graph node drains this buffer
   at the start of every turn and injects alerts as SystemMessages.
   This eliminates the race condition where Observer alerts and user turns
   competed for the same LangGraph thread_id checkpoint history.

3. [V2.2] Advanced Hardware Telemetry via pynvml.
   GPU core utilization and precise VRAM GB metrics (used/total/free) are
   captured once per call via a lazily-initialized nvml handle for device 0.
   Network I/O deltas (upload/download MB between ticks) are tracked via a
   module-level psutil counter snapshot. All new metrics are non-blocking
   and fail silently if pynvml is unavailable.
"""

import asyncio
import ctypes
import threading
import time
import yaml
import psutil

try:
    import sentry_sdk
except ImportError:
    class sentry_sdk:  # type: ignore
        """No-op stub — sentry-sdk not installed."""
        @staticmethod
        def capture_exception(e):
            pass


# ── [V2.2] pynvml — NVIDIA Management Library ────────────────────────────────
# Imported inside a try/except so the system works on non-NVIDIA or headless
# machines where pynvml is not installed.

_nvml_available = False
_nvml_handle    = None

try:
    import pynvml
    pynvml.nvmlInit()
    # Dynamically locate the discrete NVIDIA/RTX GPU rather than blindly
    # assuming index 0, which may be an iGPU or a non-rendering device.
    _device_count = pynvml.nvmlDeviceGetCount()
    for _i in range(_device_count):
        _h = pynvml.nvmlDeviceGetHandleByIndex(_i)
        _name = pynvml.nvmlDeviceGetName(_h)
        # Accept bytes (older pynvml) or str (newer pynvml)
        if isinstance(_name, bytes):
            _name = _name.decode("utf-8", errors="replace")
        if "RTX" in _name or "NVIDIA" in _name:
            _nvml_handle = _h
            print(f"[Observer] pynvml targeting GPU {_i}: {_name}")
            break
    if _nvml_handle is not None:
        _nvml_available = True
    else:
        print("[Observer] pynvml: no RTX/NVIDIA device found — GPU telemetry disabled.")
except Exception as _nvml_init_err:
    print(f"[Observer] pynvml init failed (non-fatal): {_nvml_init_err}")


# ── [V2.2] Network I/O delta tracker ─────────────────────────────────────────
# We keep a snapshot of the last psutil net_io_counters reading so each call
# to get_system_context() returns MB *delta* since the previous call rather
# than a cumulative counter, which is meaningless in context.

_net_lock          = threading.Lock()
_last_net_snapshot = psutil.net_io_counters()


def _get_net_deltas() -> tuple[float, float]:
    """
    Returns (upload_mb_delta, download_mb_delta) since the last call.
    Thread-safe. Rounds to 3 decimal places.
    """
    global _last_net_snapshot
    current = psutil.net_io_counters()
    with _net_lock:
        prev = _last_net_snapshot
        _last_net_snapshot = current
    upload_mb   = round((current.bytes_sent - prev.bytes_sent)   / 1_048_576, 3)
    download_mb = round((current.bytes_recv - prev.bytes_recv)   / 1_048_576, 3)
    return max(upload_mb, 0.0), max(download_mb, 0.0)


# ── Win32 constants ───────────────────────────────────────────────────────────

_WM_GETTEXT         = 0x000D
_SMTO_ABORTIFHUNG   = 0x0002   # return immediately if window is hung
_WINDOW_TIMEOUT_MS  = 50       # hard cap: abort if no response within 50ms
_WINDOW_BUFF_SIZE   = 512      # max window title characters

# ── VRAM safety threshold ─────────────────────────────────────────────────────
# Coqui XTTS v2 requires at least 2.5 GB free VRAM to run inference safely.
_VRAM_FLOOR_GB = 2.5


# ── Module-level telemetry alert buffer ───────────────────────────────────────

_alert_lock     = threading.Lock()
_pending_alerts: list[str] = []


def get_pending_alerts() -> list[str]:
    """
    Thread-safe drain of the telemetry alert buffer.

    Called by fetch_context at the start of every graph turn. Returns all
    queued alert strings and clears the buffer atomically. Returns an empty
    list when no thresholds have been breached since the last call.
    """
    with _alert_lock:
        alerts = list(_pending_alerts)
        _pending_alerts.clear()
    return alerts


# ── CPU refresh daemon ────────────────────────────────────────────────────────

_cpu_stop_event = threading.Event()

def _cpu_refresh_loop(interval: int = 5) -> None:
    """
    Background daemon that keeps psutil's CPU sample cache warm.
    Calls cpu_percent(interval=1) — the 1-second blocking sample is fine here
    since it runs on its own daemon thread. interval=None in get_system_context
    then returns instantly from the internal cache.
    """
    while not _cpu_stop_event.is_set():
        try:
            psutil.cpu_percent(interval=1)
        except Exception:
            pass
        if _cpu_stop_event.wait(timeout=interval - 1): break


_cpu_thread = None

def _ensure_cpu_thread():
    global _cpu_thread
    if _cpu_thread is None:
        _cpu_thread = threading.Thread(target=_cpu_refresh_loop, daemon=True, name="cpu-refresh")
        _cpu_thread.start()


# ── System context snapshot ───────────────────────────────────────────────────

def get_system_context() -> dict:
    """
    Synchronously capture live system telemetry. Safe to call from any thread.

    Window title uses SendMessageTimeoutW with SMTO_ABORTIFHUNG so a frozen
    foreground window cannot block the caller for more than 50ms.
    CPU/RAM data are read from psutil's internal cache (warmed by the daemon).
    GPU metrics are pulled from pynvml if available (V2.2).
    Network deltas are computed against the previous snapshot (V2.2).
    """
    _ensure_cpu_thread()
    context = {
        "active_window":   None,
        "cpu_percent":     0.0,
        "ram_percent":     0.0,
        # V2.2 — GPU / VRAM
        # Fail-deadly: default False so the audio pipeline is blocked if the
        # VRAM query never runs. Flips to True only when math confirms >= 2.5 GB free.
        "gpu_util_percent": 0.0,
        "vram_used_gb":    0.0,
        "vram_total_gb":   0.0,
        "vram_ok":         False,
        # V2.2 — Network deltas
        "net_upload_mb":   0.0,
        "net_download_mb": 0.0,
    }

    # 1. Active window — timeout-aware to survive hung processes
    try:
        user32 = ctypes.windll.user32
        hwnd = user32.GetForegroundWindow()
        if hwnd:
            buff      = ctypes.create_unicode_buffer(_WINDOW_BUFF_SIZE)
            dw_result = ctypes.c_ulong(0)
            ret = user32.SendMessageTimeoutW(
                hwnd,
                ctypes.c_uint(_WM_GETTEXT),
                ctypes.c_uint(_WINDOW_BUFF_SIZE),
                buff,
                ctypes.c_uint(_SMTO_ABORTIFHUNG),
                ctypes.c_uint(_WINDOW_TIMEOUT_MS),
                ctypes.byref(dw_result),
            )
            if ret and dw_result.value > 0:
                context["active_window"] = buff.value
    except Exception as e:
        print(f"[Observer] Failed to get active window: {e}")

    # 2. CPU and RAM from psutil cache (non-blocking — daemon warms the cache)
    try:
        context["cpu_percent"] = psutil.cpu_percent(interval=None)
        context["ram_percent"] = psutil.virtual_memory().percent
    except Exception as e:
        print(f"[Observer] Failed to get CPU/RAM metrics: {e}")

    # 3. [V2.2] GPU core utilization and VRAM via pynvml
    # vram_ok is already False by default. It ONLY flips True when the math
    # explicitly proves (total_gb - used_gb) >= 2.5 GB — the Proof Gate.
    _active_handle = _nvml_handle  # use module-level handle resolved at init
    if not _nvml_available or _active_handle is None:
        # pynvml unavailable (non-NVIDIA machine) — unblock the audio pipeline.
        context["vram_ok"] = True
    else:
        try:
            util     = pynvml.nvmlDeviceGetUtilizationRates(_active_handle)
            mem      = pynvml.nvmlDeviceGetMemoryInfo(_active_handle)
            used_gb  = round(mem.used  / 1_073_741_824, 2)
            total_gb = round(mem.total / 1_073_741_824, 2)

            context["gpu_util_percent"] = util.gpu
            context["vram_used_gb"]     = used_gb
            context["vram_total_gb"]    = total_gb

            # ── THE PROOF GATE ────────────────────────────────────────────────
            # vram_ok is ONLY True when arithmetic explicitly proves safety.
            # We compute free from (total - used) rather than mem.free to
            # avoid driver-reported inconsistencies on some NVIDIA firmware.
            free_gb = round(total_gb - used_gb, 2)
            context["vram_ok"] = free_gb >= _VRAM_FLOOR_GB
            # ─────────────────────────────────────────────────────────────────

        except Exception as e:
            # Any pynvml failure mid-tick: GPU values stay 0.0, vram_ok stays False.
            # The audio pipeline is protected — do NOT flip vram_ok to True here.
            print(f"[Observer] pynvml query failed — vram_ok=False: {e}")

    # 4. [V2.2] Network I/O delta since last tick
    try:
        upload_mb, download_mb = _get_net_deltas()
        context["net_upload_mb"]   = upload_mb
        context["net_download_mb"] = download_mb
    except Exception as e:
        print(f"[Observer] Failed to get network deltas: {e}")

    return context


# ── Observer class ────────────────────────────────────────────────────────────

class Observer:
    """
    Background telemetry collector.

    Polls system metrics every 5 seconds and writes threshold alerts to the
    module-level _pending_alerts buffer. Completely decoupled from the graph:
    it never calls ainvoke() and never acquires the graph lock. The buffer is
    drained safely by fetch_context at the start of each graph turn.
    """

    def __init__(self) -> None:
        self.last_alert_time: dict[str, float] = {"cpu": 0.0, "ram": 0.0}
        self._stop_event = _cpu_stop_event

        from config.settings import get_thresholds
        config = get_thresholds()
        self.sys_config = config.get("system", {})
        self.cooldown   = config.get("cooldowns", {}).get("default", 5)

    def stop(self) -> None:
        """Gracefully stop the observer and its background thread."""
        self._stop_event.set()
        global _cpu_thread
        if _cpu_thread and _cpu_thread.is_alive():
            _cpu_thread.join(timeout=1.0)

    async def poll(self) -> None:
        """Single telemetry snapshot and threshold evaluation."""
        ctx = await asyncio.to_thread(get_system_context)
        now = time.time()
        alerts: list[str] = []

        # CPU thresholds (critical → warning, highest first)
        cpu_percent = ctx.get("cpu_percent", 0)
        cpu_config  = self.sys_config.get("cpu", {})
        if cpu_percent >= cpu_config.get("critical", 95):
            alerts.append(f"CPU at {cpu_percent}% — critical threshold breached")
        elif cpu_percent >= cpu_config.get("warning", 85):
            alerts.append(f"CPU at {cpu_percent}% — warning threshold breached")

        # RAM thresholds
        ram_percent = ctx.get("ram_percent", 0)
        ram_config  = self.sys_config.get("ram", {})
        if ram_percent >= ram_config.get("critical", 90):
            alerts.append(f"RAM at {ram_percent}% — critical threshold breached")
        elif ram_percent >= ram_config.get("warning", 80):
            alerts.append(f"RAM at {ram_percent}% — warning threshold breached")

        # Per-sensor independent debounce (CPU spike won't suppress a RAM alert)
        cpu_alerts = [a for a in alerts if a.startswith("CPU")]
        ram_alerts = [a for a in alerts if a.startswith("RAM")]

        debounced: list[str] = []
        if cpu_alerts and (now - self.last_alert_time["cpu"]) > self.cooldown:
            self.last_alert_time["cpu"] = now
            debounced.extend(cpu_alerts)
        if ram_alerts and (now - self.last_alert_time["ram"]) > self.cooldown:
            self.last_alert_time["ram"] = now
            debounced.extend(ram_alerts)

        # Write to shared buffer — fetch_context drains this at graph turn start.
        if debounced:
            alert_text = "SYSTEM TELEMETRY ALERT:\n" + "\n".join(debounced)
            with _alert_lock:
                _pending_alerts.append(alert_text)

    async def run(self) -> None:
        """Background polling loop. Sentry-wrapped to catch silent thread deaths."""
        while True:
            try:
                await self.poll()
            except asyncio.CancelledError:
                break   # expected during teardown
            except Exception as e:
                sentry_sdk.capture_exception(e)
                print(f"[Observer] Exception in polling loop: {e}")
            await asyncio.sleep(5)
