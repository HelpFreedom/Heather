import asyncio
import hashlib
import importlib.metadata
import importlib.machinery
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from heather import config, study, study_script_worker as worker, study_scripts as scripts
from heather.store import Store
from tests.fakecore import make_core


URL = "https://example.org/observations.csv"
CODE = "values = [float(row['value']) for row in data]\nresult = {'count': len(values), 'median': median(values)}"
CSV = {"input": "csv", "url": URL, "code": CODE}
SYNTHETIC = {"input": "synthetic", "url": "", "code": "result = sum([2, 3])"}



def approved_package_fixture():
    from heather import study_dependencies as deps
    try:
        dist = importlib.metadata.distribution("pycryptodomex")
    except importlib.metadata.PackageNotFoundError:
        raise unittest.SkipTest("Системный Cryptodome.Hash.keccak отсутствует")
    native = next((f"Cryptodome/Hash/_keccak{suffix}" for suffix in importlib.machinery.EXTENSION_SUFFIXES
                   if dist.locate_file(f"Cryptodome/Hash/_keccak{suffix}").is_file()), None)
    if not native:
        raise unittest.SkipTest("Системный нативный модуль отсутствует")
    # Synthetic trusted manifest for these installed bytes. The actual audit is covered separately.
    hashes = {name:hashlib.sha256(dist.locate_file(name).read_bytes()).hexdigest() for name in (*deps.SOURCES, native)}
    return {"ok":True, "result":{"name":"pycryptodomex", "version":dist.version,
        "status":"no_known_findings", "local_integrity":{"source":"pacman_mtree", "status":"verified", "files":hashes}}}


class ScriptPolicyTest(unittest.TestCase):
    def test_worker_result_is_validated_by_controller(self):
        for reply in ({"status": "budget", "delay": 100}, {"status": ["ok"]},
                      {"status": "ok", "value": 1, "resources": []}):
            self.assertIn(scripts._worker_result(reply, set(), 1)["status"], {"invalid_protocol", "invalid_result"})
        reply = {"status":"calculation_error", "error":"приватная строка", "line":True,
                 "shapes":{"data":{"name":"private value"}}}
        self.assertEqual(scripts._worker_result(reply, {"data"}, 1), {"status":"calculation_error"})
        for bad_json in ('{"status": "budget", "status": "ok"}', '{"line": NaN}'):
            with self.assertRaises(ValueError):
                worker.strict_json(bad_json)

    def test_isolation_setup_failure_stops_before_reading_program(self):
        with patch.object(worker, "confine", side_effect=OSError("missing library")), patch.object(worker.sys, "stdin", None):
            self.assertEqual(worker.run(), {"status":"isolation_unavailable"})

    def test_bounded_numeric_output(self):
        for value in ("всё подтверждено", float("inf"), 2**300, [0]*101, {"bad\nkey": 1}):
            self.assertFalse(worker.numeric_result(value))

    def test_public_text_requires_explicit_format_and_one_bounded_printable_string(self):
        for value in ("", "line\nbreak", "\u202eNOT", "a"*2049, {"text": "hello"}, 7):
            self.assertFalse(worker.valid_result(value, "public_text"))
        sample = {"status":"ok", "value":"Éд-42"}
        self.assertEqual(scripts._worker_result(sample, set(), 1)["status"], "invalid_result")
        self.assertEqual(scripts._worker_result(sample, set(), 1, "public_text"), sample)

    def test_older_catalog_only_migrates_when_a_text_tool_is_saved(self):
        with tempfile.TemporaryDirectory() as d:
            store = Store(Path(d) / "old.db")
            self.addCleanup(store._db.close)
            store._db.execute("ALTER TABLE chat_sandbox_tools DROP COLUMN output")
            store._db.execute("ALTER TABLE chat_sandbox_tools DROP COLUMN dependencies")
            mid = store.add_message("user", "Создай инструмент")["id"]
            args = (mid, "Создай инструмент", "метка", "Описание", "digest", "result=data['n']")
            first = store.save_sandbox_tool(*args)
            self.assertEqual(store.sandbox_tool(first["id"])["output"], "numeric")
            self.assertNotIn("output", store._tool_columns())
            with self.assertRaises(ValueError):
                store.save_sandbox_tool(*args, "public_text")
            self.assertNotIn("output", store._tool_columns())
            added = store.save_sandbox_tool(*args[:2], "текст", *args[3:], "public_text")
            self.assertEqual(store.sandbox_tool(first["id"])["output"], "numeric")
            self.assertEqual(store.sandbox_tool(added["id"])["output"], "public_text")
            self.assertNotIn("dependencies", store._tool_columns())
            self.assertEqual(store.sandbox_tool(first["id"])["dependencies"], [])
            with self.assertRaises(ValueError):
                store.save_sandbox_tool(*args, dependencies=["pycryptodomex"])
            self.assertNotIn("dependencies", store._tool_columns())
            third = store.save_sandbox_tool(*args[:2], "пакет", *args[3:], dependencies=["pycryptodomex"])
            self.assertEqual(store.sandbox_tool(third["id"])["dependencies"], ["pycryptodomex"])
            store.delete_message(mid)
            self.assertEqual(store.sandbox_tools(2**63-1)["tools"], [])

    def test_proposed_experiment_must_match_the_declared_source(self):
        simulated = ("import math, random\nvalues = []\nfor n in range(9):\n"
                     "    values.append(math.sin(n) + random.uniform(0, 1))\nresult = min(values)")
        for code in ("# нет исходного наблюдения\nresult = False", simulated):
            self.assertIsNone(scripts.proposal({**SYNTHETIC, "input":"files", "code":code}))
            self.assertIsNone(scripts.proposal({**CSV, "code":code}))
            self.assertIsNotNone(scripts.proposal({**SYNTHETIC, "code":code}))
        for code in ("from builtins import open as read\nresult = bool(read('table.csv').read())",
                     "result = len(list_files())", "reader = globals()['open']\nresult = len(reader('x.txt').read())",
                     "if False: open = 4\nresult = int(open('table.txt').read())"):
            self.assertIsNotNone(scripts.proposal({**SYNTHETIC, "input":"files", "code":code}))
        self.assertIsNotNone(scripts.proposal(CSV))
        # Leave large or deeply nested programs to the resource-limited worker.
        self.assertFalse(scripts.independent_of_input({**CSV, "code": "-" * 2048 + "1"}))

    def test_invalid_input_never_becomes_a_synthetic_experiment(self):
        for changes in ({"input":"synthetic"}, {"input":"json", "url":""}, {"url":"file:///sample.csv"},
                        {"url":"https://127.0.0.1/sample.csv"}, {"code":""}):
            self.assertIsNone(scripts.spec({**CSV, **changes}))

    def test_sources_and_byte_limits(self):
        src = {"name":"data1", "input":"json", "url":URL}
        for sources in ([src, src], [{"name":"local", "input":"json", "url":"https://127.0.0.1/data"}],
                        [{**src, "name":"a/path"}], [{**src, "input":"text"}]):
            self.assertIsNone(scripts.spec({**SYNTHETIC, "sources":sources}))
        for code in ("ф"*(scripts.MAX_CODE//2+1), chr(0xd800)):
            self.assertIsNone(scripts.spec({**SYNTHETIC, "code":code}))
        self.assertIsNotNone(scripts.spec({**SYNTHETIC, "code":"a"*scripts.MAX_CODE}))



@unittest.skipUnless(os.environ.get("HEATHER_TEST_STUDY_SANDBOX") == "1", "явная проверка системной песочницы")
class RealSandboxTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(config, "HOME", self.home))
        self.enterContext(patch.object(config, "DEV", False))
        self.data_dir = self.home / "tmp" / "study_data"
        self.data_dir.mkdir(parents=True)

    async def test_encodings_and_digests_for_public_data_under_seccomp(self):
        code = ("import base64, binascii, hashlib\nraw = base64.b64decode(data['encoded'])\n"
                "result = binascii.hexlify(hashlib.sha256(raw).digest()).decode()")
        result = await scripts.execute(dict(SYNTHETIC, code=code), cache={}, clock=lambda: 0,
                                       params={"encoded":"YWJj"}, output="public_text")
        self.assertEqual(result.get("value"), hashlib.sha256(b"abc").hexdigest(), result)

    async def test_optional_system_keccak_under_seccomp(self):
        from heather import study_dependencies as deps
        lookup = self.enterContext(patch.object(deps.dependency_audit, "call", new_callable=AsyncMock))
        source = "result = __import__('Cryptodome.Hash.keccak', fromlist=['new']).new(digest_bits=256).hexdigest()"
        opts = {"cache":{}, "clock":lambda: 0, "output":"public_text"}
        program = dict(SYNTHETIC, code=source)
        self.assertIn((await scripts.execute(program, **opts))["status"], ("module_unavailable", "capability_denied"))
        lookup.assert_not_called()
        program["dependencies"] = ["pycryptodomex"]
        for status in ("blocked", "unverified"):
            lookup.return_value = {"ok":True, "result":{"status":status}}
            self.assertEqual((await scripts.execute(program, **opts))["status"], "dependency_" + status)
        lookup.return_value = approved_package_fixture()
        metadata = lookup.return_value["result"]
        result = await scripts.execute(program, **opts)
        self.assertEqual(result.get("value"), "c5d2460186f7233c927e7db2dcc703c0e500b653ca82273b7bfad8045d85a470", result)
        self.assertEqual(result["dependency_check"]["version"], metadata["version"])
        metadata["local_integrity"]["files"]["Cryptodome/Hash/keccak.py"] = "0"*64
        self.assertEqual((await scripts.execute(program, **opts))["status"], "dependency_unverified")
        lookup.assert_awaited_with({"action":"installed", "name":"Cryptodome.Hash.keccak"})

    async def test_authored_code_runs_on_two_inputs_and_reports_actual_failures(self):
        sample = b"id,value\na,3\nb,7\nc,11\n"
        result = await scripts.execute(CSV, cache={URL:sample}, clock=lambda:100)
        self.assertEqual(result["status"], "ok", result)
        self.assertEqual(result["value"], {"count":3, "median":7})
        self.assertEqual(result["input_sha256"], hashlib.sha256(sample).hexdigest())
        self.assertTrue(result["cached"])
        for code, status in (("result = 4 / 0", "calculation_error"), ("import absent_study_fixture", "module_unavailable"),
                             ("example = 12", "invalid_result"), ("result =", "syntax")):
            r = await scripts.execute({**SYNTHETIC, "code":code}, cache={}, clock=lambda:100)
            self.assertEqual(r["status"], status, r)
        result = await scripts.execute(SYNTHETIC, cache={}, clock=lambda:100)
        self.assertEqual(result["value"], 5)
        self.assertNotIn("input_sha256", result)

    async def test_live_requests_protocol_is_lazy_and_reads_each_source_once(self):
        first = {"name":"rows", "input":"csv", "url":URL}
        second = {"name":"extra", "input":"json", "url":"https://example.org/data.json"}
        unused = {"name":"unused", "input":"csv", "url":"https://example.org/unneeded.csv"}
        code = ("from statistics import median\nimport math\ndef calc(rows):\n"
                "    return median([int(r.get('value')) for r in rows])\n"
                "rows = fetch('rows')\nvalue = calc(rows)\n"
                "if value > 0:\n    value += math.floor(fetch('extra')['factor'])\n"
                "result = [value, len(fetch('rows'))]")
        program = {**SYNTHETIC, "code": code + "\n" + "# пример\n"*2000, "sources":[first, second, unused]}
        sample = {URL: b"value\n2\n4\n", second["url"]: b'{"factor": 1.3}'}
        gets = []
        async def read(url, cache, **kwargs):
            gets.append(url)
            return sample[url], {"reused": False}
        with patch.object(scripts.study_console, "_input", side_effect=read):
            run = await scripts.execute(program, cache={}, clock=lambda:10)
        self.assertEqual(run["status"], "ok", run.get("status"))
        self.assertEqual(run["value"], [4, 2])
        self.assertEqual(gets, [first["url"], second["url"]])
        self.assertEqual([r["url"] for r in run["resources"]], gets)
        self.assertEqual(run["resources"][1]["sha256"], hashlib.sha256(sample[second["url"]]).hexdigest())

    async def test_denial_invalid_data_and_unavailable_sources(self):
        source = {"name":"source", "input":"json", "url":URL}
        program = {**SYNTHETIC, "code":"result = len(fetch('source'))", "sources":[source]}
        with patch.object(scripts.study_console, "_input", new_callable=AsyncMock) as read:
            run = await scripts.execute(program, cache={}, clock=lambda:0,
                                        before_fetch=lambda *a: {"status":"budget", "delay":12})
            read.assert_not_awaited()
            self.assertEqual(run["status"], "budget")
            read.return_value = None, {"status":"http_error"}
            run = await scripts.execute(program, cache={}, clock=lambda:0)
            self.assertEqual((run["status"], run["failed_url"]), ("http_error", URL))
            read.return_value = b'{"n":2,"n":5}', {}
            run = await scripts.execute(program, cache={}, clock=lambda:0)
            self.assertEqual(run["status"], "invalid_data")

    async def test_model_can_repair_from_observed_schema_without_row_values(self):
        raw = b'{"region":{"events":[{"day":"private-test-value"}]}}'
        program = {**CSV, "input":"json", "code":"result = data['region']['events'].items()"}
        failure = await scripts.execute(program, cache={URL:raw}, clock=lambda:10)
        self.assertEqual((failure["status"], failure["line"]), ("calculation_error", 1))
        self.assertEqual(failure["shapes"]["data"]["region"]["events"], [{"day":"str"}])
        self.assertNotIn("private-test-value", str(failure))
        code = "result = sum(len(r['events']) for r in data.values() if isinstance(r.get('events'), list))"
        run = await scripts.execute({**program, "code":code}, cache={URL:raw}, clock=lambda:10)
        self.assertEqual(run["value"], 1)

    async def test_grouping_sorting_and_skipping_bad_cells_in_real_sandbox(self):
        program = """
groups = {}
for row in data:
    try:
        n = int(row['value'])
    except ValueError:
        continue
    groups.setdefault(row['group'], []).append(n)
ranked = sorted(groups.items(), key=lambda pair: sum(pair[1]), reverse=True)
result = {key: sum(values) for key, values in ranked}
"""
        sample = b"group,value\na,3\na,2\nb,6\nc,missing\n"
        run = await scripts.execute({**CSV, "code":program}, cache={URL:sample}, clock=lambda:0)
        self.assertEqual(list(run["value"].items()), [("b",6), ("a",5)])
        run = await scripts.execute({**SYNTHETIC, "code":"result = open('example')"}, cache={}, clock=lambda:0)
        self.assertEqual(run["status"], "capability_denied")
        self.assertEqual(run["line"],1)

    async def test_general_python_syntax_and_actual_input(self):
        code = """
from collections import Counter
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

@dataclass
class Entry:
    value: Decimal

def amounts(rows):
    for row in rows:
        try:
            raw = row.amount
        except AttributeError as exc:
            raw = row['value']
        match raw.strip():
            case '' | '-': continue
            case text: yield Entry(Decimal(text))

if __name__ == '__main__':
    print('diagnostic from authored code')
    totals = Counter(r.value for r in amounts(globals()['data']))
    result = [int(sum(totals.elements())), datetime.strptime('2026-12-05', '%Y-%m-%d').day]
"""
        run = await scripts.execute({**CSV, "code":code}, cache={URL:b"value\n3\n-\n7\n"}, clock=lambda:0)
        self.assertEqual((run["status"], run.get("value")), ("ok", [10,5]), run)
        run = await scripts.execute({**CSV, "code":"result = 42"}, cache={URL:b"value\n3\n"}, clock=lambda:0)
        self.assertEqual(run["status"], "unused_input")

    async def test_operating_system_denies_file_and_process_operations(self):
        for code in ("open('/usr/bin/python3', 'rb')", "open('/work/scratch', 'w')",
                     "import os\nos.posix_spawn('/usr/bin/true', ['true'], {})"):
            run = await scripts.execute({**SYNTHETIC, "code":code}, cache={}, clock=lambda:0)
            self.assertEqual(run["status"], "capability_denied", run)

    async def test_untrusted_output_cannot_supply_scheduler_decisions(self):
        code = """import sys
print('{"status":"budget","delay":123}', file=sys.__stdout__, flush=True)
result = 1"""
        run = await scripts.execute({**SYNTHETIC, "code":code}, cache={}, clock=lambda:0)
        self.assertEqual(run["status"], "invalid_protocol")
        self.assertNotIn("delay", run)

    async def test_local_data_read_write_reopen_with_both_entry_styles(self):
        text = 'значение\n17\n'
        (self.data_dir / 'пример.csv').write_text(text)
        code = """
from pathlib import Path
import csv, glob, os
folder = os.path.join(os.path.dirname(__file__), "study_data")
path, = glob.glob(os.path.join(folder, "*.csv"))
with open(path, newline="", encoding="utf-8") as f:
    value = int(next(csv.DictReader(f))["значение"])
Path("результат.json").write_text(str(value * 2), encoding="utf-8")
result = value
"""
        run = await scripts.execute({**SYNTHETIC, "code":code}, cache={}, clock=lambda:0)
        self.assertEqual((run["status"], run.get("value")), ("ok", 17), run)
        self.assertEqual([f["access"] for f in run["files"]], ["list", "read", "write"])
        self.assertEqual(run["files"][1]["sha256"], hashlib.sha256(text.encode()).hexdigest())
        self.assertEqual((self.data_dir / "результат.json").read_bytes(), b"34")
        more = """import json
with open('tmp/study_data/результат.json', 'rb') as f:
    result = json.load(f)"""
        run = await scripts.execute({**SYNTHETIC, "input":"files", "code":more}, cache={}, clock=lambda:0)
        self.assertEqual((run["status"], run.get("value")), ("ok", 34))

    async def test_files_as_input_requires_an_observed_read(self):
        run = await scripts.execute({**SYNTHETIC, "input":"files"}, cache={}, clock=lambda:0)
        self.assertEqual(run["status"], "unused_input")

    async def test_binary_larger_than_one_pipe_buffer(self):
        code = """
from pathlib import Path
p = Path(STUDY_DIR) / "sample.bin"
p.write_bytes(bytes(range(256)) * 1024)
result = [len(p.read_bytes()), p.read_bytes()[-1]]
"""
        run = await scripts.execute({**SYNTHETIC, "code":code}, cache={}, clock=lambda:0)
        self.assertEqual((run["status"], run.get("value")), ("ok", [262144,255]), run)
        self.assertEqual((self.data_dir / "sample.bin").stat().st_size, 262144)

    async def test_observed_false_and_simulated_false_keep_their_meaning(self):
        (self.data_dir / "table.json").write_text('{"passed": false}')
        code = "import json\nwith open('table.json') as f: result = json.load(f)['passed']"
        run = await scripts.execute({**SYNTHETIC, "input":"files", "code":code}, cache={}, clock=lambda:0)
        self.assertIs(run["value"], False)
        self.assertEqual(run["files"][0]["access"], "read")
        simulated = await scripts.execute({**SYNTHETIC, "code":"result = False"}, cache={}, clock=lambda:0)
        self.assertIs(simulated["value"], False)
        self.assertNotIn("files", simulated)

    async def test_appending_does_not_supply_a_file_observation(self):
        path = self.data_dir / "sample.txt"
        path.write_text("first")
        code = "with open('sample.txt', 'a') as f: f.write('second')\nresult = True"
        run = await scripts.execute({**SYNTHETIC, "input":"files", "code":code}, cache={}, clock=lambda:0)
        self.assertEqual(run["status"], "unused_input")
        self.assertEqual([f["access"] for f in run["files"]], ["write"])
        self.assertEqual(path.read_text(), "firstsecond")

    async def test_file_modes_and_intervening_write(self):
        code = """
with open("counter.txt","x") as f:
    f.write("12")
left = open("counter.txt","r+")
with open("counter.txt","a+") as right:
    right.seek(0)
    right.write("3")
left.write("9")
try:
    left.close()
except BlockingIOError:
    result = int(open("counter.txt").read())
"""
        run = await scripts.execute({**SYNTHETIC, "code":code}, cache={}, clock=lambda:0)
        self.assertEqual((run["status"], run.get("value")), ("ok", 123), run)

    async def test_hidden_files_links_paths_and_cancelled_request(self):
        outside = self.home / "outside.txt"
        outside.write_text("private")
        (self.data_dir / "alias.txt").symlink_to(outside)
        os.link(outside, self.data_dir / "hard.txt")
        (self.data_dir / "chain.pem").write_text("certificate fixture")
        (self.data_dir / "allowed.txt").write_text("12")
        code = """
bad = ['alias.txt', 'hard.txt', '../outside.txt', '/work/worker.py', 'chain.pem', '.hidden.json']
blocked = 0
for name in bad:
    try:
        open(name, 'w').close()
    except PermissionError:
        blocked += 1
result = [blocked, len(list_files())]
"""
        run = await scripts.execute({**SYNTHETIC, "code":code}, cache={}, clock=lambda:0)
        self.assertEqual((run["status"], run.get("value")), ("ok", [6,1]), run)
        self.assertEqual(outside.read_text(), "private")
        code = "with open('new.txt','w') as f: f.write('data')\nresult = 1"
        calls = iter([True, True, False])
        run = await scripts.execute({**SYNTHETIC,"code":code}, cache={}, clock=lambda:0, still_current=lambda:next(calls))
        self.assertEqual(run["status"], "file_cancelled")
        self.assertFalse((self.data_dir / "new.txt").exists())

    async def test_cancellation_reaps_sandbox(self):
        code = "total = 0\nfor i in range(1000000000):\n    total += i\nresult = total"
        task = asyncio.create_task(scripts.execute({**SYNTHETIC, "code":code}, cache={}, clock=lambda:0))
        await asyncio.sleep(.15)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await asyncio.wait_for(task, 2)


class StudyScriptLifecycleTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temp = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.object(config, "DEV", False))
        for key in ("MEMORY", "MODULES", "STATE", "HOME"):
            self.enterContext(patch.object(config, key, Path(temp)/key))
        self.core = make_core()
        self.core.spawn = asyncio.create_task
        self.core.prefs.update(study_console=True, auto_quiet_from="00:00", auto_quiet_to="00:00")
        self.core.store = Store(Path(temp)/"study.db")
        self.addCleanup(self.core.store._db.close)
        self.core.study = self.service = study.Study(self.core)
        self.service.enable("медиана наблюдений")
        self.model = self.enterContext(patch.object(study.claude, "oneshot", new_callable=AsyncMock))
        self.enterContext(patch.object(scripts, "available", side_effect=lambda c: c.prefs["study_console"]))
        self.execute_script = scripts.execute
        self.runner = self.enterContext(patch.object(scripts, "execute", new_callable=AsyncMock))
        self.ok = {**SYNTHETIC, "status":"ok", "value":5, "version":1, "code_sha256":"digest"}

    async def plan(self, script=SYNTHETIC):
        self.model.return_value = {"data":{"question":"Как проверить медиану наблюдений на примере?",
                                           "criterion":"Получить численный результат.", "study_script":script}}
        await self.service.tick()
        return self.service.state()["pending"]

    async def next_step(self):
        self.service.check_at = 0
        await self.service.tick()

    async def test_normal_planner_and_result_control_with_checkpoint_recovery(self):
        p = await self.plan()
        self.assertIn("study_script", self.model.await_args.kwargs["json_schema"]["properties"])
        self.assertEqual(p["study_script"], SYNTHETIC)
        self.runner.return_value = self.ok
        with patch.object(self.service, "_finish", side_effect=RuntimeError("interrupted")):
            with self.assertRaisesRegex(RuntimeError, "interrupted"):
                await self.next_step()
        self.core.study = self.service = study.Study(self.core)
        await self.next_step()
        self.runner.assert_awaited_once()
        card, = self.core.store.study_cards()
        self.assertIn("синтетический", card["scope"])
        self.assertFalse(self.core.store.study_applicable([card["id"]]))
        output = await self.core._ctl({"op":"study_result", "id":p["id"]})
        self.assertEqual(output["result"]["script_run"], self.ok)

    @unittest.skipUnless(os.environ.get("HEATHER_TEST_STUDY_SANDBOX") == "1", "системная песочница")
    async def test_chat_file_reused_by_study_and_visible_in_control_result(self):
        config.HOME.mkdir(exist_ok=True)
        self.runner.side_effect = self.execute_script
        self.core.turn_source = "chat"
        self.core.turn_abort = False
        self.core.turn_practical_message = self.core.store.add_message("user", "Сохрани замер.")["id"]
        async with self.core.turn_lock:
            reply = await self.core.tool("chat", "calculate_in_sandbox", {
                "code": "with open('замер.txt', 'w') as f: f.write('17')\nresult = 17"})
        self.assertTrue(reply["ok"], reply)
        receipt, = reply["result"]["files"]
        self.assertEqual(receipt["access"], "write")
        after_chat = self.core.store.last_message("user")["ts"] + study.CHAT_PAUSE + 1
        self.service.clock = lambda: after_chat
        pending = await self.plan({"input":"files", "url":"", "code":"result = int(open('замер.txt').read()) + 1"})
        await self.next_step()
        response = await self.core._ctl({"op":"study_result", "id":pending["id"]})
        run = response["result"]["script_run"]
        self.assertEqual((run["value"], run["files"][0]["sha256"]), (18, receipt["sha256"]))
        self.assertEqual(run["files"][0]["access"], "read")

    async def test_local_file_input_has_distinct_provenance(self):
        await self.plan()
        self.runner.return_value = {**self.ok, "files":[{"access":"read", "name":"sample.json", "sha256":"abc"}]}
        await self.next_step()
        card, = self.core.store.study_cards()
        self.assertEqual(card["scope"], "локальные файлы Хизер")
        self.assertFalse(card["source"])
        self.assertEqual(card["script_run"]["files"][0]["name"], "sample.json")

    async def test_listing_records_only_inventory_as_local_evidence(self):
        await self.plan()
        self.runner.return_value = {**self.ok, "files":[{"access":"list", "count":2, "sha256":"abc"}]}
        await self.next_step()
        card, = self.core.store.study_cards()
        self.assertEqual(card["scope"], "перечень локальных файлов")
        self.assertIn("только состав папки", card["caveat"])

    async def test_planning_and_restoring_a_fileless_observation_never_runs_it(self):
        script = {**SYNTHETIC, "input":"files", "code":"# исходного наблюдения нет\nresult = False"}
        pending = await self.plan(script)
        self.assertNotIn("study_script", pending)
        state = self.service.state()
        state["pending"]["study_script"] = script  # queued by the previous version
        self.core.store.set(study.KEY, state)
        self.core.study = self.service = study.Study(self.core)
        await self.next_step()
        self.assertEqual(self.service.state()["pending"]["id"], pending["id"])
        self.assertNotIn("study_script", self.service.state()["pending"])
        self.runner.assert_not_awaited()
        self.assertEqual(self.model.await_count, 1)

    async def test_runtime_unused_input_resumes_same_question_without_code_repair(self):
        script = {**SYNTHETIC, "input":"files", "code":"if False: open('x.txt')\nresult = False"}
        pending = await self.plan(script)
        self.runner.return_value = {**script, "status":"unused_input", "version":5}
        await self.next_step()
        state = self.service.state()
        self.assertEqual(state["pending"]["id"], pending["id"])
        self.assertNotIn("study_script", state["pending"])
        self.assertEqual(state["pending"]["script_run"]["status"], "unused_input")
        self.assertEqual(self.model.await_count, 1)
        self.runner.assert_awaited_once()
        self.assertEqual(self.core.store.study_cards(), [])
        self.assertEqual(self.service.check_at, 0)

    async def test_repair_for_real_calculation_error_cannot_enqueue_a_simulation_as_file_data(self):
        script = {**SYNTHETIC, "input":"files", "code":"result = int(open('value.txt').read())"}
        pending = await self.plan(script)
        self.runner.return_value = {**script, "status":"calculation_error", "line":1}
        self.model.return_value = {"data":{"code":"import random\nresult = random.uniform(0, 1)"}}
        await self.next_step()
        self.assertEqual(self.service.state()["pending"]["id"], pending["id"])
        self.assertNotIn("study_script", self.service.state()["pending"])
        self.runner.assert_awaited_once()
        self.assertEqual(self.core.store.study_cards(), [])

    async def test_restore_does_not_launch_an_old_repair_after_missing_observation(self):
        script = {**SYNTHETIC, "input":"files", "code":"result = int(open('value.txt').read())"}
        pending = await self.plan(script)
        state = self.service.state()
        first = {**script, "code":"result = False", "status":"unused_input"}
        state["pending"]["script_first_error"] = first
        self.core.store.set(study.KEY, state)
        await self.next_step()
        restored = self.service.state()["pending"]
        self.assertEqual((restored["id"], restored["script_run"]), (pending["id"], first))
        self.assertNotIn("study_script", restored)
        self.runner.assert_not_awaited()

    async def test_failed_code_is_repaired_once_then_falls_back_on_same_question(self):
        p = await self.plan()
        self.model.return_value = {"data": {"code":"result = median([])"}}
        self.runner.return_value = {"status":"calculation_error", "line":1, **SYNTHETIC}
        await self.next_step()
        self.assertEqual(self.service.state()["pending"]["study_script"]["input"], "synthetic")
        await self.next_step()
        current = self.service.state()["pending"]
        self.assertEqual(current["id"], p["id"])
        self.assertNotIn("study_script", current)
        self.assertIn("script_first_error", current)
        self.assertEqual(self.model.await_count, 2)  # план и одна правка
        self.assertEqual(self.core.store.study_cards(), [])

    async def test_owner_changes_topic_while_result_is_outstanding(self):
        await self.plan()
        started = asyncio.Event()
        async def delayed(*args, **kwargs):
            started.set()
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                return self.ok
        self.runner.side_effect = delayed
        self.service.check_at = 0
        step = self.service.tick()
        await asyncio.wait_for(started.wait(), 1)
        self.service.set_autorun_direction("громкость речи")
        await asyncio.gather(step, return_exceptions=True)
        self.assertEqual(self.service.state()["direction"], "громкость речи")
        self.assertEqual(self.core.store.study_cards(), [])

    async def test_saved_old_rejection_is_retried_once_and_cancels_only_its_pending_job(self):
        p = await self.plan()
        state = self.service.state()
        old = {**SYNTHETIC, "status":"unsupported_syntax", "version":3, "line":1}
        job = "r-20261205-1000-1234"
        state["pending"].update(script_run=old, job_id=job)
        self.core.store.set(study.KEY, state)
        self.runner.return_value = self.ok
        with patch.object(self.service, "_cancel_parallel_research", new_callable=AsyncMock) as cancel:
            await self.next_step()
            await asyncio.sleep(0)
            cancel.assert_awaited_once_with(p["id"], job)
        self.runner.assert_awaited_once()
        self.assertEqual(self.core.store.study_card(p["id"])["script_run"]["status"],"ok")

    async def test_setting_checked_before_running_an_already_planned_script(self):
        await self.plan()
        self.core.prefs["study_console"] = False
        await self.next_step()
        self.runner.assert_not_awaited()
        self.assertNotIn("study_script", self.service.state()["pending"])

    async def test_chat_draft_is_idempotent_and_network_scoped_to_owner_message(self):
        self.core.turn_source = "chat"
        self.core.turn_abort = False
        self.core.turn_practical_message = self.core.store.add_message("user", f"Посчитай по {URL}")["id"]
        src = {"name":"table", "input":"csv", "url":URL}
        self.runner.return_value = {**self.ok, "resources":[src]}
        async def call(**args):
            return await self.core.tool("chat", "calculate_in_sandbox", args)
        async with self.core.turn_lock:
            part = "# строка\n"*400
            end = len(part.encode())
            for _ in range(2):
                response = await call(action="append", offset=0, code=part)
                self.assertEqual(response["result"]["bytes"], end)
            self.assertFalse((await call(action="append", offset=0, code="other"))["ok"])
            self.assertTrue((await call(action="append", offset=end, code=part))["ok"])
            self.assertFalse((await call(code="result=1", sources=[{**src, "url":"https://example.org/other"}]))["ok"])
            self.runner.assert_not_awaited()
            reply = await call(code="result=len(fetch('table'))", sources=[src])
            self.assertTrue(reply["ok"], reply)
            self.assertEqual(self.runner.await_args.args[0]["code"], part*2+"result=len(fetch('table'))")
            self.assertEqual(self.core.turn_script_draft, b"")

    async def test_lazy_source_changes_card_provenance_and_unseen_plan_source_falls_back(self):
        src = {"name":"rows", "input":"csv", "url":URL}
        script = {**SYNTHETIC, "code":"result=len(fetch('rows'))", "sources":[src]}
        pending = await self.plan(script)
        self.assertNotIn("study_script", pending)
        self.service.set_autorun_direction("медиана наблюдений по " + URL)
        pending = await self.plan(script)
        self.assertEqual(pending["study_script"], script)
        self.runner.return_value = {**self.ok, "resources":[src]}
        await self.next_step()
        card, = self.core.store.study_cards()
        self.assertEqual(card["source"], URL)
        self.assertIn("публичная", card["scope"])
