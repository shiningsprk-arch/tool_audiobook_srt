# -*- coding: utf-8 -*-
import importlib
import json
import os

from . import _host_stub

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def test_entry_module_imports_under_host_stub():
    _host_stub.install()
    module = importlib.import_module("backend.tool")

    with open(os.path.join(ROOT, "manifest.json"), encoding="utf-8") as handle:
        manifest = json.load(handle)

    for route in manifest["api_routes"]:
        class_name = route["handler"].rsplit(".", 1)[1]
        assert hasattr(module, class_name), class_name

    tool = module.AudiobookSrtTool()
    assert tool.tool_id() == "audiobook_srt"
    assert tool.service_item_name == "有声书字幕"

    class FakeCalibre(object):
        def get_data_as_dict(self, ids):
            return [{"id": ids[0], "title": "书名", "authors": ["作者"]}]

    class FakeAPI(object):
        calibre = FakeCalibre()

    tool.api = FakeAPI()
    rows = tool.read_book_metadata([1])
    assert rows[0]["title"] == "书名"


def test_book_metadata_uses_cache():
    _host_stub.install()
    module = importlib.import_module("backend.tool")

    class FakeTool(object):
        def __init__(self):
            self.calls = 0

        def read_book_metadata(self, ids):
            self.calls += 1
            return [{"id": book_id, "title": "T", "authors": []} for book_id in ids]

    tool = FakeTool()
    first = module._book_metadata(tool, [999001])
    second = module._book_metadata(tool, [999001])
    assert first[999001]["title"] == "T"
    assert second[999001]["title"] == "T"
    assert tool.calls == 1


def test_env_state_uses_host_tool_python(monkeypatch, tmp_path):
    _host_stub.install()
    module = importlib.import_module("backend.tool")
    marker = str(tmp_path / "tool-python" / "python.exe")
    calls = {}

    monkeypatch.setattr(module.env, "python_executable", lambda: marker)
    monkeypatch.setattr(module.env, "interpreter_info",
                        lambda exe: {"exe": exe, "version": "3.13.17"})
    monkeypatch.setattr(module.env, "vendor_dir", lambda base: str(tmp_path / "vendor"))
    monkeypatch.setattr(module.env, "platform_tag", lambda exe=None: "py313-win32-x86_64")

    def fake_probe(exe, vendor):
        calls["probe"] = (exe, vendor)
        return {"ok": True, "packages": {"faster-whisper": "1.2.1"}, "warnings": []}

    def fake_pip(exe):
        calls["pip"] = exe
        return True, "pip 26.3.1"

    monkeypatch.setattr(module.env, "probe_env", fake_probe)
    monkeypatch.setattr(module.env, "pip_available", fake_pip)
    monkeypatch.setattr(module.env, "read_env_meta", lambda vendor: {})
    monkeypatch.setattr(module.env, "dir_size", lambda path: 0)
    monkeypatch.setattr(module.env, "deps_root", lambda base: str(tmp_path / "deps"))
    monkeypatch.setattr(module.env, "requirements_path", lambda tool_dir: str(tmp_path / "req"))

    tool = module.AudiobookSrtTool()
    state = module._env_state(tool, str(tmp_path))
    assert state["python_exe"] == marker
    assert state["python"] == "3.13.17"
    assert state["platform"] == "py313-win32-x86_64"
    assert state["ready"] is True
    assert calls["probe"][0] == marker
    assert calls["pip"] == marker
    assert state["warnings"] == []
