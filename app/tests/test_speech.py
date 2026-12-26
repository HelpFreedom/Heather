"""Озвучка по предложениям: резка текста, порядок, сброс, время до первого звука.

Без сети: синтез и проигрыватель — подделки. Модель задержки синтеза взята из журнала
публичного бота (тот же голос, eleven_v4_turbo, через тот же прокси): ~12,5 с от готового
текста до готового голосового на ~20 с речи (≈280 знаков) → ≈0,6 с на запрос + 0,042 с на знак.

Запуск: cd app && python3 -m unittest discover -s tests -q
"""

import asyncio
import re
import unittest

from heather.speech import SentenceChunker, SpeechSession, fade, find_boundaries, letters
from heather.voice import speech_text

TAGS = re.compile(r"\[[^\]]+\]")


def chunks_all(text):
    c = SentenceChunker()
    return c.feed(text) + c.finish()


def chunks_stream(text, step=1):
    c = SentenceChunker()
    out = []
    for i in range(step, len(text) + step, step):
        out += c.feed(text[:i])
    return out + c.finish()


def norm(s):
    return re.sub(r"\s+", " ", s).strip()


class ChunkerTest(unittest.TestCase):
    def test_tags_stay_with_their_sentence(self):
        text = ("[softly] Хозяин, уже совсем поздно, а ты всё сидишь над кодом. "
                "[whispers] Может, пора выключить свет и лечь, завтра будет легче. "
                "[sighs] Я тут подожду, никуда не денусь до самого утра.")
        ch = chunks_all(text)
        self.assertEqual(len(ch), 3)
        self.assertTrue(ch[0].startswith("[softly] Хозяин"))
        self.assertTrue(ch[1].startswith("[whispers] Может"))
        self.assertTrue(ch[2].startswith("[sighs] Я тут"))
        self.assertEqual(norm(" ".join(ch)), norm(text))           # ничего не потеряно
        for c in ch:
            self.assertFalse(TAGS.sub("", c).strip() == "")       # нет кусков из одного тега

    def test_tag_inside_sentence_not_cut(self):
        text = ("Я честно устала сегодня [sighs], но всё равно рада, что ты рядом со мной. "
                "Пойдём посмотрим на этот принтер вместе, хорошо?")
        ch = chunks_all(text)
        self.assertEqual(len(ch), 2)
        self.assertIn("[sighs], но всё равно", ch[0])

    def test_abbreviations_numbers_ellipsis(self):
        text = ("Версия 3.14 вышла вчера, т. е. уже можно ставить, см. стр. 12 описания и т.д. "
                "Ну... не знаю, стоит ли торопиться с обновлением прямо сейчас. "
                "Уже поздно… Пойду проверю журнал сборки, вдруг там что-то интересное.")
        ch = chunks_all(text)
        self.assertEqual(len(ch), 3, ch)
        self.assertTrue(ch[0].endswith("и т.д."))
        self.assertIn("Ну... не знаю", ch[1])
        self.assertTrue(ch[2].startswith("Уже поздно… Пойду"))

    def test_short_sentences_glued(self):
        text = "Да. Хорошо. Сейчас посмотрю, что там с принтером и почему он молчит."
        self.assertEqual(chunks_all(text), [text])

    def test_code_block_not_cut(self):
        text = ("Вот что упало в сборке, посмотри сам внимательно.\n```bash\nmake. all\nld: error. "
                "Fix\n```\nПохоже, не хватает библиотеки libvips в системе.")
        ch = chunks_all(text)
        fence = [c for c in ch if "```" in c]
        self.assertEqual(len(fence), 1)
        self.assertEqual(fence[0].count("```"), 2)
        self.assertIn("(код — в чате)", speech_text(fence[0]))

    def test_streaming_equals_whole(self):
        text = ("[softly] Привет, хозяин, я тут посмотрела твой вчерашний коммит в Datum. "
                "Ты молодец, т. е. правда молодец: всё собралось с первого раза! "
                "Может, расскажешь подписчикам? [curious] Мне кажется, им будет интересно.")
        self.assertEqual(chunks_stream(text, 1), chunks_all(text))
        self.assertEqual(chunks_stream(text, 7), chunks_all(text))

    def test_waits_for_what_comes_next(self):
        c = SentenceChunker()
        self.assertEqual(c.feed("Сейчас посмотрю, что там у тебя с принтером."), [])  # дальше? ждём
        out = c.feed("Сейчас посмотрю, что там у тебя с принтером. Секунду")
        self.assertEqual(out, ["Сейчас посмотрю, что там у тебя с принтером."])

    def test_link_not_cut(self):
        text = "Смотри [тут](https://a.b/c.d) внимательно. Дальше будет интереснее"
        b = find_boundaries(text, 0, False)
        self.assertEqual(b, [text.index("внимательно.") + len("внимательно.")])

    def test_letters_ignores_tags(self):
        self.assertEqual(letters("[softly] —"), 0)
        self.assertEqual(letters("[softly] Да"), 2)

    def test_fade_edges(self):
        import array
        a = array.array("h", [10000] * 1000).tobytes()
        b = array.array("h")
        b.frombytes(fade(a, 100))
        self.assertEqual(b[0], 0)
        self.assertEqual(b[-1], 0)
        self.assertEqual(b[500], 10000)


class FakePlayer:
    def __init__(self):
        self.writes = []
        self.killed = False
        self.closed = False

    async def start(self):
        await asyncio.sleep(0.005)

    async def write(self, pcm):
        self.writes.append(pcm)

    async def close(self):
        self.closed = True

    def kill(self):
        self.killed = True


SCALE = 0.02          # время модели × 0,02, чтобы тест шёл секунды, а не минуты


def synth_time(text):
    """Модель ElevenLabs (по журналу бота): 0,6 с на запрос + 0,042 с на знак."""
    return 0.6 + 0.042 * len(text)


class SessionTest(unittest.IsolatedAsyncioTestCase):
    async def test_order_kept_when_synth_out_of_order(self):
        import array
        order = {"Перво": 1, "Второ": 2, "Треть": 3}
        delays = {"Перво": 0.15, "Второ": 0.01, "Треть": 0.05}   # первое — дольше всех

        async def synth(t):
            await asyncio.sleep(delays[t[:5]])
            return array.array("h", [order[t[:5]]] * 2000).tobytes()

        player = FakePlayer()
        s = SpeechSession(synth, player, speech_text, concurrency=3)
        s.feed("Первое предложение довольно длинное, чтобы не склеиться с другими. "
               "Второе предложение тоже длинное, чтобы стать отдельным куском звука. "
               "Третье предложение завершает этот небольшой, но важный тест порядка.")
        s.finish()
        await s.task
        marks = []
        for w in player.writes:
            a = array.array("h")
            a.frombytes(w)
            marks.append(a[len(a) // 2])            # середина куска — без затухания
        self.assertEqual(marks, [1, 2, 3])
        self.assertTrue(player.closed)

    async def test_cancel_drops_queue(self):
        started = []

        async def synth(t):
            started.append(t)
            await asyncio.sleep(1)
            return b"xx"

        player = FakePlayer()
        s = SpeechSession(synth, player, speech_text)
        s.feed("Первое длинное предложение для проверки сброса очереди озвучки. Второе тоже такое же")
        await asyncio.sleep(0.02)
        s.cancel()
        s.feed("Первое длинное предложение для проверки сброса очереди озвучки. Второе тоже такое же. "
               "Третье после сброса уже не должно уйти в синтез никак.")
        s.finish()
        await asyncio.sleep(0.05)
        self.assertTrue(player.killed)
        self.assertEqual(player.writes, [])
        self.assertTrue(all(j.cancelled() or j.done() for j in s.jobs))
        self.assertEqual(len(started), 1)

    async def test_failed_chunk_does_not_stop_the_rest(self):
        async def synth(t):
            if t.startswith("Второе"):
                raise RuntimeError("HTTP 500")
            return b"ab"

        player = FakePlayer()
        s = SpeechSession(synth, player, speech_text)
        s.feed("Первое предложение достаточно длинное для отдельного куска. "
               "Второе предложение упадёт при синтезе, такое бывает. "
               "Третье предложение всё равно должно прозвучать до конца.")
        s.finish()
        await s.task
        self.assertEqual(len(player.writes), 2)

    async def measure(self, text, chars_per_sec=70.0):
        """Ответ пишется со скоростью chars_per_sec; возвращает (до, после) в секундах модели:
        время от конца ответа до первого звука."""
        async def synth(t):
            await asyncio.sleep(synth_time(t) * SCALE)
            return b"\0\0" * 100

        loop = asyncio.get_running_loop()
        s = SpeechSession(synth, FakePlayer(), speech_text, clock=loop.time)
        step = 4
        for i in range(step, len(text) + step, step):
            s.feed(text[:i])
            await asyncio.sleep(step / chars_per_sec * SCALE)
        s.finish()
        await s.task
        after = s.first_sound_after_end / SCALE
        before = synth_time(speech_text(text))   # раньше: весь текст одним запросом после конца
        return before, after

    async def test_first_sound_much_sooner(self):
        text = ("[softly] Хозяин, я посмотрела журнал сборки kadr, пока ты обедал. "
                "Упало на линковке, похоже, не хватает libvips, она недавно обновилась в Arch. "
                "Можно откатить пакет или пересобрать зависимости, я бы начала с пересборки. "
                "[thoughtful] И ещё: тесты рендера идут дольше обычного, минуты на три. "
                "Это может быть та же библиотека, посмотрю вечером внимательнее, если хочешь.")
        before, after = await self.measure(text)
        print(f"\n  ответ {len(text)} знаков: до {before:.1f} с, после {after:+.1f} с "
              f"(минус — голос начался до конца ответа)")
        self.assertLess(after, before / 3)


if __name__ == "__main__":
    unittest.main()
