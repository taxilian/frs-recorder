"""Cancellable local subprocesses shared by audio analysis tools."""

from pathlib import Path
import subprocess
import time


def run_command(command, stop, timeout):
    child = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    deadline = time.monotonic() + timeout
    try:
        while True:
            if stop.is_set():
                raise InterruptedError("Audio processing stopping")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(f"Command timed out: {command[0]}")
            try:
                stdout, stderr = child.communicate(timeout=min(0.5, remaining))
            except subprocess.TimeoutExpired:
                continue
            if child.returncode:
                raise RuntimeError(
                    f"{Path(command[0]).name} exited {child.returncode}: "
                    f"{stderr.decode(errors='replace')[-2000:]}"
                )
            return stdout.decode("utf-8", errors="replace")
    finally:
        if child.poll() is None:
            child.terminate()
            try:
                child.communicate(timeout=5)
            except subprocess.TimeoutExpired:
                child.kill()
                child.communicate()
