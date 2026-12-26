"""Когда хозяин последний раз трогал клавиатуру или мышь.

Модуль уступает хозяину компьютер: она действует, только если он не трогал ввод столько-то
секунд, а его первое движение обрывает её действие. Виртуальная мышь и клавиатура Хизер —
протоколы Wayland, в устройствах ввода их нет, поэтому /dev/input видит только
настоящие клавиатуры, мыши и тачпады.

Приватность: читается только ТИП события (EV_KEY, EV_REL, EV_ABS) — что нажато, куда
потянули, код не разбирает и нигде не хранит. Устройства открываются только на чтение и без
захвата: на работу хозяина и других программ это не влияет. Если устройств нет (нет прав,
другая система) — считается, что хозяин всегда за вводом, и модуль ничего не трогает.
"""

from __future__ import annotations

import fcntl
import os
import re
import select
import struct
import time

EV_KEY, EV_REL, EV_ABS = 0x01, 0x02, 0x03
_HUMAN = (1 << EV_KEY) | (1 << EV_REL) | (1 << EV_ABS)
EVENT_SIZE = 24                          # struct input_event на 64-битной системе
TYPE_OFFSET = 16                         # поле type внутри input_event
_EVIOCGBIT = 0x80000000 | (0x45 << 8) | 0x20      # EVIOCGBIT(0, len): маска типов событий
_EVIOCGNAME = 0x80000000 | (0x45 << 8) | 0x06     # EVIOCGNAME(len): имя устройства
# кнопки-выключатели — не руки: крышка ноутбука, док-станция, кнопки крышки
_NOT_HANDS = re.compile(r"lid|switch|hook|dock|tablet mode", re.I)


def _ioctl(fd: int, req: int, size: int) -> bytes:
    buf = bytearray(size)
    fcntl.ioctl(fd, req | (size << 16), buf)  # req: направление READ и тип 'E' уже внутри
    return bytes(buf)


def is_hand_device(fd: int) -> bool:
    """Клавиатура, мышь, тачпад, планшет: устройство умеет слать ключи, движение или касание."""
    types = struct.unpack("I", _ioctl(fd, _EVIOCGBIT, 4))[0]
    if not types & _HUMAN:
        return False
    name = _ioctl(fd, _EVIOCGNAME, 256).split(b"\x00", 1)[0].decode("utf-8", "replace")
    return not _NOT_HANDS.search(name)


class Inputs:
    def __init__(self, root: str = "/dev/input", clock=time.monotonic):
        self.root = root
        self.clock = clock
        self.last = clock()              # старт: считаем, что ввод только что был (осторожно)
        self.fds: dict[int, str] = {}    # дескриптор → имя события (event3)
        self.rescan()

    # ------------------------------------------------------------------ устройства
    def rescan(self) -> int:
        """Открыть новые устройства ввода (вставили мышь, включилась клавиатура)."""
        try:
            names = sorted(n for n in os.listdir(self.root) if re.fullmatch(r"event\d+", n))
        except OSError:
            names = []
        for n in names:
            path = os.path.join(self.root, n)
            if any(v == n for v in self.fds.values()):
                continue
            try:
                fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC)
                if not is_hand_device(fd):
                    os.close(fd)
                    continue
            except OSError:
                continue
            self.fds[fd] = n
        return len(self.fds)

    def _drop(self, fd: int) -> None:
        self.fds.pop(fd, None)
        try:
            os.close(fd)
        except OSError:
            pass

    def close(self) -> None:
        for fd in list(self.fds):
            self._drop(fd)

    @property
    def watching(self) -> int:
        return len(self.fds)

    def idle(self) -> float:
        """Сколько секунд он не трогал ввод."""
        return max(0.0, self.clock() - self.last)

    # ------------------------------------------------------------------ чтение
    def _read(self, fd: int) -> bool:
        """Прочитать всё, что лежит в устройстве. True — среди событий был ввод рукой."""
        touched = False
        try:
            data = os.read(fd, EVENT_SIZE * 256)
        except BlockingIOError:
            return False
        except OSError:                  # устройство вынули
            self._drop(fd)
            return False
        for off in range(0, len(data) - EVENT_SIZE + 1, EVENT_SIZE):
            kind = data[off + TYPE_OFFSET] | (data[off + TYPE_OFFSET + 1] << 8)
            if kind in (EV_KEY, EV_REL, EV_ABS):
                touched = True
        return touched

    def poll(self, timeout: float = 0.0) -> bool:
        """Подождать ввода не дольше timeout секунд и прочитать всё накопившееся.
        True — хозяин тронул клавиатуру или мышь (last обновлено)."""
        if not self.fds:
            if timeout:
                time.sleep(timeout)
            return False
        r, _, _ = select.select(list(self.fds), [], [], max(0.0, timeout))
        touched = False
        for fd in r:
            touched = self._read(fd) or touched
        if touched:
            self.last = self.clock()
        return touched

    def wait(self, timeout: float) -> None:
        """Подождать, читая устройства, но без вывода («был ввод» здесь не важно)."""
        if self.fds:
            r, _, _ = select.select(list(self.fds), [], [], max(0.0, timeout))
            for fd in r:
                if self._read(fd):
                    self.last = self.clock()
        elif timeout:
            time.sleep(timeout)
