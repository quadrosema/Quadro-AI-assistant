# tools/vision_tools.py
"""
Jarvis V2.2 Phase 3 — Spatial Awareness & Visual Context (The Eyes).

Optional desktop OCR using mss and EasyOCR. Native OCR dependencies are loaded
on first use, not while the tool registry or GUI starts. Native-loader failures
produce an OCR-only error before screen capture and are cached until restart.

GPU selection requires both the caller's VRAM permission and sufficient live
free memory. GPU failures can fall back to CPU. A lock protects lazy imports and
separate cached GPU/CPU readers. First-use latency includes model loading.
"""

import json
import importlib
import threading
import traceback

from langchain_core.tools import tool


# ── Reader cache ──────────────────────────────────────────────────────────────

_reader_lock     = threading.Lock()
_reader_gpu: "easyocr.Reader | None" = None
_reader_cpu: "easyocr.Reader | None" = None
easyocr = None  # Optional native stack: never import it while registering tools.
_ocr_import_error = None


class OCRDependencyError(RuntimeError):
    pass

# Minimum OCR confidence to include a result in the output payload.
# Filters out single-pixel noise and low-quality partial matches.
_CONFIDENCE_THRESHOLD = 0.30

# Maximum results returned to the LLM — keeps the context payload lean.
_MAX_RESULTS = 200


def _get_reader(use_gpu: bool) -> "easyocr.Reader":
    """
    Return a cached easyocr.Reader for the requested device, initializing
    lazily on first call. Thread-safe via _reader_lock.
    """
    global _reader_gpu, _reader_cpu, easyocr, _ocr_import_error
    with _reader_lock:
        if _ocr_import_error is not None:
            raise OCRDependencyError(_ocr_import_error)
        if easyocr is None:
            try:
                easyocr = importlib.import_module('easyocr')
            except Exception as exc:
                # Native-loader failures can be RuntimeError/OSError, including
                # missing torchvision operators. They are not just ImportError.
                _ocr_import_error = f'{type(exc).__name__}: {exc}'
                raise OCRDependencyError(_ocr_import_error) from exc
        if use_gpu:
            if _reader_gpu is None:
                print("[Vision] Initializing EasyOCR reader on GPU...")
                _reader_gpu = easyocr.Reader(["en"], gpu=True, verbose=False)
                print("[Vision] EasyOCR GPU reader ready.")
            return _reader_gpu
        else:
            if _reader_cpu is None:
                print("[Vision] Initializing EasyOCR reader on CPU...")
                _reader_cpu = easyocr.Reader(["en"], gpu=False, verbose=False)
                print("[Vision] EasyOCR CPU reader ready.")
            return _reader_cpu


def _bbox_to_center(bbox: list) -> tuple[int, int, int, int]:
    """
    Convert easyocr's 4-corner bounding box to (center_x, center_y, width, height).

    easyocr returns: [[x1,y1], [x2,y1], [x2,y2], [x1,y2]]
    """
    xs = [pt[0] for pt in bbox]
    ys = [pt[1] for pt in bbox]
    x1, x2 = int(min(xs)), int(max(xs))
    y1, y2 = int(min(ys)), int(max(ys))
    cx = (x1 + x2) // 2
    cy = (y1 + y2) // 2
    w  = x2 - x1
    h  = y2 - y1
    return cx, cy, w, h


# ── @tool ─────────────────────────────────────────────────────────────────────

@tool
def analyze_screen(vram_ok: bool = True) -> str:
    """
    Take a live screenshot of the primary monitor and extract all visible text
    with exact X/Y coordinates and bounding box dimensions using local OCR.

    Use this tool to take a live screenshot and extract the exact X/Y
    coordinates of text or buttons on the screen. Returns structured layout
    geometry that can be used for reporting positions or guiding automation.

    Parameters
    ----------
    vram_ok : bool
        Pass the current vram_ok value from JarvisState.
        - True  -> GPU is allowed when sufficient free VRAM is available.
        - False -> OCR stays on CPU to preserve VRAM for the audio pipeline.

    Returns
    -------
    str
        A JSON string with a "results" array on success:
            {"status": "success", "count": N, "results": [
                {"text": "Submit", "x": 450, "y": 600, "w": 80, "h": 24, "confidence": 0.97},
                ...
            ]}
        Or a JSON error object on failure:
            {"status": "error", "reason": "..."}
    """
    # ── VRAM safety gate: select inference device dynamically ─────────────────
    try:
        import torch
        if torch.cuda.is_available():
            free_vram, _ = torch.cuda.mem_get_info()
            use_gpu = vram_ok and (free_vram / 1e9) >= 2.5
        else:
            use_gpu = False
    except Exception:
        use_gpu = False

    # Verify OCR availability before collecting any screen contents.
    try:
        reader = _get_reader(use_gpu)
    except OCRDependencyError as exc:
        return json.dumps({'status': 'error', 'action': 'analyze_screen', 'code': 'ocr_dependency',
            'reason': f'Screen OCR is unavailable: {exc}. Other Jarvis tools remain available. Restart Jarvis after repairing the dependency.'})
    except Exception as exc:
        if use_gpu:
            try:
                reader = _get_reader(False)
                use_gpu = False
            except Exception as fallback_exc:
                return json.dumps({'status': 'error', 'action': 'analyze_screen',
                    'reason': f'OCR reader initialization failed on GPU and CPU: {type(fallback_exc).__name__}: {fallback_exc}'})
        else:
            return json.dumps({'status': 'error', 'action': 'analyze_screen',
                'reason': f'OCR reader initialization failed: {type(exc).__name__}: {exc}'})

    # ── Screen capture ────────────────────────────────────────────────────────
    try:
        mss = importlib.import_module('mss')
        np = importlib.import_module('numpy')
        with mss.mss() as sct:
            monitor = sct.monitors[1]   # index 1 = primary monitor
            raw = sct.grab(monitor)
            frame = np.array(raw)[:, :, :3][:, :, ::-1]   # BGRA -> RGB
    except Exception as exc:
        traceback.clear_frames(exc.__traceback__)
        return json.dumps({'status': 'error', 'action': 'analyze_screen',
                           'reason': f'Screen capture failed: {type(exc).__name__}: {exc}'})

    # ── OCR ───────────────────────────────────────────────────────────────────
    try:
        results = reader.readtext(frame)
    except Exception as exc:
        traceback.clear_frames(exc.__traceback__)
        # If GPU init fails mid-run (e.g. OOM), attempt a graceful CPU fallback.
        if use_gpu:
            try:
                print("[Vision] GPU OCR failed -- falling back to CPU.")
                reader  = _get_reader(use_gpu=False)
                results = reader.readtext(frame)
                use_gpu = False
            except Exception as fallback_exc:
                traceback.clear_frames(fallback_exc.__traceback__)
                return json.dumps({
                    "status": "error",
                    "action": "analyze_screen",
                    "reason": f"OCR failed on both GPU and CPU: {fallback_exc}",
                })
        else:
            return json.dumps({
                "status": "error",
                "action": "analyze_screen",
                "reason": f"OCR failed on CPU: {exc}",
            })

    # ── Format output ─────────────────────────────────────────────────────────
    output = []
    for bbox, text, confidence in results:
        if confidence < _CONFIDENCE_THRESHOLD:
            continue
        cx, cy, w, h = _bbox_to_center(bbox)
        output.append({
            "text":       text.strip(),
            "x":          cx,
            "y":          cy,
            "w":          w,
            "h":          h,
            "confidence": round(float(confidence), 2),
        })

    # Sort top-to-bottom, left-to-right — mirrors natural reading order so
    # the LLM can reason about layout without additional spatial processing.
    output.sort(key=lambda r: (r["y"], r["x"]))

    # Cap payload size to protect the LLM context window.
    truncated = len(output) > _MAX_RESULTS
    output    = output[:_MAX_RESULTS]

    device_used = "GPU" if use_gpu else "CPU"
    print(f"[Vision] analyze_screen: {len(output)} regions detected ({device_used}).")

    return json.dumps({
        "status":    "success",
        "action":    "analyze_screen",
        "device":    device_used,
        "count":     len(output),
        "truncated": truncated,
        "results":   output,
    }, ensure_ascii=False)
