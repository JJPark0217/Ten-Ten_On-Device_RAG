"""통합 시험 공통 fixture."""
from __future__ import annotations

import pytest

from .device_harness import World
from .e5_world import SyncWorld


@pytest.fixture
def make_world(tmp_path):
    """World를 만든다. 시험이 끝나면 만든 World를 모두 닫는다(막힌 가짜 sLLM 해제 → 단말기 → 서버)."""
    worlds: list[World] = []

    def make(**kwargs) -> World:
        # 한 시험에서 둘 이상 만들 일은 없지만, 만들면 폴더가 겹치지 않게 번호를 붙인다
        world = World(tmp_path / f"w{len(worlds)}", register=worlds, **kwargs)
        return world

    yield make
    for world in reversed(worlds):
        world.close()


@pytest.fixture
def make_sync_world(tmp_path):
    """SyncWorld(서버 + 동기화하는 단말기 여러 대, E5)를 만든다. 시험이 끝나면 닫는다."""
    worlds: list[SyncWorld] = []

    def make() -> SyncWorld:
        world = SyncWorld(tmp_path / f"s{len(worlds)}")
        worlds.append(world)
        return world

    yield make
    for world in reversed(worlds):
        world.close()
