# -*- coding: utf-8 -*-
"""POSIX 子进程回收与 worker 父进程看门狗测试。"""
import os
import subprocess
import threading
import time

import pytest

from backend import tasks
from backend import worker


@pytest.mark.skipif(os.name != "posix", reason="POSIX process group cleanup")
def test_cleanup_active_processes_terminates_live_children():
    proc = tasks.popen_group(
        ["/bin/sh", "-c", "sleep 60"],
        stdin=subprocess.DEVNULL,
    )
    try:
        assert proc.poll() is None
        tasks._cleanup_active_processes()
        deadline = time.time() + 5
        while time.time() < deadline and proc.poll() is None:
            time.sleep(0.05)
        assert proc.poll() is not None
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.wait(timeout=5)


@pytest.mark.skipif(os.name != "posix", reason="POSIX parent watchdog")
def test_worker_parent_watchdog_triggers_on_reparent(monkeypatch):
    seen = {"exit": threading.Event()}
    calls = {"n": 0}

    def fake_ppid():
        calls["n"] += 1
        return 43210 if calls["n"] == 1 else 1

    def fake_exit(code):
        seen["exit"].set()
        return None

    monkeypatch.setattr(worker.os, "getppid", fake_ppid)
    monkeypatch.setattr(worker.os, "killpg", lambda *a: None)
    monkeypatch.setattr(worker.os, "kill", lambda *a: None)
    monkeypatch.setattr(worker.os, "_exit", fake_exit)
    monkeypatch.setattr(worker.time, "sleep", lambda _interval: None)
    thread = worker._start_parent_watchdog(interval=0.01)
    assert thread is not None
    thread.join(timeout=2)
    assert seen["exit"].is_set()
