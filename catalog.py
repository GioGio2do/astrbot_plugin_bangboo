"""Offline 46-Bangboo catalog, alias matching, and fuzzy lookup."""
from dataclasses import dataclass
import difflib
import json
from pathlib import Path
import random
import re
from typing import Dict, List, Optional, Sequence, Tuple

ASSETS_DIR = Path(__file__).resolve().parent / "assets"
CATALOG_PATH = ASSETS_DIR / "catalog.json"

_PUNCT_RE = re.compile(r"[\s\-_·・.。,'\"`「」『』【】\[\]()（）<>《》#＃]+")
_INDEX_RE = re.compile(r"^[#＃]?0*(\d{1,2})$")

RANDOM_KEYWORDS = frozenset({"随机", "随", "random", "rand", "盲盒", "抽卡", "嗯呢"})


def normalize_query(text: str) -> str:
    """Normalize Bangboo name/alias by stripping quotes, brackets, spaces, and case."""
    return _PUNCT_RE.sub("", (text or "").strip()).casefold()


@dataclass(frozen=True)
class HeadLayout:
    """Calibrated collar-tucked big-head geometry for a single Bangboo."""

    cx: int
    cy: int
    diam: int
    collar_y: int
    collar_curve: float
    feather: int = 8
    border_px: int = 4
    tint: Optional[Tuple[int, int, int, int]] = None


@dataclass(frozen=True)
class BangbooEntry:
    """Single Bangboo entry in the built-in catalog."""

    id: str
    index: int
    name_zh: str
    name_en: str
    rank: str
    tag: str
    aliases: Tuple[str, ...]
    sprite_path: Path
    size: Tuple[int, int]
    head: HeadLayout


class BangbooCatalog:
    """In-memory index of all bundled Bangboos with exact, alias, substring, and fuzzy lookup."""

    def __init__(self, entries: Sequence[BangbooEntry]) -> None:
        self._entries: Tuple[BangbooEntry, ...] = tuple(entries)
        self._by_index: Dict[int, BangbooEntry] = {e.index: e for e in self._entries}
        self._exact_map: Dict[str, BangbooEntry] = {}
        self._search_keys: List[Tuple[str, BangbooEntry]] = []

        for e in self._entries:
            keys = [e.name_zh, e.name_en, e.id, *e.aliases]
            for raw_k in keys:
                nk = normalize_query(raw_k)
                if not nk:
                    continue
                if nk not in self._exact_map:
                    self._exact_map[nk] = e
                self._search_keys.append((nk, e))

    @classmethod
    def load_default(cls, catalog_path: Path = CATALOG_PATH) -> "BangbooCatalog":
        raw = json.loads(catalog_path.read_text(encoding="utf-8"))
        base_dir = catalog_path.parent
        entries: List[BangbooEntry] = []
        for item in raw.get("bangboos", []):
            head_raw = item.get("head") or {}
            tint_list = head_raw.get("tint")
            head = HeadLayout(
                cx=int(head_raw.get("cx", 198)),
                cy=int(head_raw.get("cy", 178)),
                diam=int(head_raw.get("diam", 194)),
                collar_y=int(head_raw.get("collar_y", 248)),
                collar_curve=float(head_raw.get("collar_curve", 16.0)),
                feather=int(head_raw.get("feather", 8)),
                border_px=int(head_raw.get("border_px", 4)),
                tint=(
                    (int(tint_list[0]), int(tint_list[1]), int(tint_list[2]), int(tint_list[3]))
                    if isinstance(tint_list, list) and len(tint_list) == 4
                    else None
                ),
            )
            sz = item.get("size") or [512, 512]
            entries.append(
                BangbooEntry(
                    id=str(item["id"]),
                    index=int(item["index"]),
                    name_zh=str(item["name_zh"]),
                    name_en=str(item.get("name_en", "")),
                    rank=str(item.get("rank", "")),
                    tag=str(item.get("tag", "")),
                    aliases=tuple(str(a) for a in item.get("aliases", []) if str(a).strip()),
                    sprite_path=base_dir / str(item["sprite"]),
                    size=(int(sz[0]), int(sz[1])),
                    head=head,
                )
            )
        return cls(entries)

    def all_entries(self) -> Tuple[BangbooEntry, ...]:
        return self._entries

    def __len__(self) -> int:
        return len(self._entries)

    def get_by_index(self, index: int) -> Optional[BangbooEntry]:
        return self._by_index.get(index)

    def pick_random(self, rng: Optional[random.Random] = None) -> BangbooEntry:
        chooser = rng if rng is not None else random
        return chooser.choice(self._entries)

    def is_random_keyword(self, text: str) -> bool:
        return normalize_query(text) in RANDOM_KEYWORDS

    def filter_category(self, category: str) -> List[BangbooEntry]:
        key = normalize_query(category)
        if not key or key in {"all", "全部", "所有", "全图鉴"}:
            return list(self._entries)
        if key in {"s", "s级", "五星", "金"}:
            return [e for e in self._entries if e.rank == "S"]
        if key in {"a", "a级", "四星", "紫"}:
            return [e for e in self._entries if e.rank == "A"]
        if key in {"剧情", "经典", "npc", "特殊", "非战斗", "special"}:
            return [e for e in self._entries if e.rank not in {"S", "A"}]
        return []

    def search(self, keyword: str) -> List[BangbooEntry]:
        nk = normalize_query(keyword)
        if not nk:
            return list(self._entries)
        m = _INDEX_RE.match(keyword.strip())
        if m:
            hit = self._by_index.get(int(m.group(1)))
            return [hit] if hit else []
        seen = set()
        matches: List[BangbooEntry] = []
        for k, entry in self._search_keys:
            if nk in k or k in nk:
                if entry.index not in seen:
                    seen.add(entry.index)
                    matches.append(entry)
        for entry in self._entries:
            if entry.index not in seen and nk in normalize_query(entry.tag):
                seen.add(entry.index)
                matches.append(entry)
        return matches

    def resolve(self, query: str) -> Tuple[Optional[BangbooEntry], List[BangbooEntry]]:
        """Resolve a Bangboo query into (entry, suggestions)."""
        raw = (query or "").strip()
        if not raw:
            return None, []

        idx_m = _INDEX_RE.match(raw)
        if idx_m:
            hit = self._by_index.get(int(idx_m.group(1)))
            return (hit, []) if hit is not None else (None, [])

        nk = normalize_query(raw)
        if not nk:
            return None, []

        exact = self._exact_map.get(nk)
        if exact is not None:
            return exact, []

        if not nk.endswith("布"):
            alt = self._exact_map.get(nk + "布")
            if alt is not None:
                return alt, []
        elif len(nk) > 1:
            alt = self._exact_map.get(nk[:-1])
            if alt is not None:
                return alt, []

        prefix_hits: List[BangbooEntry] = []
        sub_hits: List[BangbooEntry] = []
        seen_p = set()
        seen_s = set()
        for k, entry in self._search_keys:
            if k.startswith(nk) and entry.index not in seen_p:
                seen_p.add(entry.index)
                prefix_hits.append(entry)
            elif len(nk) >= 2 and (nk in k) and entry.index not in seen_s:
                seen_s.add(entry.index)
                sub_hits.append(entry)

        if len(prefix_hits) == 1:
            return prefix_hits[0], []
        if len(prefix_hits) > 1:
            return None, prefix_hits[:5]
        if len(sub_hits) == 1:
            return sub_hits[0], []
        if len(sub_hits) > 1:
            return None, sub_hits[:5]

        all_keys = list(self._exact_map.keys())
        close_keys = difflib.get_close_matches(nk, all_keys, n=6, cutoff=0.45)
        suggestions: List[BangbooEntry] = []
        seen_sug = set()
        for ck in close_keys:
            ent = self._exact_map[ck]
            if ent.index not in seen_sug:
                seen_sug.add(ent.index)
                suggestions.append(ent)
                if len(suggestions) >= 5:
                    break
        return None, suggestions


_DEFAULT_CATALOG: Optional[BangbooCatalog] = None


def get_catalog() -> BangbooCatalog:
    global _DEFAULT_CATALOG
    if _DEFAULT_CATALOG is None:
        _DEFAULT_CATALOG = BangbooCatalog.load_default()
    return _DEFAULT_CATALOG
