"""Картинки посреди текста: метка [img:путь|подпись] — разбор, белый список, опасные пути, озвучка."""

import os
import socket
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from heather import config, inline_img as ii
from heather.voice import speech_text
from heather.speech import SentenceChunker
from tests.fakecore import make_core

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
JPG = b"\xff\xd8\xff\xe0" + b"\x00" * 64
GIF = b"GIF89a" + b"\x00" * 64
WEBP = b"RIFF\x00\x00\x00\x00WEBPVP8 " + b"\x00" * 64


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.home = self.root / "heather"
        self.media = self.home / "media"
        self.gen = self.home / "tmp" / "gen"
        for d in (self.media / "2026-11", self.gen, self.home / "tmp" / "other", self.root / "outside"):
            d.mkdir(parents=True)
        self.p = [mock.patch.object(config, "HOME", self.home),
                  mock.patch.object(config, "MEDIA", self.media)]
        for x in self.p:
            x.start()

    def tearDown(self):
        for x in self.p:
            x.stop()
        self.tmp.cleanup()

    def put(self, path: Path, data: bytes = PNG) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return path


class ResolveTest(Base):
    def test_relative_paths_in_roots(self):
        a = self.put(self.media / "2026-11" / "a.png")
        b = self.put(self.gen / "20261116-120000-abcd.jpg", JPG)
        self.assertEqual(ii.resolve("media/2026-11/a.png"), (a.resolve(), "image/png"))
        self.assertEqual(ii.resolve("tmp/gen/20261116-120000-abcd.jpg"), (b.resolve(), "image/jpeg"))

    def test_absolute_inside_roots(self):
        a = self.put(self.gen / "x.webp", WEBP)
        self.assertEqual(ii.resolve(str(a)), (a.resolve(), "image/webp"))
        g = self.put(self.media / "y.gif", GIF)
        self.assertEqual(ii.resolve(str(g))[1], "image/gif")

    def test_rest_of_tmp_and_outside_refused(self):
        self.put(self.home / "tmp" / "other" / "a.png")
        self.put(self.home / "a.png")
        out = self.put(self.root / "outside" / "a.png")
        for ref in ("tmp/other/a.png", "a.png", str(out), "tmp/a.png"):
            self.assertIsNone(ii.resolve(ref), ref)

    def test_dangerous_refs(self):
        self.put(self.media / "a.png")
        for ref in ("../../.config/x.png", "media/../media/a.png", "/etc/passwd", "file:///etc/passwd",
                    "file:media/a.png", "http://evil.example/a.png", "https://x/a.png",
                    "~/.ssh/id_rsa", "media\\a.png", "media/a.png\x00.png", "", "   "):
            self.assertIsNone(ii.resolve(ref), ref)

    def test_symlinks(self):
        secret = self.put(self.root / "outside" / "secret.png")
        os.symlink(secret, self.media / "link-out.png")
        self.assertIsNone(ii.resolve("media/link-out.png"))
        inside = self.put(self.gen / "real.png")
        os.symlink(inside, self.media / "link-in.png")
        self.assertEqual(ii.resolve("media/link-in.png"), (inside.resolve(), "image/png"))
        os.symlink(self.root / "outside", self.media / "dir-out")
        self.assertIsNone(ii.resolve("media/dir-out/secret.png"))

    def test_types_checked_by_header(self):
        self.put(self.media / "fake.png", b"#!/bin/sh\necho hi\n")
        self.put(self.media / "jpg-as-png.png", JPG)
        self.put(self.media / "a.svg", b"<svg/>")
        self.put(self.media / "a.txt", PNG)
        self.put(self.media / "empty.png", b"")
        for ref in ("media/fake.png", "media/jpg-as-png.png", "media/a.svg", "media/a.txt",
                    "media/empty.png", "media/nope.png"):
            self.assertIsNone(ii.resolve(ref), ref)
        self.put(self.media / "UPPER.JPEG", JPG)
        self.assertIsNotNone(ii.resolve("media/UPPER.JPEG"))

    def test_size_limit(self):
        self.assertEqual(ii.MAX_BYTES, 20 * 1024 * 1024)  # включая верхнюю границу image-gen
        big = self.media / "big.png"
        with open(big, "wb") as f:
            f.write(PNG)
            f.truncate(ii.MAX_BYTES + 1)
        self.assertIsNone(ii.resolve("media/big.png"))
        with open(big, "r+b") as f:
            f.truncate(ii.MAX_BYTES)
        self.assertIsNotNone(ii.resolve("media/big.png"))

    def test_special_files(self):
        os.mkfifo(self.media / "pipe.png")
        self.assertIsNone(ii.resolve("media/pipe.png"))         # и не зависает на открытии
        s = socket.socket(socket.AF_UNIX)
        s.bind(str(self.media / "sock.png"))
        try:
            self.assertIsNone(ii.resolve("media/sock.png"))
        finally:
            s.close()
        (self.media / "dir.png").mkdir()
        self.assertIsNone(ii.resolve("media/dir.png"))


class PartsTest(Base):
    def test_no_marks(self):
        self.assertIsNone(ii.parts("просто текст [softly] и [ссылка](https://x)"))
        self.assertIsNone(ii.parts(""))

    def test_one_mark_with_and_without_caption(self):
        a = self.put(self.media / "2026-11" / "a.png")
        ps = ii.parts("Вот так.\n[img:media/2026-11/a.png|Утро у окна]\nА это потом.")
        self.assertEqual(ps, [{"text": "Вот так."},
                              {"img": {"path": str(a.resolve()), "mime": "image/png"}, "caption": "Утро у окна"},
                              {"text": "А это потом."}])
        ps = ii.parts("[img:media/2026-11/a.png]")
        self.assertEqual(ps, [{"img": {"path": str(a.resolve()), "mime": "image/png"}, "caption": ""}])

    def test_several_marks_inline_and_broken(self):
        self.put(self.media / "a.png")
        self.put(self.gen / "b.png")
        ps = ii.parts("Первый абзац.\n\n[img:media/a.png]\nсередина [img:tmp/gen/b.png|два] хвост\n"
                      "[img:/etc/passwd|ой]\n[img:media/нет.png]")
        kinds = [("text" if "text" in p else "img" if p["img"] else "none") for p in ps]
        self.assertEqual(kinds, ["text", "img", "text", "img", "text", "none", "none"])
        self.assertEqual(ps[2]["text"], "середина ")
        self.assertEqual(ps[3]["caption"], "два")
        self.assertEqual(ps[4]["text"], " хвост")
        self.assertEqual(ps[5], {"img": None, "caption": "ой"})      # пути в ответе нет
        self.assertNotIn("passwd", repr(ps))

    def test_marks_in_code_are_text(self):
        self.put(self.media / "a.png")
        src = "Пример:\n```\n[img:media/a.png]\n```\nи `[img:media/a.png]` в строке"
        self.assertIsNone(ii.parts(src))

    def test_case_and_limit(self):
        self.put(self.media / "a.png")
        self.assertEqual(len([p for p in ii.parts("[IMG:media/a.png]") if p.get("img")]), 1)
        many = "\n".join("[img:media/a.png]" for _ in range(ii.MAX_MARKS + 5))
        self.assertEqual(sum(1 for p in ii.parts(many) if "img" in p), ii.MAX_MARKS)

    def test_preview_for_bubble(self):
        self.assertEqual(ii.preview("Смотри\n[img:media/a.png|закат]\nвот"), "Смотри\n🖼 закат\nвот")
        self.assertEqual(ii.preview("[img:media/a.png]"), "🖼")


class SpeechTest(unittest.TestCase):
    def test_marks_are_not_spoken(self):
        long = "[img:media/2026-11/16_120000_очень-длинное-имя-файла-с-подробностями.png|Подпись к кадру]"
        t = speech_text(f"Вот как это выглядит.\n{long}\nКрасиво, правда?")
        self.assertNotIn("img", t)
        self.assertNotIn("Подпись", t)
        self.assertNotIn("png", t)
        self.assertIn("Вот как это выглядит.", t)
        self.assertIn("Красиво, правда?", t)
        self.assertEqual(speech_text("[img:tmp/gen/a.png]").strip(), "")
        self.assertEqual(speech_text("Смотри [img:tmp/gen/a.png|ой. Тут точка] сюда").split(), ["Смотри", "сюда"])

    def test_streaming_chunks_never_carry_a_mark(self):
        text = ("Сначала первое предложение, довольно длинное. [img:media/2026-11/a.png|Кадр. С точкой "
                "внутри! И ещё?] А потом второе предложение тоже длинное.\n[img:tmp/gen/b.png]\nКонец.")
        ch = SentenceChunker()
        chunks = []
        for i in range(1, len(text) + 1):          # по букве, как идёт ответ
            chunks += ch.feed(text[:i])
        chunks += ch.finish()
        spoken = " ".join(speech_text(c) for c in chunks)
        self.assertNotIn("img", spoken)
        self.assertNotIn("Кадр", spoken)
        self.assertIn("Конец.", spoken)

    def test_unfinished_mark_at_end(self):
        self.assertEqual(speech_text("Сейчас покажу. [img:media/2026").strip(), "Сейчас покажу.")


class UiMsgTest(Base):
    def test_ui_msg_adds_parts_and_hides_duplicate_attachment(self):
        a = self.put(self.media / "2026-11" / "a.png")
        other = self.put(self.media / "2026-11" / "b.png")
        core = make_core()
        msg = {"id": 5, "ts": 1.0, "role": "heather", "source": "chat", "reaction": 0,
               "text": "Вот.\n[img:media/2026-11/a.png|тут]\nДальше.",
               "attachments": [{"path": str(a), "name": "a.png", "mime": "image/png", "size": 72},
                               {"path": str(other), "name": "b.png", "mime": "image/png", "size": 72}]}
        d = core._ui_msg(msg)
        self.assertEqual(d["text"], msg["text"])                         # исходный текст цел
        self.assertEqual([p.get("caption") for p in d["parts"] if "img" in p], ["тут"])
        self.assertEqual([x["name"] for x in d["attachments"]], ["b.png"])
        self.assertEqual(len(msg["attachments"]), 2)                      # база не тронута

    def test_old_messages_unchanged(self):
        core = make_core()
        msg = {"id": 6, "ts": 1.0, "role": "heather", "source": "chat", "reaction": 0,
               "text": "Без меток", "attachments": [{"path": "/x/a.png", "name": "a.png"}]}
        d = core._ui_msg(msg)
        self.assertNotIn("parts", d)
        self.assertEqual(len(d["attachments"]), 1)

    def test_user_marks_are_not_rendered(self):
        self.put(self.media / "a.png")
        core = make_core()
        d = core._ui_msg({"id": 7, "ts": 1.0, "role": "user", "source": "chat", "reaction": 0,
                          "text": "[img:media/a.png]", "attachments": []})
        self.assertNotIn("parts", d)

    def test_send_file_answers_with_path(self):
        core = make_core()
        src = self.put(self.gen / "pic.png")
        core.turn_atts = []
        r = core._tool_send_file({"path": str(src)})
        self.assertTrue(r["ok"])
        self.assertRegex(r["result"], r"путь: media/\d{4}-\d{2}/.+_pic\.png")


class PublicationTest(Base):
    def test_before_tool_drafts_do_not_become_broken_cards(self):
        src = self.put(self.gen / "20261212-090609-abcd.png")
        text = ("Вступление.\n[img:tmp/gen/draft-1.jpg]\nПродолжение.\n"
                "[img:tmp/gen/draft-2.jpg]\n[img:tmp/gen/draft-3.jpg]\n"
                f"Готово!\n[img:{src}|Утро]\nФинал.")
        core = make_core()
        answer, atts = ii.prepare(text)
        self.assertNotIn("draft", answer)
        self.assertNotIn("tmp/gen", answer)
        self.assertEqual(len(atts), 1)
        saved = Path(atts[0]["path"])
        self.assertTrue(saved.is_relative_to(self.media))
        self.assertEqual(saved.read_bytes(), src.read_bytes())
        self.assertEqual(saved.stat().st_mode & 0o777, 0o600)
        src.unlink()
        msg = core._publish_heather(answer, atts, source="chat")
        self.assertEqual(ii.prepare(answer, atts), (answer, atts))
        for payload in (core.ui.pushed[-1]["message"], core._ui_msg(msg)):
            self.assertEqual(payload["attachments"], [])
            self.assertEqual(payload["parts"], [
                {"text": "Вступление.\n\nПродолжение.\n\nГотово!"},
                {"img": {"path": str(saved), "mime": "image/png"}, "caption": "Утро"},
                {"text": "Финал."}])
        saved.unlink()
        old = core._ui_msg(msg)
        self.assertIsNone(old["parts"][1]["img"])
        self.assertEqual(old["attachments"], [])

    def test_archive_links_leave_text_memory_and_real_losses_alone(self):
        saved = self.put(self.media / "archive" / "saved.png")
        raw = ("Первая.\n[img:tmp/gen/draft.jpg]\nВторая.\n[img:tmp/gen/old.png|Готово]"
               "\n[img:tmp/gen/lost.png]\n`[img:tmp/gen/draft.jpg]`")
        att = dict(path=str(saved), inline_only=True, inline_ref="tmp/gen/old.png",
                   inline_drafts=["tmp/gen/draft.jpg"])
        core = make_core()
        msg = core.store.add_message("heather", raw, [att])
        shown = core._ui_msg(msg)
        self.assertEqual(msg["text"], raw)
        self.assertEqual(shown["attachments"], [])
        self.assertIn("`[img:tmp/gen/draft.jpg]`", shown["text"])
        self.assertEqual([p["img"] for p in shown["parts"] if "img" in p],
                         [dict(path=str(saved), mime="image/png"), None])
        self.assertEqual(ii.linked_text(raw, [dict(att, path="/etc/passwd")]), raw)

    def test_missing_images_never_pull_in_a_nearby_file(self):
        self.put(self.gen / "new.png")
        answer, atts = ii.prepare("[img:tmp/gen/no.png]\n[img:tmp/gen/not.png]")
        self.assertEqual((answer, atts), ("Не удалось прикрепить картинку.", []))
        self.assertEqual(list(self.media.rglob("*.png")), [])

    def test_preserve_code_and_do_not_expose_rejected_paths(self):
        code = "Пример `[img:tmp/gen/a.png]`\n```\n[img:tmp/gen/b.jpg]\n```"
        self.assertEqual(ii.prepare(code), (code, []))
        outside = self.put(self.root / "outside" / "secret.png")
        (self.gen / "a.png").symlink_to(outside)
        answer, atts = ii.prepare(f"{code}\n[img:{outside}]\n[img:tmp/gen/a.png]")
        self.assertEqual(answer, code + "\n\nНе удалось прикрепить картинку.")
        self.assertFalse(atts)
        (self.gen / "a.png").unlink()
        self.gen.rmdir()
        self.gen.symlink_to(outside.parent, target_is_directory=True)
        self.assertIsNone(ii.resolve("tmp/gen/secret.png"))

    def test_only_one_copy_for_repeated_refs_and_send_file(self):
        core = make_core(turn_atts=[])
        src = self.put(self.gen / "a.png")
        self.assertTrue(core._tool_send_file({"path": str(src)})["ok"])
        text, atts = ii.prepare(f"[img:{src}|один]\n[img:tmp/gen/a.png|два]", core.turn_atts)
        self.assertEqual(len(atts), 1)
        self.assertNotIn("_inline_source", atts[0])
        self.assertEqual(list(self.media.rglob("*.png")), [Path(atts[0]["path"])])
        src.unlink()
        self.assertEqual([p["caption"] for p in ii.parts(text)], ["один", "два"])
        self.assertEqual(ii.paths(text), {atts[0]["path"]})

    def test_send_file_outside_turn_validates_caption_too(self):
        core = make_core()
        src = self.put(self.gen / "pic.png")
        self.assertTrue(core._tool_send_file({"path": str(src), "caption":
            "[img:tmp/gen/nope.png]\n[img:tmp/gen/pic.png]"})["ok"])
        msg = core.store.last_message("heather")
        self.assertNotIn("tmp/gen", msg["text"])
        self.assertEqual(core._ui_msg(msg)["attachments"], [])
        self.assertEqual(ii.paths(msg["text"]), {msg["attachments"][0]["path"]})

    def test_limits_and_spaces_in_filename(self):
        src = self.put(self.gen / "два  слова.png")
        answer, atts = ii.prepare((f"[img:{src}]\n" * (ii.MAX_MARKS + 3)))
        self.assertEqual(answer.count("[img:"), ii.MAX_MARKS)
        self.assertEqual(len(atts), 1)
        ui = make_core()._ui_msg(dict(role="heather", text=answer, attachments=atts))
        self.assertTrue(all(p["img"] for p in ui["parts"]))

    def test_failed_copy_does_not_lose_valid_image(self):
        src = self.put(self.gen / "frame.png")
        with mock.patch.object(ii.media, "copy_private", side_effect=OSError("disk full")):
            text, atts = ii.prepare("Смотри\n[img:tmp/gen/frame.png]")
        self.assertEqual(ii.paths(text), {str(src)})
        self.assertFalse(atts)


class TurnTest(Base, unittest.IsolatedAsyncioTestCase):
    async def series_reply(self, requested, received, tagged=None):
        from tests.test_service_reply import fake_chat, text_block, tool_block, RESULT

        tags = []
        for i in range(received):
            path = self.put(self.gen / f"20261226-090000-{i:04x}.png")
            tags.append(f"[img:tmp/gen/{path.name}]")
        tool = "mcp__mod_image_gen__generate_images"
        args = {"images": [{"prompt": f"Вид {i}"} for i in range(requested)]}
        blocks = [{"type": "assistant", "message": {"content": [
            {"type": "tool_use", "id": "draw", "name": tool, "input": args}]}},
            {"type": "user", "message": {"content": [
                {"type": "tool_result", "tool_use_id": "draw", "is_error": False,
                 "content": [{"type": "text", "text": ("\n" + "я" * 350).join(tags)}]}]}}]
        answer = "Серия готова!\n" + "\n".join(tags[:tagged])
        core = make_core()
        core._ensure_chat = mock.AsyncMock(return_value=fake_chat(tool_block(tool) + blocks + text_block(answer) + RESULT))
        await core.user_message(f"Нарисуй {requested} фото", [])
        reply = core.store.last_message("heather")
        self.assertEqual(len(reply["attachments"]), received)
        self.assertEqual(sum("img" in part for part in core._ui_msg(reply)["parts"]), received)
        return reply["text"]

    async def test_missing_marks_from_complete_tool_result(self):
        answer = await self.series_reply(3, 3, tagged=1)
        self.assertEqual(answer.count("[img:"), 3)

    async def test_no_marks_in_final_answer(self):
        answer = await self.series_reply(3, 3, tagged=0)
        self.assertEqual(answer.count("[img:"), 3)

    async def test_unavailable_series_file_and_existing_caption(self):
        a, b = "20261226-100000-aabb.png", "20261226-100000-ccdd.png"
        self.put(self.gen / a)
        text, atts = ii.prepare(f"Серия готова!\n[img:tmp/gen/{a}|Рассвет]", series=[a, b])
        self.assertNotIn("Серия готова!", text)
        self.assertIn("удалось показать 1", text)
        self.assertIn("|Рассвет]", text)
        self.assertEqual(len(atts), 1)

    async def test_full_eight_frame_series_survives_publication(self):
        text = await self.series_reply(8, 8)
        self.assertIn("Серия готова!", text)

    async def test_partial_series_preserves_images_and_corrects_finish_claim(self):
        text = await self.series_reply(5, 2)
        self.assertNotIn("Серия готова!", text)
        self.assertIn("2 из 5", text)

    async def test_only_confirmed_images_of_this_reply_can_fix_a_directory_typo(self):
        from tests.test_service_reply import fake_chat, text_block, tool_block, RESULT

        name = "20261212-093412-a512.png"
        src = self.put(self.gen / name)
        alias = f"[img:/other/typo/heather/tmp/gen/{name}|На месте]"
        tool = "mcp__mod_image_gen__generate_images"

        def stream(name_of_tool=tool, error=False):
            blocks = [{"type": "assistant", "message": {"content": [
                {"type": "tool_use", "id": "draw", "name": name_of_tool, "input": {}}]}},
                {"type": "user", "message": {"content": [
                    {"type": "tool_result", "tool_use_id": "draw", "is_error": error,
                     "content": [{"type": "text", "text": "а" * 350 + f"[img:tmp/gen/{name}]"}]}]}}]
            return fake_chat(tool_block(name_of_tool) + blocks + text_block(alias) + RESULT)

        core = make_core()
        for chat in (stream("WebSearch"), stream(error=True), stream(), fake_chat(text_block(alias) + RESULT)):
            core._ensure_chat = mock.AsyncMock(return_value=chat)
            await core.user_message("Покажи ещё", [])
        replies = [m for m in core.store.msgs if m["role"] == "heather"]
        self.assertEqual([len(m["attachments"]) for m in replies], [0, 0, 1, 0])
        self.assertEqual(ii.parts(replies[2]["text"])[0]["caption"], "На месте")
        for ref in ("../heather/tmp/gen/" + name, "https://e/heather/tmp/gen/" + name,
                    "file:///heather/tmp/gen/" + name, "/other/heather/tmp/gen/another.png"):
            tag = f"[img:{ref}]"
            self.assertEqual(ii.correct_paths(tag, {src.name}), tag)

    async def test_history_and_phone_fetch_after_temp_cleanup(self):
        from tests.test_phone_core import FakeClient, FakePhone
        core = make_core(phone=FakePhone())
        src = self.put(self.gen / "received.png")
        draft = "Сначала.\n[img:tmp/gen/draft.png]\nДальше."
        final = "[img:tmp/gen/received.png|Кадр]"

        class Chat:
            session_id = "test"

            async def turn(self, _):
                yield {"kind": "delta", "text": draft}
                yield {"kind": "tool", "name": "mcp__mod_image_gen__generate_image"}
                yield {"kind": "text", "text": draft + "\n\n" + final, "final": final}

        core._ensure_chat = mock.AsyncMock(return_value=Chat())
        await core.user_message("Покажи картинку", [])
        msg = core.store.last_message("heather")
        self.assertNotIn("draft", msg["text"])
        src.unlink()
        client = FakeClient("test")
        await core._phone_cmd(client, {"cmd": "load_older", "before": msg["id"] + 1})
        payload = client.sent[-1]["messages"][-1]
        self.assertEqual(payload["attachments"], [])
        path = payload["parts"][-1]["img"]["path"]
        self.assertEqual(path, msg["attachments"][0]["path"])
        await core._phone_cmd(client, {"cmd": "fetch", "path": path, "rid": 7})
        self.assertEqual(core.phone.files, [(7, Path(path))])


if __name__ == "__main__":
    unittest.main()
