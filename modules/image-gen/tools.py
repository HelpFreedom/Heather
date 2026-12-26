"""Инструменты image-gen для Хизер — MCP-сервер по stdio (JSON-RPC 2.0, строка = сообщение).

  generate_image(prompt, aspect="1:1", model=None, seed=None) — нарисовать одну картинку, вернуть
                       путь к ней и к её описанию (.json рядом);
  generate_images(images=[{prompt, aspect, model, seed}, …]) — несколько картинок одним вызовом:
                       рисуются одновременно, ответ по порядку;
  image_gen_models()  — модели изображений polza.ai с ценами (бесплатный запрос списка);
  image_gen_status(task_id=None) — сводка или получение готового кадра без нового заказа.

При запуске сервер чистит tmp/gen от картинок старше keep_days (config.json, 14 дней).
"""

from __future__ import annotations

import hashlib
import json
import os
import socket
import sys
import threading
import time

import imagegen

PROTOCOL = "2025-06-18"
PURPOSE = {"type": "string", "maxLength": 300, "description":
           "Конкретная связь с текущей задачей. Для своей инициативы укажи, зачем нужен этот кадр сейчас."}
PORTRAIT = {"type": "boolean", "description": "Для своего портрета укажи true. Сохрани Subject из эталона."}
EXPERIMENT = {"type": "string", "minLength": 12, "maxLength": 300, "description":
              "Только для осознанной смены образа. Что меняешь и зачем. Не отменяет точечную правку хозяина."}
SCENE = {"type": "string", "maxLength": 1200, "description":
         "Общие признаки связанных кадров — внешность, одежда, окружение, свет и стиль. "
         "Эта строка войдёт в каждое описание. Для продолжения повтори её дословно, кроме запрошенных изменений."}
_IMAGE_PROPS = {
    "prompt": {"type": "string", "description": "Описание картинки"},
    "aspect": {"type": "string", "enum": list(imagegen.ASPECTS), "default": "1:1",
               "description": "Соотношение сторон: 1:1 квадрат, 16:9 и 3:2 широкие, "
                              "9:16 и 2:3 высокие, 4:3 и 3:4"},
    "model": {"type": "string",
              "description": "Необязательно: id модели из image_gen_models, например "
                             "x-ai/grok-imagine-image. Не указывай — будет модель по умолчанию."},
    "seed": {"type": "integer", "minimum": 0, "maximum": imagegen.SEED_MAX,
             "description": "Необязательно: зерно генерации. С тем же описанием, моделью и seed "
                            "картинка повторяется, а мелкая правка описания меняет её меньше. "
                            "Только для моделей, которые принимают seed (они перечислены в "
                            "image_gen_models; сейчас qwen/image-2.1, bytedance/seedream-4, "
                            "yandex/yandex-art). С другой моделью вызов отклоняется без оплаты."},
}

TOOLS = [
    {
        "name": "generate_image",
        "description": (
            "Нарисовать ОДНУ картинку по описанию через polza.ai и сохранить в твою папку tmp/gen/. "
            "Один результат, включая коллаж или правку одного файла. По своей инициативе укажи повод в purpose. "
            "При заказе по одной выполняй шаги по очереди. Для серии независимых вариантов "
            "сразу вызывай generate_images. "
            "Возвращает путь к картинке и путь к её описанию (.json рядом: полный промт, модель, "
            "соотношение сторон, разрешение, seed, списанная цена, время); показать хозяину — "
            "скопируй готовую метку из результата или используй send_file с путём картинки. "
            "До готовности не вставляй метку. По описанию можно поправить удачную картинку. "
            "Для твоих образов, набросков, настроения, животных, кино, роботов. Описание лучше "
            "подробное, можно по-русски или по-английски, до 4000 символов (у некоторых моделей меньше). "
            "Без model рисует модель по умолчанию из config.json модуля (GPT Image 2.5 Flare, 1K). "
            "model — id другой модели изображений polza.ai, только из списка image_gen_models; там же "
            "её цена и какие соотношения сторон она умеет. "
            "Каждая картинка стоит хозяину денег; лимиты в час и в сутки задаёт хозяин в config.json "
            "(сколько осталось — image_gen_status), рисуй, когда есть повод. При тайм-ауте запроси image_gen_status(task_id), без повторной оплаты. "
            "Отказ модерации и ошибки модели инструмент показывает как есть и сам не повторяет; "
            "ты тоже не повторяй тот же запрос сразу."),
        "inputSchema": {"type": "object", "properties": dict(
            _IMAGE_PROPS, purpose=PURPOSE, scene=SCENE, portrait=PORTRAIT, experiment=EXPERIMENT), "required": ["prompt"]},
    },
    {
        "name": "generate_images",
        "description": (
            "Заказанные отдельные картинки, в том числе разные ракурсы, позы или образы, параллельно. "
            "Следуй числу из текущей просьбы. Если оно свободное, выбери размер серии сама. "
            "Зависимые шаги и просьбы по одному выполняй последовательно. "
            "У каждого кадра свои prompt, "
            f"aspect, model и seed — те же правила, что у generate_image. До {imagegen.MAX_BATCH} "
            "картинок за вызов; каждая стоит хозяину денег и идёт в те же лимиты. Ответ — по "
            "порядку списка. Копируй метки только готовых кадров из ответа. Для каждого придёт "
            "путь к картинке и описанию либо причина отказа именно "
            "для неё (остальные при этом рисуются). Неудавшиеся инструмент не повторяет; тот же "
            "запрос сразу не повторяй и ты. Долгие задачи проверяй через image_gen_status(task_id)."),
        "inputSchema": {"type": "object", "properties": {
            "purpose": PURPOSE, "scene": SCENE, "portrait": PORTRAIT, "experiment": EXPERIMENT,
            "images": {"type": "array", "minItems": 1, "maxItems": imagegen.MAX_BATCH,
                       "description": "Картинки, каждая со своим описанием",
                       "items": {"type": "object", "properties": dict(_IMAGE_PROPS),
                                 "required": ["prompt"]}}},
            "required": ["images"]},
    },
    {
        "name": "image_gen_models",
        "description": (
            "Список моделей изображений, доступных через polza.ai, с ценой одной картинки (если API её "
            "отдаёт), соотношениями сторон и пометкой, какая модель стоит по умолчанию. Только запрос "
            "списка: ничего не рисует, денег не тратит, ключ не нужен."),
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "image_gen_status",
        "description": (
            "Сколько картинок уже нарисовано за последний час и сутки и какие лимиты, на месте ли "
            "ключ polza.ai (сам ключ не читается и не показывается), где лежат картинки. "
            "С task_id проверяет и забирает уже заказанный кадр после тайм-аута. Повторной оплаты нет."),
        "inputSchema": {"type": "object", "properties": {"task_id": {"type": "string"}}},
    },
]


def _text(s: str, error: bool = False) -> dict:
    return {"content": [{"type": "text", "text": s}], "isError": error}


class Server:
    def __init__(self, gen: imagegen.Generator | None = None, monotonic=time.monotonic, *, delivery=False):
        self.delivery = delivery
        self.gen = gen or imagegen.Generator()
        self.monotonic = monotonic

    @staticmethod
    def _control(**data):
        with socket.socket(socket.AF_UNIX) as sock:
            sock.settimeout(4)
            sock.connect(os.environ["HEATHER_SOCKET"])
            sock.sendall((json.dumps({"op": "drawing", **data}) + "\n").encode())
            with sock.makefile("rb") as inp:
                return json.loads(inp.readline(4096))

    def _draw(self, name, args):
        single = name == "generate_image"
        images = [args] if single else args.get("images")
        if isinstance(images, str):
            try:
                images = json.loads(images)
            except ValueError:
                return _text("Нужен список кадров.", True)
        if not isinstance(images, list) or not images or not all(isinstance(i, dict) for i in images):
            return _text("Нужен список кадров.", True)
        scene = args.get("scene", "")
        if not isinstance(scene, str) or len(scene) > 1200:
            return _text("Общие признаки сцены должны занимать до 1200 символов.", True)
        if scene.strip():
            if any(not isinstance(item.get("prompt"), str) or not item["prompt"].strip() for item in images):
                return _text("Для каждого кадра опиши действие в prompt.", True)
            images = [dict(item, prompt=scene.strip() + "\n" + item["prompt"]) for item in images]
            if single:
                args = images[0]
        token = None
        if os.environ.get("HEATHER_MODULE") == "image-gen" and os.environ.get("HEATHER_SOCKET"):
            hashes = [hashlib.sha256(json.dumps([item.get("prompt"), item.get("aspect", "1:1"),
                      item.get("model"), item.get("seed")], sort_keys=True).encode()).hexdigest() for item in images]
            try:
                result = self._control(frames=hashes, purpose=str(args.get("purpose", ""))[:300])
                if not result.get("ok"):
                    return _text(result.get("result") or "Поручение изменилось.", True)
                token = result["token"]
            except (ValueError, OSError, KeyError):
                return _text("Не удалось сверить задание. Платный запрос не отправлен.", True)
        def accepted(job):
            # Номер уже на диске. Демон сможет продолжить проверку даже при обрыве до тайм-аута.
            try:
                self._control(accepted=job, token=token)
            except (OSError, ValueError):
                pass  # при возврате из run повторим регистрацию ожидающих задач

        charges = []
        try:
            if single:
                charges.append(imagegen.Charge(on_accept=accepted if token else None))
                ok, text = self.gen.run(args.get("prompt"), args.get("aspect", "1:1"), args.get("model"),
                                        args.get("seed"), charge=charges[0])
            else:
                options = {"on_accept": accepted} if token else {}
                ok, text = self.gen.run_many(images, charges=charges, **options)
            return _text(text, not ok)
        finally:
            if token:
                try:
                    self._control(release=token, unused=[i for i, row in enumerate(charges) if not row.submitted],
                                  waiting=[row.waiting for row in charges if row.waiting],
                                  payments=[{"id": row.accepted_id, "cost": format(row.rubles, "f")
                                             if row.rubles is not None else None}
                                            for row in charges if row.submitted])
                except (OSError, ValueError):
                    pass

    def call(self, name, args: dict) -> dict:
        if self.delivery:
            if name != "image_gen_status":
                return _text("В режиме доставки доступна только проверка номера.", True)
            ok, answer, info = self.gen.recover(args.get("task_id"), background=True,
                                                acknowledge=args.get("ack") is True)
            return {**_text(answer, not ok), "structuredContent": info}
        if name in ("generate_image", "generate_images"):
            return self._draw(name, args)
        if name == "image_gen_models":
            ok, text = self.gen.models_text()
            return _text(text, not ok)
        if name == "image_gen_status":
            try:
                if "task_id" in args:
                    job = args["task_id"]
                    managed = os.environ.get("HEATHER_MODULE") == "image-gen" and os.environ.get("HEATHER_SOCKET")
                    pending = managed and self.gen.waiting(job)
                    if pending and self._control(delivery_status=job).get("managed") is True:
                        return _text("Программа проверяет задачу в фоне и пришлёт готовый кадр отдельно. "
                                     "Ожидай доставки, не повторяй заказ.")
                    ok, answer = self.gen.resume(job)
                    if pending and not self.gen.waiting(job):
                        try:
                            self._control(resolved=job)
                        except (OSError, ValueError):
                            pass
                    return _text(answer, not ok)
                return _text(self.gen.status())
            except Exception as e:  # noqa: BLE001
                return _text(f"не получилось собрать сводку: {type(e).__name__}", True)
        return _text(f"нет инструмента {str(name)[:40]}", True)

    def handle(self, req: dict):
        method = req.get("method")
        params = req.get("params") or {}
        if not isinstance(params, dict):
            params = {}
        if method == "initialize":
            return {"protocolVersion": params.get("protocolVersion") or PROTOCOL,
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": {"name": "image-gen", "version": imagegen.VERSION}}
        if method == "tools/list":
            return {"tools": TOOLS}
        if method == "ping":
            return {}
        if method == "tools/call":
            args = params.get("arguments") or {}
            if not isinstance(args, dict):
                args = {}
            return self.call(str(params.get("name", "")), args)
        raise KeyError(method)

    def respond(self, line: str) -> str | None:
        """Одна входная строка → одна строка ответа (или None для уведомлений и мусора)."""
        line = line.strip()
        if not line:
            return None
        try:
            req = json.loads(line)
        except ValueError:
            return json.dumps({"jsonrpc": "2.0", "id": None,
                               "error": {"code": -32700, "message": "не JSON"}})
        if not isinstance(req, dict) or "id" not in req:      # уведомления — без ответа
            return None
        try:
            resp = {"jsonrpc": "2.0", "id": req["id"], "result": self.handle(req)}
        except KeyError:
            resp = {"jsonrpc": "2.0", "id": req["id"],
                    "error": {"code": -32601, "message": f"нет метода {str(req.get('method'))[:60]}"}}
        except Exception as e:  # noqa: BLE001
            resp = {"jsonrpc": "2.0", "id": req["id"],
                    "error": {"code": -32603, "message": f"внутренняя ошибка: {type(e).__name__}"}}
        return json.dumps(resp, ensure_ascii=False)


SLOW_TOOLS = ("generate_image", "generate_images", "image_gen_status")


def _is_slow(line: str) -> bool:
    """Вызов рисования: его нельзя держать в общем цикле — пока он ждёт polza.ai, остальные
    вызовы (в том числе соседние картинки) стояли бы в очереди."""
    try:
        req = json.loads(line)
        return (isinstance(req, dict) and "id" in req and req.get("method") == "tools/call"
                and (req.get("params") or {}).get("name") in SLOW_TOOLS)
    except (ValueError, AttributeError):
        return False


def serve(server: Server, stdin, stdout) -> None:
    """Цикл stdio. Рисование — в своём потоке на каждый вызов, остальное — сразу; ответы
    пишутся целыми строками под замком. Конец ввода — дождаться начатых картинок: они оплачены."""
    out_lock = threading.Lock()
    workers: list[threading.Thread] = []

    def answer(line: str) -> None:
        out = server.respond(line)
        if out is not None:
            with out_lock:
                stdout.write(out + "\n")
                stdout.flush()

    for line in stdin:
        if _is_slow(line):
            t = threading.Thread(target=answer, args=(line,), name="image-gen-call")
            t.start()
            workers = [w for w in workers if w.is_alive()] + [t]
        else:
            answer(line)
    for t in workers:
        t.join()


def main() -> None:
    for stream in (sys.stdin, sys.stdout):
        try:
            stream.reconfigure(encoding="utf-8")
        except (AttributeError, ValueError):
            pass
    server = Server(delivery=sys.argv[1:] == ["--delivery"])
    try:
        server.gen.cleanup()               # при каждом запуске модуля
    except Exception:  # noqa: BLE001
        pass
    serve(server, sys.stdin, sys.stdout)


if __name__ == "__main__":
    main()
