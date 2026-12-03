#!/usr/bin/env python3
"""Provision Python 3.12 and the appropriate inference backend without sudo."""

import argparse
from datetime import datetime
import json
import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys

from server_runtime import select_backend

ROOT = Path(__file__).resolve().parent


def env_executable(directory, name="python"):
    return Path(directory) / ("Scripts" if os.name == "nt" else "bin") / (name + ".exe" if os.name == "nt" else name)


def run(command, **kwargs):
    print("+ " + " ".join(map(str, command)), flush=True)
    return subprocess.run(list(map(str, command)), check=True, **kwargs)


def interpreter_info(python):
    try:
        result = subprocess.run([
            str(python), "-c",
            "import json,platform,sys; print(json.dumps({'version':list(sys.version_info[:2]),'machine':platform.machine()}))",
        ], capture_output=True, text=True, timeout=15, check=True)
        return json.loads(result.stdout)
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def compatible(info):
    return (info is not None and info.get("version") == [3, 12]
            and info.get("machine", "").lower() == platform.machine().lower())


def ensure_uv():
    installed = shutil.which("uv")
    if installed:
        return Path(installed)
    bootstrap = ROOT / ".venv-server-bootstrap"
    uv = env_executable(bootstrap, "uv")
    if uv.is_file():
        return uv
    # uv itself ships independently of the ML packages/Python ABI. Bootstrap it
    # privately using whatever Python launched this script (including 3.15).
    run([sys.executable, "-m", "venv", bootstrap])
    run([env_executable(bootstrap), "-m", "pip", "install", "uv>=0.9,<1"])
    return uv


def setup(backend="auto"):
    if platform.system() == "Darwin" and platform.machine().lower() not in ("arm64", "aarch64"):
        # Avoid silently installing Intel-only packages in a Rosetta terminal.
        arm = subprocess.run(["sysctl", "-n", "hw.optional.arm64"],
                             capture_output=True, text=True)
        if arm.stdout.strip() == "1":
            raise RuntimeError("This is an Apple Silicon Mac running an Intel/Rosetta Python. "
                               "Open a native ARM terminal and run python3 setup_server.py again.")
    chosen = select_backend(backend)
    uv = ensure_uv()
    directory = ROOT / ".venv-server"
    if directory.is_symlink():
        raise RuntimeError("Refusing to replace a symlinked .venv-server")
    if directory.exists() and not compatible(interpreter_info(env_executable(directory))):
        backup = directory.with_name(".venv-server.backup-" + datetime.now().strftime("%Y%m%d-%H%M%S-%f"))
        directory.rename(backup)
        print(f"Preserved incompatible environment as {backup.name}", flush=True)
    if not directory.exists():
        # venv alone cannot download Python. uv manages a private compatible
        # runtime; do not change Homebrew/system Python or require root.
        run([uv, "python", "install", "3.12"])
        python = run([uv, "python", "find", "--managed-python", "3.12"],
                     capture_output=True, text=True).stdout.strip()
        run([uv, "venv", "--seed", "--python", python, directory])
    if not compatible(interpreter_info(env_executable(directory))):
        raise RuntimeError("Server environment is not native Python 3.12; setup stopped")
    requirements = ROOT / f"requirements-server-{chosen.replace('-whisper', '')}.txt"
    run([uv, "pip", "install", "--python", env_executable(directory),
         "-r", requirements])
    modules = "import av, numpy, mlx_whisper" if chosen == "mlx" else "import av, numpy, faster_whisper"
    run([env_executable(directory), "-c", modules])
    print(f"Ready: Python 3.12, {chosen}; GPU/model initialization happens at server startup.", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--backend", choices=("auto", "mlx", "faster-whisper"), default="auto")
    args = parser.parse_args()
    try:
        setup(args.backend)
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
        print(f"Server setup failed: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
