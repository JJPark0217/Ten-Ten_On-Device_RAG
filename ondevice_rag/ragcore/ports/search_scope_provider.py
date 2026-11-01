"""검색 범위 포트 (상세설계서 4.2절).

서버: DocumentCatalogService / 단말기: LocalIndexSwitcher
서버와 단말기가 서로 다른 구현을 넣는 지점이다.
"""
from __future__ import annotations

from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:
    from ondevice_rag.ragcore.domain.objects import SearchScope


class SearchScopeProvider(Protocol):
    def current_scope(self, access_level: int) -> SearchScope: ...
