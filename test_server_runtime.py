import json
from pathlib import Path
import subprocess
import sys
import tempfile
import types
import unittest
import threading
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import MagicMock, patch

import server_runtime
import setup_server
from transcription_server import MlxWhisperEngine, WhisperEngine, mlx_model_name


class SelectionTests(unittest.TestCase):
    def test_backend_is_selected_by_platform_not_python_version(self):
        self.assertEqual(server_runtime.select_backend(system="Darwin", machine="arm64"), "mlx")
        self.assertEqual(server_runtime.select_backend(system="Darwin", machine="aarch64"), "mlx")
        for system, machine in (("Darwin", "x86_64"), ("Linux", "aarch64"),
                                ("Linux", "x86_64"), ("Windows", "AMD64")):
            self.assertEqual(server_runtime.select_backend(system=system, machine=machine), "faster-whisper")

    def test_mlx_override_rejects_unsupported_platforms(self):
        with self.assertRaises(ValueError):
            server_runtime.select_backend("mlx", system="Linux", machine="aarch64")

    def test_model_aliases(self):
        self.assertEqual(mlx_model_name("large-v3"), "mlx-community/whisper-large-v3-mlx")
        self.assertEqual(mlx_model_name("large-v3-turbo"), "mlx-community/whisper-large-v3-turbo")
        self.assertEqual(mlx_model_name("owner/custom-model"), "owner/custom-model")
        with self.assertRaises(ValueError):
            mlx_model_name("not-a-model")


class InstallerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir="/tmp/opencode")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def run_setup(self, existing_version):
        directory = self.root / ".venv-server"
        directory.mkdir()
        (directory / "keep-me").write_text("old environment")
        commands = []

        def run(command, **kwargs):
            parts = list(map(str, command))
            commands.append(parts)
            if parts[1:3] == ["venv", "--seed"]:
                directory.mkdir()
            return subprocess.CompletedProcess(parts, 0, stdout="/managed/python3.12\n")

        info = [{"version": existing_version, "machine": "arm64"},
                {"version": [3, 12], "machine": "arm64"}]
        with patch("setup_server.ROOT", self.root), patch("setup_server.ensure_uv", return_value=Path("/uv")):
            with patch("setup_server.platform.system", return_value="Darwin"), patch("setup_server.platform.machine", return_value="arm64"):
                with patch("setup_server.interpreter_info", side_effect=info), patch("setup_server.run", side_effect=run):
                    setup_server.setup()
        return commands

    def test_python315_env_is_preserved_and_replaced_with_managed312(self):
        commands = self.run_setup([3, 15])
        backups = list(self.root.glob(".venv-server.backup-*"))
        self.assertEqual(len(backups), 1)
        self.assertEqual((backups[0] / "keep-me").read_text(), "old environment")
        self.assertTrue(any(command[1:4] == ["python", "install", "3.12"] for command in commands))
        install = next(command for command in commands if command[1:3] == ["pip", "install"])
        self.assertTrue(install[-1].endswith("requirements-server-mlx.txt"))
        self.assertNotIn("--clear", " ".join(" ".join(command) for command in commands))

    def test_compatible_environment_is_reused(self):
        commands = self.run_setup([3, 12])
        self.assertTrue((self.root / ".venv-server/keep-me").exists())
        self.assertEqual(list(self.root.glob(".venv-server.backup-*")), [])
        self.assertFalse(any(command[1:3] == ["python", "install"] for command in commands))


class EngineTests(unittest.TestCase):
    def test_automatic_cuda_initialization_failure_falls_back_with_warning(self):
        package = types.ModuleType("faster_whisper")
        package.WhisperModel = MagicMock(side_effect=[RuntimeError("CUDA runtime missing"), object()])
        translate = types.ModuleType("ctranslate2")
        translate.get_cuda_device_count = lambda: 1
        with patch.dict(sys.modules, {"faster_whisper": package, "ctranslate2": translate}):
            with self.assertLogs("frs-transcription-server", level="WARNING"):
                engine = WhisperEngine("large-v3", "auto", "default", 5, 4, Path("/tmp/opencode/models"))
        self.assertEqual(engine.device, "cpu")
        self.assertEqual(package.WhisperModel.call_count, 2)
        self.assertEqual(package.WhisperModel.call_args.kwargs["compute_type"], "int8")

    def test_mlx_uses_metal_caches_model_and_does_not_pass_unsupported_beam_size(self):
        owner_calls = []
        callers = []
        mx = types.ModuleType("mlx.core")
        mx.gpu, mx.float16 = "gpu", "float16"
        mx.set_default_device = MagicMock()
        mx.eval = MagicMock()
        mx.metal = types.SimpleNamespace(is_available=lambda: True)
        mlx = types.ModuleType("mlx")
        mlx.core = mx
        package = types.ModuleType("mlx_whisper")
        def infer(*args, **kwargs):
            owner_calls.append(threading.get_ident())
            return {"text": "Copy that.", "language": "en"}
        package.transcribe = MagicMock(side_effect=infer)
        model = types.SimpleNamespace(
            dims=types.SimpleNamespace(n_text_ctx=448), is_multilingual=True,
            num_languages=100, parameters=lambda: {"weights": "test"})
        def load(*args):
            owner_calls.append(threading.get_ident())
            return model
        holder = types.SimpleNamespace(get_model=MagicMock(side_effect=load))
        transcribe_module = types.ModuleType("mlx_whisper.transcribe")
        transcribe_module.ModelHolder = holder
        tokenizer = types.ModuleType("mlx_whisper.tokenizer")
        def get_tokenizer(*args, **kwargs):
            owner_calls.append(threading.get_ident())
            return types.SimpleNamespace(encode=lambda text: [1, 2, 3])
        tokenizer.get_tokenizer = MagicMock(side_effect=get_tokenizer)
        modules = {"mlx": mlx, "mlx.core": mx, "mlx_whisper": package,
                   "mlx_whisper.transcribe": transcribe_module,
                   "mlx_whisper.tokenizer": tokenizer}
        with patch.dict(sys.modules, modules), patch("transcription_server.apple_silicon", return_value=True):
            with patch.dict("os.environ", {}, clear=False), patch("transcription_server.decode_mp3", return_value="samples"):
                engine = MlxWhisperEngine("large-v3", Path("/tmp/opencode/models"))
                try:
                    self.assertEqual(engine.prompt_info("en", "Example vocabulary")["tokens"], 3)
                    def request():
                        callers.append(threading.get_ident())
                        return engine.transcribe(b"audio", "en", "Example vocabulary")
                    # Emulate separate HTTP request threads; GPU work must still
                    # run on the SAME thread which originally loaded the model.
                    with ThreadPoolExecutor(max_workers=2) as requests:
                        results = [future.result() for future in
                                   [requests.submit(request), requests.submit(request)]]
                    self.assertEqual(results, [("Copy that.", "en")] * 2)
                finally:
                    engine.close()
        holder.get_model.assert_called_once()
        self.assertEqual((engine.backend, engine.device), ("mlx", "metal"))
        self.assertEqual(package.transcribe.call_args.kwargs["initial_prompt"], "Example vocabulary")
        self.assertNotIn("beam_size", package.transcribe.call_args.kwargs)
        self.assertEqual(package.transcribe.call_args.kwargs["temperature"], 0)
        self.assertEqual(len(set(owner_calls)), 1)
        self.assertNotIn(threading.get_ident(), owner_calls)
        self.assertTrue(set(owner_calls).isdisjoint(callers))

    def test_faster_whisper_selects_cuda_or_cpu_and_matching_compute_type(self):
        for count, device, compute in ((1, "cuda", "float16"), (0, "cpu", "int8")):
            model = types.SimpleNamespace()
            package = types.ModuleType("faster_whisper")
            package.WhisperModel = MagicMock(return_value=model)
            translate = types.ModuleType("ctranslate2")
            translate.get_cuda_device_count = lambda: count
            with patch.dict(sys.modules, {"faster_whisper": package, "ctranslate2": translate}):
                engine = WhisperEngine("large-v3", "auto", "default", 5, 4, Path("/tmp/opencode/models"))
            self.assertEqual(engine.device, device)
            self.assertEqual(package.WhisperModel.call_args.kwargs["compute_type"], compute)
