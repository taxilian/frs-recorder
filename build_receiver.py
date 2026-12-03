#!/usr/bin/env python3
"""Build the pinned receiver with the local pre-compression CTCSS metadata patch."""

import os
from pathlib import Path
import shutil
import subprocess


REVISION = "040caa693207e7fca0ef9fb2bc1048ea71bdc3f8"
URL = "https://github.com/rtl-airband/RTLSDR-Airband.git"
ROOT = Path(__file__).resolve().parent


def prepare_source(source, patch, revision=REVISION):
    if not source.exists():
        source.mkdir(parents=True)
        subprocess.run(["git", "init", str(source)], check=True)
        subprocess.run(["git", "remote", "add", "origin", URL], cwd=source, check=True)
    if not (source / ".git").is_dir():
        raise RuntimeError(f"Refusing to modify a non-Git source directory: {source}")
    head = subprocess.run(["git", "rev-parse", "--verify", "HEAD"], cwd=source,
                          capture_output=True, text=True)
    if head.returncode:
        subprocess.run(["git", "fetch", "--depth=1", "origin", revision], cwd=source, check=True)
        subprocess.run(["git", "checkout", "--detach", "FETCH_HEAD"], cwd=source, check=True)
    elif head.stdout.strip() != revision:
        raise RuntimeError(f"Unexpected source revision in {source}; no changes were discarded")
    applied = subprocess.run(
        ["git", "apply", "--reverse", "--check", str(patch)],
        cwd=source, capture_output=True,
    )
    receipt = source.parent / f".{source.name}-ctcss-applied.patch"
    if applied.returncode:
        if receipt.exists():
            previous = subprocess.run(
                ["git", "apply", "--reverse", "--check", str(receipt)],
                cwd=source, capture_output=True,
            )
            if not previous.returncode:
                subprocess.run(["git", "apply", "--reverse", str(receipt)], cwd=source, check=True)
        # Fail on local conflicts rather than resetting or overwriting source work.
        subprocess.run(["git", "apply", "--check", str(patch)], cwd=source, check=True)
        subprocess.run(["git", "apply", str(patch)], cwd=source, check=True)
    receipt.write_bytes(patch.read_bytes())


def main():
    os.nice(10)
    source = ROOT / "data/build/RTLSDR-Airband"
    prepare_source(source, ROOT / "native/rtl-airband-ctcss.patch")
    subprocess.run([
        "cmake", "-B", "build", "-DCMAKE_BUILD_TYPE=Release", "-DNFM=TRUE",
        "-DSOAPYSDR=OFF", "-DPULSEAUDIO=OFF", "-DBUILD_UNITTESTS=TRUE",
    ], cwd=source, check=True)
    subprocess.run(["cmake", "--build", "build", "-j2"], cwd=source, check=True)
    subprocess.run([str(source / "build/src/unittests")], check=True)
    binary = source / "build/src/rtl_airband"
    result = subprocess.run([str(binary), "-T"], check=True, capture_output=True, text=True)
    if result.stdout.strip() != "ctcss-metadata-v1":
        raise RuntimeError("Built receiver did not report the expected metadata capability")
    destination = ROOT / "bin/rtl_airband"
    destination.parent.mkdir(exist_ok=True)
    temporary = destination.with_suffix(".new")
    shutil.copy2(binary, temporary)
    temporary.chmod(0o755)
    temporary.replace(destination)
    print(f"Installed {destination}. Restart recording to use the new build.")


if __name__ == "__main__":
    main()
