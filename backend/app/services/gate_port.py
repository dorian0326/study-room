"""门禁端口与适配器（ADR-14）：外部事件经防腐层翻译为到达证据。

业务核心只消费 ArrivalEvidence（脱敏用户键、方向、发生时间、来源事件
编号），不感知设备协议。模拟实现与真实 HTTP 实现为两个适配器，替换
实现不改业务核心，为 DISC-02 真实接入预留边界。
"""

import hashlib
import hmac
import json
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol

from app.models import enums as E
from app.schemas.workflows import GateEventIn


@dataclass(frozen=True)
class ArrivalEvidence:
    """防腐层输出的内部到达证据。"""

    external_id: str
    source_system: str
    masked_user_key: str
    record_type: E.EntryExitType
    recorded_at: datetime
    reservation_id: int | None = None


class GatePort(Protocol):
    """门禁端口：只暴露拉取事件与校验来源两个操作。"""

    def fetch_events(self) -> list[ArrivalEvidence]:
        """拉取一批待处理的到达证据。"""
        ...

    def verify_source(self, raw: bytes, signature: str | None) -> bool:
        """校验事件来源签名；模拟实现恒为真。"""
        ...


def translate(body: GateEventIn) -> ArrivalEvidence:
    """防腐层：把外部事件结构翻译为内部到达证据。"""
    return ArrivalEvidence(
        external_id=body.external_id,
        source_system=body.source_system,
        masked_user_key=body.masked_user_key,
        record_type=body.record_type,
        recorded_at=body.recorded_at,
        reservation_id=body.reservation_id,
    )


class MockGateAdapter:
    """模拟门禁适配器：事件由调用方注入，来源校验恒通过。"""

    def __init__(self, events: list[GateEventIn] | None = None) -> None:
        self._events = [translate(event) for event in events or []]

    def fetch_events(self) -> list[ArrivalEvidence]:
        events, self._events = self._events, []
        return events

    def verify_source(self, raw: bytes, signature: str | None) -> bool:
        return True


class HttpGateAdapter:
    """真实门禁 HTTP 适配器：从门禁系统拉取事件并校验 HMAC 签名。

    响应格式约定为 JSON 数组，元素字段与 GateEventIn 一致；opener 可
    注入以便测试时以假 HTTP 服务验证，不依赖真实设备。
    """

    def __init__(
        self,
        base_url: str,
        secret: str,
        *,
        opener: Callable[[str], bytes] | None = None,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._secret = secret
        self._opener = opener or self._default_opener

    def _default_opener(self, url: str) -> bytes:
        with urllib.request.urlopen(url, timeout=10) as response:  # noqa: S310 - 配置的门禁地址
            return response.read()

    def fetch_events(self) -> list[ArrivalEvidence]:
        raw = self._opener(f"{self._base_url}/events")
        items = json.loads(raw.decode("utf-8"))
        return [translate(GateEventIn.model_validate(item)) for item in items]

    def verify_source(self, raw: bytes, signature: str | None) -> bool:
        if not signature:
            return False
        expected = hmac.new(self._secret.encode(), raw, hashlib.sha256).hexdigest()
        return hmac.compare_digest(expected, signature)
