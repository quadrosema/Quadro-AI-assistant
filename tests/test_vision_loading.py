import builtins
from concurrent.futures import ThreadPoolExecutor
import importlib
import importlib.util
import json
from pathlib import Path
import sys
from types import SimpleNamespace

import numpy as np
import pytest


def load_tool():
    spec = importlib.util.spec_from_file_location('vision_tools_isolated', Path(__file__).parents[1] / 'tools' / 'vision_tools.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_registering_tool_does_not_import_optional_native_ocr_stack(monkeypatch):
    original_import = builtins.__import__
    original_dynamic = importlib.import_module
    def forbid_native(name, *args, **kwargs):
        if name.split('.')[0] in {'easyocr', 'torchvision', 'mss'}:
            raise AssertionError('Optional native libraries must not load during startup')
        return original_import(name, *args, **kwargs)
    def forbid_dynamic(name, *args, **kwargs):
        if name.split('.')[0] in {'easyocr', 'torchvision', 'mss'}:
            raise AssertionError('Optional native libraries must not load during startup')
        return original_dynamic(name, *args, **kwargs)
    monkeypatch.setattr(builtins, '__import__', forbid_native)
    monkeypatch.setattr(importlib, 'import_module', forbid_dynamic)
    module = load_tool()
    assert module.analyze_screen.name == 'analyze_screen' and module.easyocr is None


@pytest.fixture
def vision(monkeypatch):
    module = load_tool()
    monkeypatch.setitem(sys.modules, 'torch', SimpleNamespace(cuda=SimpleNamespace(
        is_available=lambda: True, mem_get_info=lambda: (8e9, 16e9))))
    return module


@pytest.mark.parametrize('error', [RuntimeError('operator torchvision::nms does not exist'),
                                  OSError('An Application Control policy has blocked this file'),
                                  ImportError('No module named easyocr')])
def test_native_load_failure_is_reported_without_capture_or_repeated_import(vision, monkeypatch, error):
    attempted = []
    def broken(name):
        attempted.append(name)
        assert name == 'easyocr', 'A failed OCR load must not collect a screenshot'
        raise error
    monkeypatch.setattr(vision.importlib, 'import_module', broken)
    for _ in range(2):
        result = json.loads(vision.analyze_screen.func())
        assert result['status'] == 'error' and result['code'] == 'ocr_dependency'
        assert str(error) in result['reason']
    assert attempted == ['easyocr']


def install_fakes(vision, monkeypatch, factory):
    class Capture:
        monitors = [{}, {'width': 1, 'height': 1}]
        def __enter__(self):
            return self
        def __exit__(self, *_args):
            pass
        def grab(self, monitor):
            return np.zeros((1, 1, 4), dtype=np.uint8)
    original = importlib.import_module
    modules = {'easyocr': SimpleNamespace(Reader=factory), 'mss': SimpleNamespace(mss=Capture), 'numpy': np}
    monkeypatch.setattr(vision.importlib, 'import_module', lambda name: modules[name] if name in modules else original(name))


def test_readers_are_cached_under_concurrent_calls(vision, monkeypatch):
    created = []
    def factory(*args, **kwargs):
        created.append(kwargs['gpu'])
        return object()
    install_fakes(vision, monkeypatch, factory)
    with ThreadPoolExecutor(max_workers=2) as pool:
        readers = list(pool.map(vision._get_reader, [True, True]))
    assert readers[0] is readers[1] and created == [True]
    assert vision._get_reader(False) is vision._get_reader(False)
    assert created == [True, False]


@pytest.mark.parametrize('failure_stage', ['initialization', 'inference'])
def test_gpu_failure_uses_cpu_and_reports_actual_device(vision, monkeypatch, failure_stage):
    created = []
    def factory(*args, gpu, **kwargs):
        created.append(gpu)
        if gpu and failure_stage == 'initialization':
            raise RuntimeError('GPU out of memory')
        def readtext(frame):
            if gpu:
                raise RuntimeError('GPU inference failed')
            return [([[0, 0], [20, 0], [20, 10], [0, 10]], 'Test', 0.95)]
        return SimpleNamespace(readtext=readtext)
    install_fakes(vision, monkeypatch, factory)
    result = json.loads(vision.analyze_screen.func())
    assert result['status'] == 'success' and result['device'] == 'CPU'
    assert result['results'][0]['text'] == 'Test' and created == [True, False]


def test_vram_veto_does_not_attempt_a_gpu_reader(vision, monkeypatch):
    created = []
    def factory(*args, gpu, **kwargs):
        created.append(gpu)
        return SimpleNamespace(readtext=lambda _frame: [])
    install_fakes(vision, monkeypatch, factory)
    result = json.loads(vision.analyze_screen.func(vram_ok=False))
    assert result['status'] == 'success' and result['device'] == 'CPU' and created == [False]
