"""Dependency-free host detection shared by setup and server startup."""

import platform


def apple_silicon(system=None, machine=None):
    system = platform.system() if system is None else system
    machine = platform.machine() if machine is None else machine
    return system == "Darwin" and machine.lower() in ("arm64", "aarch64")


def select_backend(backend="auto", system=None, machine=None):
    if backend == "auto":
        return "mlx" if apple_silicon(system, machine) else "faster-whisper"
    if backend not in ("mlx", "faster-whisper"):
        raise ValueError("backend must be auto, mlx, or faster-whisper")
    if backend == "mlx" and not apple_silicon(system, machine):
        raise ValueError("MLX requires a native Apple Silicon macOS Python")
    return backend
