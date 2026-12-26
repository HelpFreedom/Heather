"""Тесты MCP-сервера image-gen (в процессе, без сети и без настоящих папок Хизер)."""

import json
import unittest
from unittest.mock import patch
import os
import socket
import tempfile
import threading

import tools


class FakeGen:
    def __init__(self, ok=True, text="Готово: /x/tmp/gen/a.png"):
        self.ok, self.text = ok, text
        self.calls = []
        self.charges = None
        self.cleaned = 0

    def run(self, prompt, aspect="1:1", model=None, seed=None, *, charge=None):
        self.calls.append((prompt, aspect, model, seed))
        return self.ok, self.text

    def run_many(self, images, *, charges=None):
        self.charges = charges
        self.calls.append(tuple(i.get("prompt") for i in images))
        return self.ok, self.text

    def models_text(self):
        self.models_calls = getattr(self, "models_calls", 0) + 1
        return self.ok, "• x-ai/grok-imagine-image — Grok Image: 2,5 ₽ за картинку"

    def status(self):
        return "ключ на месте. Запросов за последний час: 0 из 5"

    def cleanup(self):
        self.cleaned += 1
        return 0


def rpc(server, method, params=None, id_=1):
    req = {"jsonrpc": "2.0", "method": method}
    if id_ is not None:
        req["id"] = id_
    if params is not None:
        req["params"] = params
    out = server.respond(json.dumps(req))
    return json.loads(out) if out else None


class TestServer(unittest.TestCase):
    def setUp(self):
        self.gen = FakeGen()
        self.s = tools.Server(self.gen)

    def test_two_requests_must_follow_daemon_decision(self):
        messages = []

        def serve():
            for reply in ({"ok": False, "result": "ждём предыдущий кадр"},
                          {"ok": True, "token": "token"}, {"ok": True}):
                conn, _ = server.accept()
                with conn, conn.makefile("rb") as r:
                    messages.append(json.loads(r.readline()))
                    conn.sendall((json.dumps(reply) + "\n").encode())

        with tempfile.TemporaryDirectory() as tmp, socket.socket(socket.AF_UNIX) as server:
            path = tmp + "/ctl"
            server.bind(path)
            server.listen()
            server.settimeout(3)
            thread = threading.Thread(target=serve, daemon=True)
            thread.start()
            with patch.dict(os.environ, HEATHER_MODULE="image-gen", HEATHER_SOCKET=path):
                req = dict(prompt="первая", purpose="открытка к празднику")
                self.assertTrue(self.s.call("generate_image", req)["isError"])
                self.assertFalse(self.gen.calls)
                self.assertFalse(self.s.call("generate_image", req)["isError"])
                self.assertEqual(len(self.gen.calls), 1)
            thread.join(3)
            self.assertFalse(thread.is_alive())
        self.assertEqual(messages[0]["purpose"], req["purpose"])
        self.assertNotIn("первая", str(messages))
        self.assertEqual(messages[-1]["release"], "token")

    def test_initialize(self):
        r = rpc(self.s, "initialize", {"protocolVersion": "2025-06-18"})
        self.assertEqual(r["result"]["protocolVersion"], "2025-06-18")
        self.assertIn("tools", r["result"]["capabilities"])

    def test_list(self):
        r = rpc(self.s, "tools/list")
        names = [t["name"] for t in r["result"]["tools"]]
        self.assertEqual(names, ["generate_image", "generate_images", "image_gen_models",
                                 "image_gen_status"])
        gi = r["result"]["tools"][0]
        self.assertEqual(gi["inputSchema"]["required"], ["prompt"])
        self.assertIn("1:1", gi["inputSchema"]["properties"]["aspect"]["enum"])
        self.assertIn("send_file", gi["description"])

    def test_portrait_and_experiment_stay_local(self):
        descriptions = rpc(self.s, "tools/list")["result"]["tools"]
        for entry in descriptions[:2]:
            props = entry["inputSchema"]["properties"]
            self.assertEqual(props["portrait"]["type"], "boolean")
            self.assertGreaterEqual(props["experiment"]["minLength"], 12)
        internal = dict(portrait=True, experiment="Хочу проверить новый образ")
        self.s.call("generate_image", dict(internal, prompt="парк"))
        self.assertEqual(self.s.gen.calls[-1], ("парк", "1:1", None, None))
        self.s.call("generate_images", dict(internal, images=[{"prompt":"сад"}, {"prompt":"мост"}]))
        self.assertEqual(self.s.gen.calls[-1], ("сад", "мост"))

    def test_notification_no_answer(self):
        self.assertIsNone(rpc(self.s, "notifications/initialized", id_=None))
        self.assertIsNone(self.s.respond(""))

    def test_ping(self):
        self.assertEqual(rpc(self.s, "ping")["result"], {})

    def test_unknown_method(self):
        self.assertEqual(rpc(self.s, "nope")["error"]["code"], -32601)

    def test_bad_json(self):
        self.assertEqual(json.loads(self.s.respond("{oops"))["error"]["code"], -32700)

    def test_common_scene_preserves_individual_descriptions(self):
        args = {"scene": "сосновый лес", "images": [{"prompt":"утро"}, {"prompt":"день"}]}
        self.assertFalse(self.s.call("generate_images", args)["isError"])
        self.assertEqual(self.s.gen.calls[-1], ("сосновый лес\nутро", "сосновый лес\nдень"))
        self.assertEqual(args["images"][0]["prompt"], "утро")
        self.s.call("generate_image", {"scene":"сосновый лес", "prompt":"вечер"})
        self.assertEqual(self.s.gen.calls[-1][0], "сосновый лес\nвечер")
        self.assertTrue(self.s.call("generate_image", {"scene":"х" * 1201, "prompt":"утро"})["isError"])

    def test_generate(self):
        r = rpc(self.s, "tools/call", {"name": "generate_image",
                                       "arguments": {"prompt": "кот", "aspect": "9:16"}})
        self.assertFalse(r["result"]["isError"])
        self.assertIn("a.png", r["result"]["content"][0]["text"])
        self.assertEqual(self.gen.calls, [("кот", "9:16", None, None)])

    def test_generate_default_aspect(self):
        rpc(self.s, "tools/call", {"name": "generate_image", "arguments": {"prompt": "кот"}})
        self.assertEqual(self.gen.calls, [("кот", "1:1", None, None)])

    def test_generate_error(self):
        self.gen.ok, self.gen.text = False, "ключ не найден: положи его в /k"
        r = rpc(self.s, "tools/call", {"name": "generate_image", "arguments": {"prompt": "кот"}})
        self.assertTrue(r["result"]["isError"])
        self.assertIn("ключ не найден", r["result"]["content"][0]["text"])

    def test_generate_with_model(self):
        r = rpc(self.s, "tools/call", {"name": "generate_image",
                                       "arguments": {"prompt": "кот", "aspect": "2:3",
                                                     "model": "x-ai/grok-imagine-image"}})
        self.assertFalse(r["result"]["isError"])
        self.assertEqual(self.gen.calls, [("кот", "2:3", "x-ai/grok-imagine-image", None)])

    def test_generate_with_seed(self):
        r = rpc(self.s, "tools/call", {"name": "generate_image",
                                       "arguments": {"prompt": "кот", "model": "qwen/image-2.1", "seed": 42}})
        self.assertFalse(r["result"]["isError"])
        self.assertEqual(self.gen.calls, [("кот", "1:1", "qwen/image-2.1", 42)])

    def test_seed_in_schema(self):
        gi = rpc(self.s, "tools/list")["result"]["tools"][0]
        seed = gi["inputSchema"]["properties"]["seed"]
        self.assertEqual(seed["type"], "integer")
        self.assertEqual((seed["minimum"], seed["maximum"]), (0, 4294967295))
        self.assertIn("qwen/image-2.1", seed["description"])
        self.assertEqual(gi["inputSchema"]["required"], ["prompt"])          # seed необязателен
        self.assertIn(".json", gi["description"])                            # про описание рядом

    def test_version(self):
        r = rpc(self.s, "initialize", {})
        self.assertEqual(r["result"]["serverInfo"]["version"], "1.5.0")

    def test_model_in_schema(self):
        tools_ = {t["name"]: t for t in rpc(self.s, "tools/list")["result"]["tools"]}
        props = tools_["generate_image"]["inputSchema"]["properties"]
        self.assertEqual(props["model"]["type"], "string")
        self.assertEqual(tools_["generate_image"]["inputSchema"]["required"], ["prompt"])  # model необязателен
        self.assertIn("image_gen_models", tools_["generate_image"]["description"])
        self.assertIn("денег не тратит", tools_["image_gen_models"]["description"])
        self.assertEqual(tools_["image_gen_models"]["inputSchema"]["properties"], {})

    def test_models(self):
        r = rpc(self.s, "tools/call", {"name": "image_gen_models", "arguments": {}})
        self.assertFalse(r["result"]["isError"])
        self.assertIn("grok", r["result"]["content"][0]["text"])
        self.assertEqual(self.gen.calls, [])                 # список не рисует
        self.gen.ok = False
        r = rpc(self.s, "tools/call", {"name": "image_gen_models", "arguments": {}})
        self.assertTrue(r["result"]["isError"])

    def test_status(self):
        r = rpc(self.s, "tools/call", {"name": "image_gen_status", "arguments": {}})
        self.assertFalse(r["result"]["isError"])

    def test_unknown_tool(self):
        r = rpc(self.s, "tools/call", {"name": "rm_rf", "arguments": {}})
        self.assertTrue(r["result"]["isError"])

    def test_bad_arguments_type(self):
        r = rpc(self.s, "tools/call", {"name": "generate_image", "arguments": "кот"})
        self.assertEqual(self.gen.calls, [(None, "1:1", None, None)])
        self.assertIn("result", r)


if __name__ == "__main__":
    unittest.main()
