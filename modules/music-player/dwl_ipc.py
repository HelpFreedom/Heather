# Привязка протокола dwl-ipc-unstable-v2 для pywayland — сокращённая копия кода, который
# генерирует сканер pywayland (Copyright 2015 Sean Vig, Apache License 2.0), без docstring.
# Порядок и сигнатуры событий и запросов совпадают с XML протокола: libwayland разбирает
# сообщения по номеру. Модуль подписывается только на события active и appid (см. desk.py);
# остальные события объявлены лишь затем, чтобы номера совпадали, обработчиков у них нет.

from __future__ import annotations

from pywayland.protocol.wayland import WlOutput, WlOutputProxy
from pywayland.protocol_core import Argument, ArgumentType, Global, Interface, Proxy, Resource


class ZdwlIpcManagerV2(Interface):
    name = "zdwl_ipc_manager_v2"
    version = 2


class ZdwlIpcOutputV2(Interface):
    name = "zdwl_ipc_output_v2"
    version = 2


class ZdwlIpcManagerV2Resource(Resource[ZdwlIpcManagerV2]):
    interface = ZdwlIpcManagerV2

    @ZdwlIpcManagerV2.event(Argument(ArgumentType.Uint))
    def tags(self, amount: int) -> None:
        self._post_event(0, amount)

    @ZdwlIpcManagerV2.event(Argument(ArgumentType.String))
    def layout(self, name: str) -> None:
        self._post_event(1, name)


class ZdwlIpcOutputV2Resource(Resource[ZdwlIpcOutputV2]):
    interface = ZdwlIpcOutputV2

    @ZdwlIpcOutputV2.event()
    def toggle_visibility(self) -> None:
        self._post_event(0)

    @ZdwlIpcOutputV2.event(Argument(ArgumentType.Uint))
    def active(self, active: int) -> None:
        self._post_event(1, active)

    @ZdwlIpcOutputV2.event(Argument(ArgumentType.Uint), Argument(ArgumentType.Uint),
                           Argument(ArgumentType.Uint), Argument(ArgumentType.Uint))
    def tag(self, tag: int, state: int, clients: int, focused: int) -> None:
        self._post_event(2, tag, state, clients, focused)

    @ZdwlIpcOutputV2.event(Argument(ArgumentType.Uint))
    def layout(self, layout: int) -> None:
        self._post_event(3, layout)

    @ZdwlIpcOutputV2.event(Argument(ArgumentType.String))
    def title(self, title: str) -> None:          # объявлено ради номера; модуль его не слушает
        self._post_event(4, title)

    @ZdwlIpcOutputV2.event(Argument(ArgumentType.String), version=1)
    def appid(self, appid: str) -> None:
        self._post_event(5, appid)

    @ZdwlIpcOutputV2.event(Argument(ArgumentType.String), version=1)
    def layout_symbol(self, layout: str) -> None:
        self._post_event(6, layout)

    @ZdwlIpcOutputV2.event()
    def frame(self) -> None:
        self._post_event(7)

    @ZdwlIpcOutputV2.event(Argument(ArgumentType.Uint), version=2)
    def fullscreen(self, is_fullscreen: int) -> None:
        self._post_event(8, is_fullscreen)

    @ZdwlIpcOutputV2.event(Argument(ArgumentType.Uint), version=2)
    def floating(self, is_floating: int) -> None:
        self._post_event(9, is_floating)

    @ZdwlIpcOutputV2.event(Argument(ArgumentType.Int), Argument(ArgumentType.Int),
                           Argument(ArgumentType.Int), Argument(ArgumentType.Int), version=2)
    def focused_geometry(self, x: int, y: int, width: int, height: int) -> None:
        self._post_event(10, x, y, width, height)


class ZdwlIpcManagerV2Proxy(Proxy[ZdwlIpcManagerV2]):
    interface = ZdwlIpcManagerV2

    @ZdwlIpcManagerV2.request()
    def release(self) -> None:
        self._marshal(0)
        self._destroy()

    @ZdwlIpcManagerV2.request(Argument(ArgumentType.NewId, interface=ZdwlIpcOutputV2),
                              Argument(ArgumentType.Object, interface=WlOutput))
    def get_output(self, output: WlOutputProxy) -> ZdwlIpcOutputV2Proxy:
        return self._marshal_constructor(1, ZdwlIpcOutputV2, output)


class ZdwlIpcOutputV2Proxy(Proxy[ZdwlIpcOutputV2]):
    interface = ZdwlIpcOutputV2

    @ZdwlIpcOutputV2.request()
    def release(self) -> None:
        self._marshal(0)
        self._destroy()

    @ZdwlIpcOutputV2.request(Argument(ArgumentType.Uint), Argument(ArgumentType.Uint))
    def set_tags(self, tagmask: int, toggle_tagset: int) -> None:   # модуль не вызывает
        self._marshal(1, tagmask, toggle_tagset)

    @ZdwlIpcOutputV2.request(Argument(ArgumentType.Uint), Argument(ArgumentType.Uint))
    def set_client_tags(self, and_tags: int, xor_tags: int) -> None:   # модуль не вызывает
        self._marshal(2, and_tags, xor_tags)

    @ZdwlIpcOutputV2.request(Argument(ArgumentType.Uint))
    def set_layout(self, index: int) -> None:                       # модуль не вызывает
        self._marshal(3, index)


class ZdwlIpcManagerV2Global(Global[ZdwlIpcManagerV2]):
    interface = ZdwlIpcManagerV2


class ZdwlIpcOutputV2Global(Global[ZdwlIpcOutputV2]):
    interface = ZdwlIpcOutputV2


ZdwlIpcManagerV2._gen_c()
ZdwlIpcManagerV2.proxy_class = ZdwlIpcManagerV2Proxy
ZdwlIpcManagerV2.resource_class = ZdwlIpcManagerV2Resource
ZdwlIpcManagerV2.global_class = ZdwlIpcManagerV2Global

ZdwlIpcOutputV2._gen_c()
ZdwlIpcOutputV2.proxy_class = ZdwlIpcOutputV2Proxy
ZdwlIpcOutputV2.resource_class = ZdwlIpcOutputV2Resource
ZdwlIpcOutputV2.global_class = ZdwlIpcOutputV2Global
