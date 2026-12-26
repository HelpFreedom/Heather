"""Тесты MCP-сервера, настоящего Host (с поддельными parec и python) и воркера whisper."""

from __future__ import annotations

import io
import json
import os
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

import ears
import tools
import whisper_worker
from ears import EarsError, Host, ModelChoice

HERE = Path(__file__).resolve().parent


class FakeEars:
    def __init__(self):
        self.calls = []

    def listen_system(self, seconds=None, language=None):
        self.calls.append(("listen_system", seconds, language))
        return True, "текст системы"

    def listen_mic(self, seconds=None, language=None):
        self.calls.append(("listen_mic", seconds, language))
        return False, "Микрофон выключен хозяином"

    def now_playing(self):
        return True, "ничего"

    def status(self):
        raise RuntimeError("сломалось")


class TestMcp(unittest.TestCase):
    def setUp(self):
        self.ears = FakeEars()
        self.server = tools.Server(self.ears)

    def ask(self, obj):
        out = self.server.respond(json.dumps(obj))
        return json.loads(out) if out is not None else None

    def test_initialize_and_list(self):
        r = self.ask({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                      "params": {"protocolVersion": "2025-06-18"}})
        self.assertEqual(r["result"]["protocolVersion"], "2025-06-18")
        self.assertIn("tools", r["result"]["capabilities"])
        r = self.ask({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        names = [t["name"] for t in r["result"]["tools"]]
        self.assertEqual(names, ["listen_system", "listen_mic", "now_playing", "ears_status"])
        for t in r["result"]["tools"]:
            self.assertRegex(t["description"], "[а-я]")
            self.assertEqual(t["inputSchema"]["type"], "object")
        props = r["result"]["tools"][0]["inputSchema"]["properties"]
        self.assertEqual(props["seconds"]["maximum"], 120)
        self.assertEqual(r["result"]["tools"][1]["inputSchema"]["properties"]["seconds"]["maximum"], 60)

    def test_ping_and_notifications(self):
        self.assertEqual(self.ask({"jsonrpc": "2.0", "id": "p", "method": "ping"})["result"], {})
        self.assertIsNone(self.ask({"jsonrpc": "2.0", "method": "notifications/initialized"}))
        self.assertIsNone(self.server.respond("   "))
        self.assertEqual(json.loads(self.server.respond("{нет"))["error"]["code"], -32700)
        r = self.ask({"jsonrpc": "2.0", "id": 3, "method": "resources/list"})
        self.assertEqual(r["error"]["code"], -32601)

    def test_calls(self):
        r = self.ask({"jsonrpc": "2.0", "id": 4, "method": "tools/call",
                      "params": {"name": "listen_system", "arguments": {"seconds": 20, "language": "en"}}})
        self.assertEqual(r["result"]["content"][0]["text"], "текст системы")
        self.assertFalse(r["result"]["isError"])
        self.assertEqual(self.ears.calls[-1], ("listen_system", 20, "en"))
        r = self.ask({"jsonrpc": "2.0", "id": 5, "method": "tools/call",
                      "params": {"name": "listen_mic", "arguments": None}})
        self.assertTrue(r["result"]["isError"])
        r = self.ask({"jsonrpc": "2.0", "id": 6, "method": "tools/call",
                      "params": {"name": "ears_status"}})
        self.assertTrue(r["result"]["isError"])
        self.assertIn("сломалось", r["result"]["content"][0]["text"])
        r = self.ask({"jsonrpc": "2.0", "id": 7, "method": "tools/call",
                      "params": {"name": "set_mic", "arguments": {}}})
        self.assertTrue(r["result"]["isError"])

    def test_stdio_process(self):
        """Сервер как процесс: строка на вход — строка на выход, без звука и сети."""
        with tempfile.TemporaryDirectory() as td:
            env = dict(os.environ, XDG_CONFIG_HOME=td, PATH="/nonexistent")
            reqs = [{"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
                    {"jsonrpc": "2.0", "method": "notifications/initialized"},
                    {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}]
            p = subprocess.run([sys.executable, str(HERE / "tools.py")], cwd=str(HERE), env=env,
                               input="".join(json.dumps(r) + "\n" for r in reqs),
                               capture_output=True, text=True, timeout=30)
        lines = [json.loads(x) for x in p.stdout.splitlines()]
        self.assertEqual([x["id"] for x in lines], [1, 2])
        self.assertEqual(len(lines[1]["result"]["tools"]), 4)


def _script(path: Path, body: str) -> Path:
    path.write_text(body)
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


class TestHost(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.dir = Path(self._td.name)
        self.bin = self.dir / "bin"
        self.bin.mkdir()
        self.env = mock.patch.dict(os.environ, {"PATH": f"{self.bin}:/usr/bin:/bin"})
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self._td.cleanup()

    def test_record_reads_exact_seconds_and_stops_parec(self):
        log = self.dir / "args"
        _script(self.bin / "parec", f"""#!{sys.executable}
import sys, time
open({str(log)!r}, "w").write(" ".join(sys.argv[1:]))
out = sys.stdout.buffer
for _ in range(100):
    out.write(b"\\x01\\x00" * 16000); out.flush()
time.sleep(30)
""")
        t0 = time.monotonic()
        pcm = Host({}).record("src.monitor", 2)
        self.assertEqual(len(pcm), 2 * 16000 * 2)
        self.assertLess(time.monotonic() - t0, 10)
        args = log.read_text()
        for a in ("--device=src.monitor", "--rate=16000", "--channels=1", "--format=s16le",
                  "--raw", "--client-name=heather-ears"):
            self.assertIn(a, args)

    def test_record_no_data(self):
        _script(self.bin / "parec", "#!/bin/sh\nexit 1\n")
        with self.assertRaises(EarsError):
            Host({}).record("x", 2)

    def test_transcribe_runs_worker_niced_offline(self):
        argsf, envf = self.dir / "argv", self.dir / "env"
        py = _script(self.dir / "fakepy", f"""#!{sys.executable}
import json, os, sys
open({str(argsf)!r}, "w").write(json.dumps(sys.argv))
open({str(envf)!r}, "w").write(json.dumps(dict(os.environ)))
print("лог модели в stdout")
print(json.dumps({{"ok": True, "segments": [], "model": "medium"}}))
""")
        wav = self.dir / "a.wav"
        wav.write_bytes(b"RIFF")
        choice = ModelChoice("large-v3", "/m/l", "cuda", "int8_float16", cpu_name="medium",
                             cpu_path="/m/m")
        with mock.patch.dict(os.environ, {"HTTPS_PROXY": "http://127.0.0.1:8888",
                                          "ELEVENLABS_API_KEY": "секрет"}):
            res = Host({"whisper_python": str(py)}).transcribe(wav, choice, "auto", 0.6, 30)
        self.assertEqual(res["model"], "medium")
        argv = json.loads(argsf.read_text())
        self.assertIn("-I", argv)
        self.assertTrue(argv[2].endswith("whisper_worker.py"))
        self.assertEqual(argv[argv.index("--model") + 1], "/m/l")
        self.assertEqual(argv[argv.index("--cpu-model") + 1], "/m/m")
        self.assertEqual(argv[argv.index("--vad-threshold") + 1], "0.6")
        env = json.loads(envf.read_text())
        self.assertEqual(env["HF_HUB_OFFLINE"], "1")
        self.assertEqual(env["HTTPS_PROXY"], "http://127.0.0.1:9")
        self.assertNotIn("ELEVENLABS_API_KEY", env)

    def test_transcribe_uses_nice(self):
        rec = []

        class P:
            returncode = 0

            def communicate(self, timeout=None):
                return b'{"ok": true, "segments": []}\n', b""

        def fake_popen(cmd, **kw):
            rec.append((cmd, kw))
            return P()

        py = _script(self.dir / "py", "#!/bin/sh\n")
        with mock.patch.object(ears.subprocess, "Popen", fake_popen):
            Host({"whisper_python": str(py)}).transcribe(
                self.dir / "a.wav", ModelChoice("base", "/b", "cpu", "int8"), "ru", 0.5, 10)
        cmd, kw = rec[0]
        self.assertEqual(cmd[:3], ["nice", "-n", "19"])
        self.assertTrue(kw["start_new_session"])

    def test_transcribe_errors(self):
        wav = self.dir / "a.wav"
        wav.write_bytes(b"x")
        c = ModelChoice("base", "/b", "cpu", "int8")
        with self.assertRaises(EarsError):
            Host({"whisper_python": str(self.dir / "нет")}).transcribe(wav, c, "ru", 0.5, 10)
        bad = _script(self.dir / "bad", '#!/bin/sh\necho \'{"ok": false, "error": "CUDA OOM"}\'\n')
        with self.assertRaisesRegex(EarsError, "CUDA OOM"):
            Host({"whisper_python": str(bad)}).transcribe(wav, c, "ru", 0.5, 10)
        silent = _script(self.dir / "silent", "#!/bin/sh\nexit 3\n")
        with self.assertRaisesRegex(EarsError, "без ответа"):
            Host({"whisper_python": str(silent)}).transcribe(wav, c, "ru", 0.5, 10)
        slow = _script(self.dir / "slow", "#!/bin/sh\nsleep 30\n")
        t0 = time.monotonic()
        with self.assertRaisesRegex(EarsError, "не уложился"):
            Host({"whisper_python": str(slow)}).transcribe(wav, c, "ru", 0.5, 1)
        self.assertLess(time.monotonic() - t0, 10)

    def test_free_vram(self):
        _script(self.bin / "nvidia-smi", "#!/bin/sh\necho 5817\n")
        self.assertEqual(Host({}).free_vram_mib(), 5817)
        _script(self.bin / "nvidia-smi", "#!/bin/sh\necho 'NVIDIA-SMI has failed'\nexit 9\n")
        self.assertIsNone(Host({}).free_vram_mib())

    def test_whisper_env_cuda_libs(self):
        venv = self.dir / "venv"
        lib = venv / "lib" / "python3.11" / "site-packages" / "nvidia" / "cudnn" / "lib"
        lib.mkdir(parents=True)
        env = ears.whisper_env(venv / "bin" / "python")
        self.assertEqual(env["LD_LIBRARY_PATH"], str(lib))
        self.assertEqual(env["TRANSFORMERS_OFFLINE"], "1")


class TestWorker(unittest.TestCase):
    """Логика воркера без faster-whisper: тяжёлые функции подменены."""

    def run_main(self, args):
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = whisper_worker.main(args)
        return rc, json.loads(buf.getvalue().strip().splitlines()[-1])

    BASE = ["--audio", "a.wav", "--model", "/m/l", "--model-name", "large-v3",
            "--cpu-model", "/m/m", "--cpu-model-name", "medium"]

    def test_no_speech_no_model(self):
        with mock.patch.object(whisper_worker, "load_wav", return_value=[0.0] * 16000), \
             mock.patch.object(whisper_worker, "speech_seconds", return_value=0.1), \
             mock.patch.object(whisper_worker, "transcribe") as tr:
            rc, res = self.run_main(self.BASE)
        self.assertEqual(rc, 0)
        self.assertEqual(res["segments"], [])
        tr.assert_not_called()

    def test_cuda_failure_falls_back_to_cpu(self):
        calls = []

        def fake_tr(audio, path, device, compute, language, thr, threads):
            calls.append((path, device, compute, language))
            if device == "cuda":
                raise RuntimeError("CUDA failed with error out of memory")
            return {"language": "ru", "segments": [{"text": "привет"}]}

        with mock.patch.object(whisper_worker, "load_wav", return_value=[0.1]), \
             mock.patch.object(whisper_worker, "speech_seconds", return_value=3.0), \
             mock.patch.object(whisper_worker, "transcribe", fake_tr):
            rc, res = self.run_main(self.BASE + ["--language", "ru"])
        self.assertEqual(rc, 0)
        self.assertEqual(calls, [("/m/l", "cuda", "int8_float16", "ru"), ("/m/m", "cpu", "int8", "ru")])
        self.assertEqual((res["model"], res["device"]), ("medium", "cpu"))
        self.assertIn("процессоре", res["fallback"])

    def test_auto_language_and_error(self):
        seen = []
        with mock.patch.object(whisper_worker, "load_wav", return_value=[0.1]), \
             mock.patch.object(whisper_worker, "speech_seconds", return_value=3.0), \
             mock.patch.object(whisper_worker, "transcribe",
                               side_effect=lambda *a: seen.append(a[4]) or {"segments": []}):
            self.run_main(self.BASE)
        self.assertEqual(seen, [None])
        with mock.patch.object(whisper_worker, "load_wav", side_effect=ValueError("не WAV")):
            rc, res = self.run_main(self.BASE)
        self.assertEqual(rc, 1)
        self.assertFalse(res["ok"])

    def test_worker_is_python311_compatible(self):
        import ast
        src = (HERE / "whisper_worker.py").read_text()
        tree = ast.parse(src, feature_version=(3, 11))
        mods = {n.names[0].name.split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.Import)}
        mods |= {n.module.split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)}
        self.assertTrue(mods <= {"argparse", "gc", "json", "sys", "wave", "numpy", "faster_whisper"},
                        mods)


class TestManifest(unittest.TestCase):
    def test_manifest(self):
        m = json.loads((HERE / "manifest.json").read_text())
        self.assertEqual(m["name"], "ears")
        self.assertEqual(sorted(m["permissions"]), ["exec", "microphone", "read_system"])
        self.assertEqual(m["tools"], ["python3", "tools.py"])
        self.assertNotIn("sensor", m)


if __name__ == "__main__":
    unittest.main()
