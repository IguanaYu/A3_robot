"""Local screen catalogue and absolute-page UDP transport. Sending is not display confirmation."""
import ipaddress
import socket
import struct
from pathlib import Path
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel, Field, field_validator, model_validator

from navigation import NavigationError
import runlog


class Binding(BaseModel):
    screen: str
    page: str
    # Preserve the address and page the editor selected. Never send to client input.
    target: str


class Page(BaseModel):
    id: str = Field(min_length=1, max_length=80)
    name: str = Field(min_length=1, max_length=80)
    alias: str = Field(default="", max_length=160)
    number: int = Field(strict=True, ge=1, le=65536)
    photo: str = Field(default="", max_length=2_000_100,
                       pattern=r"^(?:data:image/(?:png|jpeg|webp);base64,[A-Za-z0-9+/=]+)?$")

    def binding(self, screen):
        return Binding(screen=screen.id, page=self.id, target=f"{screen.ip}:{screen.port}/{self.number}")


class Screen(BaseModel):
    id: str = Field(min_length=1, max_length=80)
    name: str = Field(min_length=1, max_length=80)
    alias: str = Field(default="", max_length=80)
    point: str = Field(default="", max_length=200)
    ip: str
    port: int = Field(default=19059, strict=True, ge=1, le=65535)
    pages: list[Page] = Field(default_factory=list)

    @field_validator("ip")
    @classmethod
    def local_address(cls, value):
        addr = ipaddress.IPv4Address(value)
        if not any(addr in ipaddress.ip_network(net) for net in
                   ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "127.0.0.0/8")):
            raise ValueError("请输入播控电脑的局域网 IPv4 地址")
        return str(addr)


def unique(items, key):
    return len({getattr(item, key) for item in items}) == len(items)


class Catalog(BaseModel):
    revision: str = ""
    mode: Literal["off", "manual", "delay"] = "off"
    delay_ms: int = Field(default=500, strict=True, ge=100, le=30000)
    screens: list[Screen] = Field(default_factory=list)

    @model_validator(mode="after")
    def check(self):
        for rows, keys in [(self.screens, ("id", "name", "ip"))] + [
            (s.pages, ("id", "name", "number")) for s in self.screens
        ]:
            if any(not r.name.strip() for r in rows) or not all(unique(rows, k) for k in keys):
                raise ValueError("屏幕名称、IP 及同一屏下的页面名称、页码不能重复或留空")
        return self

    def resolve(self, ref):
        for screen in self.screens:
            if screen.id != ref.screen:
                continue
            for page in screen.pages:
                if page.id == ref.page and ref.target == f"{screen.ip}:{screen.port}/{page.number}":
                    return screen, page
        raise NavigationError("屏幕或页码已变动，请在节目编排中重新选择目标页、保存并载入。")

    def check_program(self, program, *, playing=False):
        for stop in program.stops:
            for part in stop.plan.parts:
                if part.display:
                    self.resolve(part.display)
                    if playing and self.mode == "off":
                        raise NavigationError("节目含屏幕联动，请在设置中启用本机直连，或先解除绑定。")

    def send(self, ref):
        if self.mode == "off":
            raise NavigationError("本机直连已关闭，没有发送指令。")
        screen, page = self.resolve(ref)
        # Same absolute-page frame as the hall's screen_control.make_packet.
        index = page.number - 1
        packet = struct.pack("<I6HI", 0x55CC55CC, 0, 0x0101, index, 8, 366, 4, index)
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
                sock.settimeout(1)
                with runlog.http(f"UDP 切屏 {screen.name} · 第 {page.number} 页"):
                    sock.sendto(packet, (screen.ip, screen.port))
        except OSError as exc:
            raise NavigationError(f"{screen.name} 切页发送失败，请检查连接并重试。") from exc
        return f"{screen.name} · {page.name} · 第 {page.number} 页"


class ScreenStore:
    """Writes and trial sends are serialized by the workbench dispatch lock."""

    def __init__(self, path: Path):
        self.path = path
        self.catalog = Catalog.model_validate_json(path.read_bytes()) if path.exists() else Catalog()

    def save(self, catalog):
        if catalog.revision != self.catalog.revision:
            raise NavigationError("屏幕配置已变化，请刷新后再保存。")
        updated = catalog.model_copy(update={"revision": uuid4().hex})
        temp = self.path.with_suffix(".tmp")
        temp.write_text(updated.model_dump_json(indent=2), encoding="utf-8")
        temp.replace(self.path)
        self.catalog = updated
        return updated
