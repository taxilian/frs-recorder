"""Offline end-to-end radio tests; no antenna traffic or RF transmission."""

from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

import recorder

try:
    import numpy as np
except ImportError:
    np = None


@unittest.skipUnless(np is not None and shutil.which("rtl_airband"),
                     "optional test requires numpy and rtl_airband")
class RadioPipelineTests(unittest.TestCase):
    def check_channels(self, numbers):
        with tempfile.TemporaryDirectory(
            dir="/tmp/opencode" if Path("/tmp/opencode").is_dir() else None
        ) as temp:
            root = Path(temp)
            config = recorder.validate_config({
                "channels": [{"number": n} for n in numbers],
                "recording": {"directory": "audio"},
            }, root)
            recorder.prepare_directories(config)
            iq = root / "test.iq"
            sample_rate = 1200000
            tones = dict(zip(numbers, (600, 900, 1200, 1500)))
            rng = np.random.default_rng(42)
            with iq.open("wb") as stream:
                for chunk in range(80):
                    t = (np.arange(120000) + chunk * 120000) / sample_rate
                    samples = 0.003 * (
                        rng.standard_normal(t.size) + 1j * rng.standard_normal(t.size)
                    )
                    active = ((t >= 1) & (t < 3)) | ((t >= 4.5) & (t < 6.5))
                    for n in numbers:
                        offset = recorder.FREQUENCIES[n] - 462400000
                        tone = tones[n]
                        phase = 2 * np.pi * offset * t + (2000 / tone) * np.sin(
                            2 * np.pi * tone * t
                        )
                        samples += active * 0.15 * np.exp(1j * phase)
                    interleaved = np.column_stack((samples.real, samples.imag))
                    stream.write(np.clip(interleaved * 127.5 + 128, 0, 255).astype("u1").tobytes())
            rendered = recorder.render_config(config).replace(
                'type = "rtlsdr";',
                f'type = "file"; filepath = "{iq}"; speedup_factor = 1.0;',
            )
            conf = root / "receiver.conf"
            conf.write_text(rendered)
            result = subprocess.run(
                [shutil.which("rtl_airband"), "-F", "-e", "-c", str(conf)],
                capture_output=True, text=True, timeout=30,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(recorder.publish_completed(config), 8, result.stderr)
            self.assertEqual(recorder.publish_completed(config), 0)
            rows = []
            for path in (root / "audio").rglob("*.mp3"):
                probe = subprocess.run(
                    ["ffprobe", "-v", "error", "-show_entries", "format=duration",
                     "-of", "default=noprint_wrappers=1:nokey=1", str(path)],
                    capture_output=True, text=True, check=True, timeout=10,
                )
                channel = int(path.relative_to(root / "audio").parts[0][3:])
                rows.append((channel, str(path), float(probe.stdout)))
            for n in numbers:
                self.assertEqual(sum(channel == n for channel, _, _ in rows), 2)
            for channel, path, duration in rows:
                relative = Path(path).relative_to(root / "audio")
                self.assertEqual(relative.parts[0], f"FRS{channel:02d}")
                self.assertEqual(len(relative.parts), 4)
                self.assertRegex(relative.name, r"^\d{6}(?:-\d{2,})?\.mp3$")
                self.assertGreater(duration, 1.7, (path, duration))
                self.assertLess(duration, 2.5, (path, duration))
                raw = subprocess.run(
                    ["ffmpeg", "-v", "error", "-i", path, "-f", "f32le",
                     "-ac", "1", "-ar", "16000", "-"],
                    capture_output=True, check=True, timeout=10,
                ).stdout
                audio = np.frombuffer(raw, dtype="<f4")
                audio = audio[len(audio) // 4:3 * len(audio) // 4]
                spectrum = np.abs(np.fft.rfft(audio * np.hanning(len(audio))))
                frequencies = np.fft.rfftfreq(len(audio), 1 / 16000)
                peak = frequencies[np.argmax(spectrum)]
                self.assertAlmostEqual(peak, tones[channel], delta=20, msg=path)

    def test_four_simultaneous_channels_two_transmissions_each(self):
        self.check_channels((1, 2, 3, 4))

    def test_mixed_channel_groups_with_12_5khz_spacing(self):
        self.check_channels((15, 1, 16, 2))


if __name__ == "__main__":
    unittest.main()
