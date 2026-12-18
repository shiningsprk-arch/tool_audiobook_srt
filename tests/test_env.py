# -*- coding: utf-8 -*-
import json
import os
import sys

import pytest

from backend import env


def _touch(path, content=b"x"):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as handle:
        handle.write(content)


def test_platform_tag_shape():
    tag = env.platform_tag()
    assert tag.startswith("py")
    assert sys.platform in tag


def test_normalize_endpoint():
    assert env.normalize_endpoint("") == env.DEFAULT_HF_ENDPOINT
    assert env.normalize_endpoint("https://hf-mirror.com/") == "https://hf-mirror.com"
    with pytest.raises(env.EnvError):
        env.normalize_endpoint("ftp://example.com")


def test_model_catalog_repos():
    assert env.MODEL_CATALOG["small"]["repo"] == "Systran/faster-whisper-small"
    assert env.MODEL_CATALOG["large-v3"]["repo"] == "Systran/faster-whisper-large-v3"


def test_model_complete_requires_core_files(tmp_path):
    path = str(tmp_path / "small")
    assert env.model_complete(path) is False
    for name in ("config.json", "model.bin", "tokenizer.json", "vocabulary.txt"):
        _touch(os.path.join(path, name))
    assert env.model_complete(path) is True
    os.remove(os.path.join(path, "vocabulary.txt"))
    assert env.model_complete(path) is False
    _touch(os.path.join(path, "vocabulary.json"))
    assert env.model_complete(path) is True


def test_list_and_delete_models(tmp_path):
    root = str(tmp_path / "models")
    model = os.path.join(root, "small")
    for name in ("config.json", "model.bin", "tokenizer.json", "vocabulary.txt"):
        _touch(os.path.join(model, name), b"123")
    items = env.list_models(root)
    small = [item for item in items if item["name"] == "small"][0]
    assert small["installed"] is True
    assert small["size"] >= 12
    assert env.delete_model(root, "small") is True
    assert not os.path.isdir(model)
    with pytest.raises(env.EnvError):
        env.delete_model(root, "unknown")


def test_model_files_filter(monkeypatch):
    payload = [
        {"type": "file", "path": "config.json", "size": 10},
        {"type": "file", "path": "model.bin", "size": 100},
        {"type": "file", "path": "README.md", "size": 5},
        {"type": "file", "path": ".gitattributes", "size": 5},
        {"type": "directory", "path": "sub"},
        {"type": "file", "path": "../evil", "size": 5},
    ]
    monkeypatch.setattr(env, "_http_json", lambda url, timeout=60: payload)

    class Op(object):
        def log(self, message):
            pass

    files = env._model_files("https://hf-mirror.com", "Systran/faster-whisper-small", Op())
    assert [item["path"] for item in files] == ["config.json", "model.bin"]


def test_purge_runtime_removes_only_deps_and_models(tmp_path):
    base = str(tmp_path / "data")
    env.ensure_dirs(base)
    _touch(os.path.join(env.deps_root(base), "py312-linux-x86_64", "faster_whisper", "__init__.py"), b"x")
    _touch(os.path.join(env.models_root(base), "small", "model.bin"), b"12345")
    _touch(os.path.join(env.models_root(base), ".tiny.staging", "model.bin.part"), b"12")
    _touch(os.path.join(base, "jobs", "1.json"), b"{}")
    _touch(os.path.join(base, "tmp", "install.log"), b"log")
    config = os.path.join(base, "config.json")
    _touch(config, b"{}")

    result = env.purge_runtime(base, deps=True, models=True)
    assert result["freed"] > 0
    assert result["deps_removed"] == ["py312-linux-x86_64"]
    assert ".tiny.staging" in result["models_removed"]
    assert "small" in result["models_removed"]
    assert os.listdir(env.deps_root(base)) == []
    assert os.listdir(env.models_root(base)) == []
    assert os.path.isfile(os.path.join(base, "jobs", "1.json"))
    assert os.path.isfile(os.path.join(base, "tmp", "install.log"))
    assert os.path.isfile(config)


def test_purge_runtime_can_keep_models(tmp_path):
    base = str(tmp_path / "data")
    env.ensure_dirs(base)
    _touch(os.path.join(env.deps_root(base), "py312-linux-x86_64", "x.py"), b"x")
    _touch(os.path.join(env.models_root(base), "small", "model.bin"), b"123")
    env.purge_runtime(base, deps=True, models=False)
    assert os.listdir(env.deps_root(base)) == []
    assert os.path.isfile(os.path.join(env.models_root(base), "small", "model.bin"))


def test_av_compatible_range():
    assert env.av_compatible("16.0.1")
    assert env.av_compatible("18.1.0")
    assert not env.av_compatible("19.0.2")
    assert not env.av_compatible("15.1.0")
    assert not env.av_compatible("?")


def test_python_executable_prefers_host_override(monkeypatch, tmp_path):
    custom = tmp_path / "tool-python.exe"
    custom.write_bytes(b"x")
    monkeypatch.setenv("MYBOOKS_TOOL_PYTHON", str(custom))
    assert env.python_executable() == str(custom)
    monkeypatch.delenv("MYBOOKS_TOOL_PYTHON", raising=False)
    assert env.python_executable() == sys.executable


def test_platform_tag_queries_custom_interpreter(monkeypatch, tmp_path):
    custom = tmp_path / "tool-python.exe"
    custom.write_bytes(b"x")
    monkeypatch.setenv("MYBOOKS_TOOL_PYTHON", str(custom))
    monkeypatch.setattr(env, "_query_interpreter", lambda exe: {
        "version": "3.13.7",
        "version_info": [3, 13],
        "platform": "win32",
        "machine": "AMD64",
    })
    env.clear_interpreter_cache()
    try:
        info = env.interpreter_info()
        assert info["version"] == "3.13.7"
        assert info["exe"] == str(custom)
        assert env.platform_tag() == "py313-win32-x86_64"
    finally:
        env.clear_interpreter_cache()


def test_platform_tag_falls_back_when_interpreter_query_fails(monkeypatch, tmp_path):
    custom = tmp_path / "broken-python.exe"
    custom.write_bytes(b"x")
    monkeypatch.setenv("MYBOOKS_TOOL_PYTHON", str(custom))
    monkeypatch.setattr(env, "_query_interpreter", lambda exe: None)
    env.clear_interpreter_cache()
    try:
        assert env.interpreter_info()["version"] == ""
        tag = env.platform_tag()
        assert tag.startswith("py")
        assert sys.platform in tag
    finally:
        env.clear_interpreter_cache()


def test_platform_tag_local_matches_legacy_behavior(monkeypatch):
    monkeypatch.delenv("MYBOOKS_TOOL_PYTHON", raising=False)
    env.clear_interpreter_cache()
    machine = (env.platform.machine() or "unknown").lower().replace("amd64", "x86_64")
    assert env.platform_tag() == "py%d%d-%s-%s" % (
        sys.version_info[0], sys.version_info[1], sys.platform, machine)


def test_probe_env_passes_vendor_via_argv(monkeypatch, tmp_path):
    vendor = str(tmp_path / "vendor")
    os.makedirs(vendor)

    class Result(object):
        returncode = 0
        stdout = json.dumps({
            "python": "3.13.0",
            "packages": {"faster-whisper": "1.2.1", "av": "18.1.0"},
        }).encode("utf-8")
        stderr = b""

    calls = {}

    def fake_run(argv, **kwargs):
        calls["argv"] = list(argv)
        calls["kwargs"] = kwargs
        return Result()

    monkeypatch.setattr(env.subprocess, "run", fake_run)
    env.clear_probe_cache()
    try:
        data = env.probe_env(sys.executable, vendor)
        assert data["ok"] is True
        assert calls["argv"][0] == sys.executable
        assert "-B" in calls["argv"]
        assert calls["argv"][2] == "-c"
        assert calls["argv"][3] == env._PROBE_CODE
        assert calls["argv"][-1] == vendor
    finally:
        env.clear_probe_cache()


def test_python_executable_normalizes_relative_and_quoted_path(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    raw = os.path.join(".", "tool-python", "python.exe")
    monkeypatch.setenv("MYBOOKS_TOOL_PYTHON", '  "%s"  ' % raw)
    assert env.python_executable() == os.path.abspath(raw)


def test_interpreter_info_rejects_malformed_payload(monkeypatch, tmp_path):
    custom = tmp_path / "py.exe"
    custom.write_bytes(b"x")
    monkeypatch.setenv("MYBOOKS_TOOL_PYTHON", str(custom))
    monkeypatch.setattr(env, "_query_interpreter", lambda exe: {
        "version": "3.13.7", "version_info": "abc",
        "platform": "win32", "machine": "AMD64",
    })
    env.clear_interpreter_cache()
    try:
        info = env.interpreter_info()
        assert info["version"] == ""
        assert env.platform_tag().startswith("py")
    finally:
        env.clear_interpreter_cache()


def test_interpreter_info_retries_failed_query_after_ttl(monkeypatch, tmp_path):
    custom = tmp_path / "py.exe"
    custom.write_bytes(b"x")
    monkeypatch.setenv("MYBOOKS_TOOL_PYTHON", str(custom))
    monkeypatch.setattr(env, "_INTERPRETER_ERROR_TTL", 0.0)
    calls = {"n": 0}

    def query(exe):
        calls["n"] += 1
        if calls["n"] == 1:
            return None
        return {
            "version": "3.13.7", "version_info": [3, 13],
            "platform": "win32", "machine": "AMD64",
        }

    monkeypatch.setattr(env, "_query_interpreter", query)
    env.clear_interpreter_cache()
    try:
        assert env.interpreter_info()["version"] == ""
        assert env.interpreter_info()["version"] == "3.13.7"
        assert calls["n"] >= 2
    finally:
        env.clear_interpreter_cache()


def test_interpreter_negative_cache_starts_after_slow_query(monkeypatch, tmp_path):
    custom = tmp_path / "slow-py.exe"
    custom.write_bytes(b"x")
    monkeypatch.setenv("MYBOOKS_TOOL_PYTHON", str(custom))
    clock = {"now": 1000.0}
    monkeypatch.setattr(env.time, "time", lambda: clock["now"])
    calls = {"n": 0}

    def query(exe):
        calls["n"] += 1
        if calls["n"] == 1:
            clock["now"] += 25.0  # 模拟查询耗时 25s
            return None
        return {
            "version": "3.13.7", "version_info": [3, 13],
            "platform": "win32", "machine": "AMD64",
        }

    monkeypatch.setattr(env, "_query_interpreter", query)
    monkeypatch.setattr(env, "_INTERPRETER_ERROR_TTL", 30.0)
    env.clear_interpreter_cache()
    try:
        assert env.interpreter_info()["version"] == ""
        assert calls["n"] == 1
        # 查询耗时后仍应有完整 30s 负缓存：1025 < 1025+30，不重试。
        assert env.interpreter_info()["version"] == ""
        assert calls["n"] == 1
        clock["now"] = 1056.0
        assert env.interpreter_info()["version"] == "3.13.7"
        assert calls["n"] == 2
    finally:
        env.clear_interpreter_cache()


def test_child_env_strips_host_python_and_pyinstaller_vars(monkeypatch):
    monkeypatch.setenv("PYTHONPATH", "/bad")
    monkeypatch.setenv("PYTHONHOME", "/badhome")
    monkeypatch.setenv("_PYI_ARCHIVE_FILE", "x")
    monkeypatch.setenv("PYINSTALLER_RESET_ENVIRONMENT", "1")
    monkeypatch.setenv("MYBOOKS_DESKTOP", "1")
    monkeypatch.setenv("LD_LIBRARY_PATH", "/app/_internal")
    monkeypatch.setenv("DYLD_LIBRARY_PATH", "/app/_internal")
    monkeypatch.setenv("DYLD_FALLBACK_LIBRARY_PATH", "/app/_internal")
    monkeypatch.setenv("LD_PRELOAD", "/app/_internal/libx.so")
    monkeypatch.setenv("DYLD_INSERT_LIBRARIES", "/app/_internal/libx.dylib")
    monkeypatch.setenv("KEEP_ME", "ok")
    child = env._child_env()
    assert "PYTHONPATH" not in child
    assert "PYTHONHOME" not in child
    assert "_PYI_ARCHIVE_FILE" not in child
    assert "PYINSTALLER_RESET_ENVIRONMENT" not in child
    for key in ("LD_LIBRARY_PATH", "DYLD_LIBRARY_PATH",
                "DYLD_FALLBACK_LIBRARY_PATH", "LD_PRELOAD",
                "DYLD_INSERT_LIBRARIES"):
        assert key not in child, key
    assert child["KEEP_ME"] == "ok"
    assert child["PYTHONIOENCODING"] == "utf-8"
    assert child["PYTHONDONTWRITEBYTECODE"] == "1"


def test_child_env_preserves_loader_env_for_container(monkeypatch):
    monkeypatch.delenv("MYBOOKS_DESKTOP", raising=False)
    monkeypatch.delenv("MYBOOKS_TOOL_PYTHON", raising=False)
    monkeypatch.setenv("LD_LIBRARY_PATH", "/opt/custom-libs")
    monkeypatch.setenv("DYLD_LIBRARY_PATH", "/opt/custom-libs")
    child = env._child_env()
    assert child["LD_LIBRARY_PATH"] == "/opt/custom-libs"
    assert child["DYLD_LIBRARY_PATH"] == "/opt/custom-libs"
    assert child["PYTHONDONTWRITEBYTECODE"] == "1"


def test_worker_env_strips_host_python_paths(monkeypatch):
    from backend import jobs

    monkeypatch.setenv("PYTHONPATH", "/bad")
    monkeypatch.setenv("PYTHONHOME", "/badhome")
    monkeypatch.setenv("_PYI_ARCHIVE_FILE", "x")
    monkeypatch.setenv("MYBOOKS_TOOL_PYTHON", "/app/tool-python/python.exe")
    monkeypatch.setenv("LD_LIBRARY_PATH", "/app/_internal")
    monkeypatch.setenv("DYLD_LIBRARY_PATH", "/app/_internal")
    monkeypatch.setenv("LD_PRELOAD", "/app/_internal/libx.so")
    child = jobs._worker_env("/vendor", {"cpu_threads": 2})
    assert child["PYTHONPATH"] == "/vendor"
    assert "PYTHONHOME" not in child
    assert "_PYI_ARCHIVE_FILE" not in child
    assert "LD_LIBRARY_PATH" not in child
    assert "DYLD_LIBRARY_PATH" not in child
    assert "LD_PRELOAD" not in child
    assert child["PYTHONIOENCODING"] == "utf-8"
    assert child["PYTHONDONTWRITEBYTECODE"] == "1"


def _write_fake_vendor(root, opencc=True):
    os.makedirs(root, exist_ok=True)
    for module, version in (
            ("faster_whisper", "1.2.1"), ("ctranslate2", "4.9.3"),
            ("av", "18.1.0"), ("onnxruntime", "1.32.0")):
        _touch(os.path.join(root, module + ".py"),
               ('__version__ = "%s"\n' % version).encode("utf-8"))
    if opencc:
        # 真实 opencc-python-reimplemented 没有 __version__，版本来自 dist-info。
        _touch(os.path.join(root, "opencc.py"),
               b"class OpenCC(object):\n    def __init__(self, mode):\n        pass\n")
        _touch(os.path.join(
            root, "opencc_python_reimplemented-0.1.7.dist-info", "METADATA"),
            b"Metadata-Version: 2.1\nName: opencc-python-reimplemented\n"
            b"Version: 0.1.7\n")
    return root


def test_probe_env_runs_real_interpreter_with_fake_vendor(tmp_path):
    vendor = _write_fake_vendor(str(tmp_path / "vendor"))
    env.clear_probe_cache()
    try:
        data = env.probe_env(sys.executable, vendor)
        assert data["ok"] is True
        assert data["packages"]["faster-whisper"] == "1.2.1"
        assert data["packages"]["ctranslate2"] == "4.9.3"
        assert data["packages"]["av"] == "18.1.0"
        assert data["packages"]["opencc"] == "0.1.7"
        assert not data.get("warnings")
    finally:
        env.clear_probe_cache()


def test_probe_env_reports_missing_opencc_as_warning(tmp_path):
    vendor = _write_fake_vendor(str(tmp_path / "vendor"), opencc=False)
    _touch(os.path.join(vendor, "opencc.py"), b"raise ImportError('opencc missing')\n")
    env.clear_probe_cache()
    try:
        data = env.probe_env(sys.executable, vendor)
        assert data["ok"] is True
        assert "opencc" not in (data.get("packages") or {})
        assert any("opencc" in item for item in (data.get("warnings") or []))
    finally:
        env.clear_probe_cache()


def test_windows_no_window_flag_matches_platform():
    kwargs = env._windows_no_window()
    if os.name == "nt":
        assert "creationflags" in kwargs
    else:
        assert kwargs == {}
