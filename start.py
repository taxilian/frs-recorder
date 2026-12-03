#!/usr/bin/env python3
"""Run recorder, transcriber and Discord bot with labeled foreground logs."""

import argparse
import fcntl
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import signal
import subprocess
import sys
import threading
import time


ROOT = Path(__file__).resolve().parent
PRINT_LOCK = threading.Lock()
FILE_LOG = logging.getLogger("frs-stack-output")
FILE_LOG.propagate = False
FILE_LOG.setLevel(logging.INFO)


class PrivateRotatingFileHandler(RotatingFileHandler):
    def _open(self):
        return open(self.baseFilename, self.mode, encoding=self.encoding,
                    errors=self.errors,
                    opener=lambda path, flags: os.open(path, flags, 0o600))


def log(name, text):
    with PRINT_LOCK:
        line = f"[{name}] {text}"
        if FILE_LOG.handlers:
            FILE_LOG.info(line)
        try:
            print(line, flush=True)
        except (OSError, ValueError):
            # A lost SSH/PTY/pipe is not a request to stop radio capture.
            # Keep draining child logs to the rotating file, without retrying
            # writes to a dead terminal or failing during interpreter shutdown.
            sys.stdout = open(os.devnull, "w")


def configure_logging(state):
    path = state / "stack.log"
    # May contain transcripts: keep logs private, bounded to ~20 MiB.
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    os.close(descriptor)
    path.chmod(0o600)
    handler = PrivateRotatingFileHandler(path, maxBytes=5 * 1024 * 1024, backupCount=3,
                                         encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(message)s"))
    FILE_LOG.addHandler(handler)
    return handler


def stream_logs(name, stream):
    try:
        for line in stream:
            log(name, line.rstrip("\n"))
    finally:
        stream.close()


def supervise(commands, cwd=ROOT, shutdown_seconds=30, restart_seconds=5):
    stop = threading.Event()
    children = []
    handlers = {}
    result = 0

    def spawn(name, command):
        log("stack", f"Starting {name}")
        child = subprocess.Popen(
            command, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, encoding="utf-8", errors="replace", bufsize=1,
            env={**os.environ, "PYTHONUNBUFFERED": "1"}, start_new_session=True,
        )
        reader = threading.Thread(target=stream_logs, args=(name, child.stdout), daemon=True)
        reader.start()
        return child, reader

    def clean_group(child):
        try:
            os.killpg(child.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass

    def request_stop(*_):
        stop.set()

    try:
        # SSH disconnection sends SIGHUP to the foreground job. Explicit
        # Ctrl+C/SIGTERM still stops everything; a Wi-Fi drop must not.
        handlers[signal.SIGHUP] = signal.signal(signal.SIGHUP, signal.SIG_IGN)
        for sig in (signal.SIGINT, signal.SIGTERM):
            handlers[sig] = signal.signal(sig, request_stop)
        for name, command in commands:
            if stop.is_set():
                break
            child, reader = spawn(name, command)
            children.append({"name": name, "command": command, "child": child,
                             "reader": reader, "restart_at": None})
        while not stop.wait(0.2):
            for item in children:
                if stop.is_set():
                    break
                name, child = item["name"], item["child"]
                now = time.monotonic()
                if item["restart_at"] is not None:
                    if now >= item["restart_at"]:
                        try:
                            item["child"], item["reader"] = spawn(name, item["command"])
                        except OSError as exc:
                            log("stack", f"Could not restart {name} ({type(exc).__name__}); will retry")
                            item["restart_at"] = now + restart_seconds
                        else:
                            item["restart_at"] = None
                    continue
                status = child.poll()
                if status is not None:
                    clean_group(child)
                    item["reader"].join(timeout=1)
                    delay = restart_seconds
                    item["restart_at"] = now + delay
                    log("stack", f"{name} exited unexpectedly ({status}); restarting in "
                        f"{delay:.1f}s; other components remain running")
    finally:
        log("stack", "Stopping all components; allowing recordings and receipts to finish")
        # Signal supervisors first so they can finalize recordings/cancel their
        # own subprocesses. Their process groups are isolated from this terminal.
        for item in children:
            child = item["child"]
            if child.poll() is None:
                try:
                    child.send_signal(signal.SIGINT)
                except ProcessLookupError:
                    pass
        deadline = time.monotonic() + shutdown_seconds
        for item in children:
            name, child = item["name"], item["child"]
            try:
                child.wait(timeout=max(0, deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                log("stack", f"{name} did not stop in time; killing its process group")
                result = result or 1
            # Also reap descendants left behind by a crashed supervisor.
            clean_group(child)
            child.wait()
        for item in children:
            item["reader"].join(timeout=2)
        for sig, handler in handlers.items():
            signal.signal(sig, handler)
        log("stack", "Stopped")
    return result


def preflight():
    # All checks are local. Do not print credentials or contact Discord here.
    from discord_relay import load_config, load_token

    config = load_config(ROOT / "discord.toml")
    load_token(config)
    bot_python = ROOT / ".venv-discord/bin/python"
    if not bot_python.is_file():
        raise RuntimeError("Run `just discord-install` first")
    try:
        active = subprocess.run(
            ["systemctl", "is-active", "--quiet", "frs-recorder.service"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        ).returncode == 0
    except FileNotFoundError:
        active = False
    if active:
        raise RuntimeError("Recording service is active; run `just stop-recorder-service` first")
    for command in (
        [sys.executable, "recorder.py", "check"],
        [sys.executable, "transcriber.py", "check"],
        [str(bot_python), "-c", "import discord_commands"],
    ):
        subprocess.run(command, cwd=ROOT, check=True)
    return config, [
        ("record", [sys.executable, "-u", "recorder.py", "run"]),
        ("transcribe", ["nice", "-n", "10", sys.executable, "-u", "transcriber.py", "run"]),
        ("discord", [str(bot_python), "-u", "discord_commands.py"]),
    ]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="check local prerequisites without starting anything")
    args = parser.parse_args()
    try:
        config, commands = preflight()
        if args.check:
            log("stack", "Local prerequisites OK; no components started")
            return 0
        state = config["state_directory"]
        state.mkdir(mode=0o700, parents=True, exist_ok=True)
        with (state / "stack.lock").open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise RuntimeError("The stack is already running") from None
            handler = configure_logging(state)
            try:
                log("stack", f"Combined logs: {state / 'stack.log'} (survives terminal disconnection)")
                return supervise(commands)
            finally:
                FILE_LOG.removeHandler(handler)
                handler.close()
    except (OSError, ValueError, RuntimeError, subprocess.CalledProcessError) as exc:
        log("stack", str(exc))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
