from contextlib import redirect_stdout
import io
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import unittest

from start import FILE_LOG, configure_logging, log, supervise


class StackTests(unittest.TestCase):
    def test_combined_logs_are_private_and_rotated(self):
        with tempfile.TemporaryDirectory(dir="/tmp/opencode") as temporary:
            handler = configure_logging(Path(temporary))
            handler.maxBytes = 120
            try:
                with redirect_stdout(io.StringIO()):
                    for _ in range(10):
                        log("discord", "Disconnected; will retry; outbox preserved")
                paths = list(Path(temporary).glob("stack.log*"))
                self.assertGreater(len(paths), 1)
                self.assertLessEqual(len(paths), 4)
                for path in paths:
                    self.assertEqual(path.stat().st_mode & 0o777, 0o600)
                    self.assertIn("[discord]", path.read_text())
            finally:
                FILE_LOG.removeHandler(handler)
                handler.close()

    def test_exited_component_restarts_without_stopping_healthy_components(self):
        for exit_code in (0, 1):
            with self.subTest(exit_code=exit_code), tempfile.TemporaryDirectory(dir="/tmp/opencode") as temporary:
                marker = Path(temporary) / "attempt"
                script = (
                    "import os,signal,time; from pathlib import Path\n"
                    "signal.signal(signal.SIGINT, lambda *_: exit(0))\n"
                    f"marker=Path({str(marker)!r})\n"
                    "attempt=int(marker.read_text()) if marker.exists() else 0\n"
                    "if attempt < 3:\n"
                    f" marker.write_text(str(attempt+1)); print('problem', flush=True); exit({exit_code})\n"
                    "print('recovered', flush=True)\n"
                    "os.kill(os.getppid(), signal.SIGINT)\n"
                    "time.sleep(30)\n"
                )
                commands = [
                    ("worker", [sys.executable, "-u", "-c",
                                "import signal,time; signal.signal(signal.SIGINT, lambda *_: exit(0)); print('ready'); time.sleep(30)"]),
                    ("record", [sys.executable, "-u", "-c", script]),
                ]
                with redirect_stdout(io.StringIO()) as output:
                    status = supervise(commands, shutdown_seconds=2, restart_seconds=0.01)
                self.assertEqual(status, 0)
                self.assertIn("[worker] ready", output.getvalue())
                self.assertIn("[record] recovered", output.getvalue())
                self.assertIn("other components remain running", output.getvalue())
                self.assertEqual(output.getvalue().count("restarting in 0.0s"), 3)
                self.assertEqual(output.getvalue().count("[stack] Starting worker"), 1)
                self.assertIn("[stack] Stopped", output.getvalue())

    def test_sigint_shuts_down_children_cleanly(self):
        with tempfile.TemporaryDirectory(dir="/tmp/opencode") as temporary:
            marker = Path(temporary) / "stopped"
            script = (
                "import signal,time; from pathlib import Path\n"
                f"def stop(*_):\n Path({str(marker)!r}).write_text('clean'); exit(0)\n"
                "signal.signal(signal.SIGINT, stop)\n"
                "print('ready', flush=True)\n"
                "time.sleep(30)\n"
            )
            driver = (
                "from start import supervise\n"
                f"raise SystemExit(supervise([('worker', { [sys.executable, '-u', '-c', script]!r})], shutdown_seconds=2))"
            )
            process = subprocess.Popen([sys.executable, "-u", "-c", driver],
                                       stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
            try:
                for line in process.stdout:
                    if "[worker] ready" in line:
                        break
                process.send_signal(signal.SIGINT)
                output, _ = process.communicate(timeout=5)
                self.assertEqual(process.returncode, 0, output)
                self.assertEqual(marker.read_text(), "clean")
            finally:
                if process.poll() is None:
                    process.kill()
                    process.communicate()

    def test_start_failure_still_cleans_up_started_children(self):
        with redirect_stdout(io.StringIO()) as output:
            with self.assertRaises(FileNotFoundError):
                supervise([("worker", [sys.executable, "-c", "import time; time.sleep(30)"]),
                           ("missing", ["/does-not-exist/frs-command"])], shutdown_seconds=2)
        self.assertIn("[stack] Stopped", output.getvalue())
