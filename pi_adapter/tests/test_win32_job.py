import sys
import time
from pathlib import Path

import pytest

if sys.platform != "win32":
    pytest.skip("Windows Job Object containment is Windows-only", allow_module_level=True)

from pi_adapter import win32_job  # noqa: E402


def _wait_for(predicate, *, timeout=10.0, interval=0.05):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return predicate()


def test_job_limits_are_kill_on_close_and_breakaway_prohibited():
    job = win32_job.PiJob.create("orchestrator-pi-test-limits")
    try:
        flags = job.limit_flags()
        assert flags & win32_job.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        assert not flags & win32_job.JOB_OBJECT_LIMIT_BREAKAWAY_OK
        assert not flags & win32_job.JOB_OBJECT_LIMIT_SILENT_BREAKAWAY_OK
    finally:
        job.close()


def test_terminate_job_kills_descendants_in_the_job(tmp_path):
    started = tmp_path / "started.txt"
    escaped = tmp_path / "escaped.txt"
    job = win32_job.PiJob.create("orchestrator-pi-test-descendants")
    grandchild = (
        "import time, pathlib;"
        f"pathlib.Path({str(started)!r}).write_text('started');"
        "time.sleep(1);"
        f"pathlib.Path({str(escaped)!r}).write_text('escaped')"
    )
    child_code = (
        "import subprocess, sys, time;"
        f"subprocess.Popen([sys.executable, '-c', {grandchild!r}]);"
        "time.sleep(30)"
    )
    process_handle = thread_handle = 0
    try:
        process_handle, thread_handle = win32_job.create_process_in_job(
            [sys.executable, "-c", child_code], job=job,
        )
        assert _wait_for(started.exists, timeout=10)
        job.terminate()
        assert _wait_for(lambda: job.active_processes() == 0, timeout=10)
        time.sleep(1.5)
        assert not escaped.exists()
    finally:
        win32_job.close_handle(process_handle)
        win32_job.close_handle(thread_handle)
        job.close()


def test_breakaway_is_prohibited(tmp_path):
    marker = tmp_path / "breakaway.txt"
    job = win32_job.PiJob.create("orchestrator-pi-test-breakaway")
    child_code = f'''
import subprocess, sys, pathlib, time
result = pathlib.Path({str(marker)!r})
try:
    subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'],
                     creationflags=subprocess.CREATE_BREAKAWAY_FROM_JOB)
    result.write_text('succeeded')
except OSError as exc:
    result.write_text(f'failed {{exc.winerror}}')
time.sleep(30)
'''
    process_handle = thread_handle = 0
    try:
        process_handle, thread_handle = win32_job.create_process_in_job(
            [sys.executable, "-c", child_code], job=job,
        )
        assert _wait_for(marker.exists, timeout=10)
        assert marker.read_text(encoding="utf-8").startswith("failed")
    finally:
        job.terminate()
        _wait_for(lambda: job.active_processes() == 0, timeout=10)
        win32_job.close_handle(process_handle)
        win32_job.close_handle(thread_handle)
        job.close()
