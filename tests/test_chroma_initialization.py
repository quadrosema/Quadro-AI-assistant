from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
import sys
import time
import pytest
from core import memory


@pytest.fixture(autouse=True)
def isolated_memory(monkeypatch):
    monkeypatch.setattr(memory, '_chroma_client', None)
    monkeypatch.setattr(memory, '_collection', None)
    monkeypatch.setattr(memory, '_chroma_init_failed', False)


def test_path_independent_of_launch_directory(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    paths = []
    collection = object()
    def create(path):
        paths.append(path)
        return SimpleNamespace(get_or_create_collection=lambda name: collection)
    monkeypatch.setitem(sys.modules, 'chromadb', SimpleNamespace(PersistentClient=create))
    assert memory.get_collection() is collection
    assert paths == [str(memory.CHROMA_PATH)]
    assert memory.CHROMA_PATH.is_absolute()
    assert memory.CHROMA_PATH.parent.parent == memory.Path(memory.__file__).resolve().parents[1]
    assert not (tmp_path / 'data').exists()


@pytest.mark.parametrize('failure_stage', ['client', 'collection'])
def test_failure_is_atomic_and_not_retried(monkeypatch, capsys, failure_stage):
    calls = []
    def fail(name):
        raise PermissionError('test denied')
    def create(path):
        calls.append(path)
        if failure_stage == 'client':
            raise PermissionError('test denied')
        return SimpleNamespace(get_or_create_collection=fail)
    monkeypatch.setitem(sys.modules, 'chromadb', SimpleNamespace(PersistentClient=create))
    assert memory.get_collection() is None
    assert memory.get_collection() is None
    assert memory._chroma_client is None
    assert memory._collection is None
    assert len(calls) == 1
    assert 'restart Jarvis' in capsys.readouterr().out


def test_concurrent_initialization_constructs_once(monkeypatch):
    calls = []
    collection = object()
    def create(path):
        calls.append(path)
        time.sleep(.02)
        return SimpleNamespace(get_or_create_collection=lambda name: collection)
    monkeypatch.setitem(sys.modules, 'chromadb', SimpleNamespace(PersistentClient=create))
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(lambda _: memory.get_collection(), range(4)))
    assert all(result is collection for result in results)
    assert len(calls) == 1
