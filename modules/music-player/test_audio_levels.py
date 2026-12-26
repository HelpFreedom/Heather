import json
import os
from pathlib import Path
import struct
import sys
import tempfile
import unittest

import audio_levels as levels


class AudioLevelsTest(unittest.TestCase):
    def test_silence_noise_and_independent_stereo_channels(self):
        self.assertFalse(levels.audible(bytes(levels.SAMPLE_BYTES)))
        self.assertFalse(levels.audible(struct.pack("<hh", 20, -20) * levels.FRAMES))
        self.assertTrue(levels.audible(struct.pack("<hh", 300, -300) * levels.FRAMES))
        with self.assertRaises(ValueError):
            levels.audible(b"")

    def test_measure_returns_only_completed_samples_from_matching_monitors(self):
        script = """#!/usr/bin/env python3
import struct, sys, time
target = next(a for a in sys.argv[1:] if a.startswith('--monitor-stream='))
monitor = next(a for a in sys.argv[1:] if a.startswith('--device='))
if target == '--monitor-stream=1' and monitor == '--device=speakers.monitor':
    pcm = b'\\0' * 12800
elif target == '--monitor-stream=2' and monitor == '--device=headphones.monitor':
    pcm = struct.pack('<hh', 300, -300) * 3200
else:
    pcm = b''
sys.stdout.buffer.write(pcm)
sys.stdout.flush()
if target == '--monitor-stream=3':
    time.sleep(10)
"""
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "parec"
            path.write_text(script.replace("/usr/bin/env python3", sys.executable, 1))
            path.chmod(0o700)
            env = {**os.environ, "PATH": str(path.parent)}
            sinks = [{"index": 7, "monitor_source": "speakers.monitor"},
                     {"index": 8, "monitor_source": "headphones.monitor"}]

            def run(cmd, *, timeout):
                self.assertEqual(cmd, ["pactl", "-f", "json", "list", "sinks"])
                return 0, json.dumps(sinks), ""

            streams = [{"index": 1, "sink": 7}, {"index": 2, "sink": 8},
                       {"index": 3, "sink": 7}, {"index": 4, "sink": 99}]
            self.assertEqual(levels.measure(streams, run, env), {1: False, 2: True})
