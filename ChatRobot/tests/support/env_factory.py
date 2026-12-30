"""通用离线测试环境工厂与最小桩适配器。

为新增测试提供一行式临时 SQLite + StateEngine + 合成人设 + 桩适配器构建入口，
避免在各测试文件中重复复制样板脚手架。
"""

from __future__ import annotations

import random
import tempfile
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from core.identifiers import ExternalMessageId, ExternalMessageIdInput
from core.memory import MemoryStore
from core.persona import PresetData, StateEngine
from core.protocol import AdapterCapabilities, PlatformAdapter
from tests.support import clear_readonly_tree, preview_fixture_persona


class StubChannelAdapter(PlatformAdapter):
    """可配置发送结果的最小桩适配器，供离线单元测试复用。"""

    def __init__(
        self,
        capabilities: AdapterCapabilities | None = None,
        *,
        platform_name: str = "qq",
        send_outcomes: Sequence[Any] | None = None,
    ) -> None:
        self.platform_name = platform_name
        self.capabilities = capabilities or AdapterCapabilities(
            supports_proactive=True,
            proactive_window_hours=24,
            supports_markdown=False,
            is_public_channel=False,
        )
        self.sent_messages: list[tuple[str, str, bool]] = []
        self._outcomes: list[Any] | None = (
            list(send_outcomes) if send_outcomes is not None else None
        )

    async def send_text(
        self,
        *,
        target_id: str,
        text: str,
        is_private: bool,
        reply_message_id: ExternalMessageIdInput = None,
    ) -> ExternalMessageId | None:
        del reply_message_id
        self.sent_messages.append((target_id, text, is_private))
        if self._outcomes is not None:
            outcome = self._outcomes.pop(0)
            if isinstance(outcome, Exception):
                raise outcome
            return outcome
        return str(len(self.sent_messages))


@dataclass
class TestEnv:
    """隔离的单测运行环境快照。"""

    root: Path
    preset: PresetData
    store: MemoryStore
    engine: StateEngine
    adapter: StubChannelAdapter

    def set_active_state(
        self,
        now_ts: int,
        *,
        energy: float = 85.0,
        social_battery: float = 85.0,
        satiety: float = 80.0,
        activity_mode: str = "活跃",
    ) -> None:
        """一键将状态机设为稳定活跃态，避免在用例中重复拼装 7 行状态字段。"""
        st = self.engine.get_state()
        st.energy = energy
        st.social_battery = social_battery
        st.satiety = satiety
        st.satiety_updated_at = now_ts
        st.activity_mode = activity_mode
        st.last_active_ts = now_ts
        self.engine.save_state(st)


@contextmanager
def make_test_env(
    *,
    seed: int = 17,
    capabilities: AdapterCapabilities | None = None,
    platform_name: str = "qq",
    send_outcomes: Sequence[Any] | None = None,
    enable_satiety: bool = False,
) -> Iterator[TestEnv]:
    """创建自动清理的离线测试环境（临时目录 + MemoryStore + StateEngine + StubChannelAdapter）。"""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        preset = preview_fixture_persona(root / "instances")
        store = MemoryStore(root / "memory.db")
        try:
            engine = StateEngine(
                store.db,
                knobs=preset.knobs,
                cue_overrides=preset.cue_overrides,
                rng=random.Random(seed),
                enable_satiety=enable_satiety,
            )
            adapter = StubChannelAdapter(
                capabilities,
                platform_name=platform_name,
                send_outcomes=send_outcomes,
            )
            yield TestEnv(
                root=root,
                preset=preset,
                store=store,
                engine=engine,
                adapter=adapter,
            )
        finally:
            store.close()
            clear_readonly_tree(root)
