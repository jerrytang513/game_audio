"""Local Micro-RAG router for Victoria 3 knowledge cards (folder Markdown & legacy JSON)."""

from __future__ import annotations

import json
import os
import re
import threading
from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import Any

# Generic filler/question words excluded from automatic keyword extraction so
# casual chatter like "为什么会这样怎么办啊" or "你好呀" never triggers false hits.
_STOPWORDS: frozenset[str] = frozenset(
    {
        "为什么",
        "怎么办",
        "怎么",
        "怎样",
        "什么",
        "哪些",
        "哪里",
        "哪个",
        "如何",
        "请问",
        "可以",
        "能否",
        "能不能",
        "一下",
        "一个",
        "这个",
        "那个",
        "这样",
        "那样",
        "会这样",
        "你好",
        "您好",
        "你好呀",
        "谢谢",
        "知道",
        "觉得",
        "应该",
        "需要",
        "时候",
        "如果",
        "但是",
        "因为",
        "所以",
        "现在",
        "就是",
        "还是",
        "或者",
        "没有",
        "不是",
        "好的",
        "帮我",
        "看看",
        "告诉我",
        "攻略",
        "笔记",
        "技巧",
        "套路",
        "问题",
        "方法",
        "一开始",
        "有没有",
        "是不是",
        "the",
        "and",
        "for",
        "with",
        "how",
        "what",
        "why",
        "can",
        "you",
        "this",
        "that",
        "from",
        "have",
        "are",
        "was",
        "not",
        "but",
        "all",
        "one",
        "out",
        "about",
        "guide",
        "tips",
        "note",
        "notes",
    }
)

# Common single-character Chinese glue/function words used to segment raw CJK text.
_CJK_SPLIT_CHARS = (
    "的了在是和与或有把被将对给让用到去来就都也很更最不要会能可但而并及以为之等中上下内外前后里这那你我他它们吗呢啊吧呀么嘛哇哦唉"
)
_CJK_SPLIT_RE = re.compile(f"[{_CJK_SPLIT_CHARS}\\s\\W_]+")
_ASCII_WORD_RE = re.compile(r"[a-z0-9][a-z0-9_-]{1,}", re.IGNORECASE)
_CJK_RUN_RE = re.compile(r"[\u4e00-\u9fff]{2,}")
_EMPHASIS_RE = re.compile(r"(?:【([^】]{2,16})】|\*\*([^*]{2,20})\*\*|^#{1,4}\s+(.+)$)", re.MULTILINE)
_INLINE_LIST_SPLIT_RE = re.compile(r"[,，、;；]+")

_WIN_INVALID_CHARS_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]+')
_WIN_RESERVED_NAMES: frozenset[str] = frozenset(
    {
        "CON",
        "PRN",
        "AUX",
        "NUL",
        *(f"COM{i}" for i in range(1, 10)),
        *(f"LPT{i}" for i in range(1, 10)),
    }
)


def sanitize_filename(name: str, fallback: str = "note", max_len: int = 48) -> str:
    """Convert an arbitrary string (including CJK) into a Windows/POSIX-safe filename stem."""
    cleaned = name.strip().replace("\r", " ").replace("\n", " ")
    # Neutralize path traversal segments and invalid characters
    cleaned = cleaned.replace("..", "_")
    cleaned = _WIN_INVALID_CHARS_RE.sub("_", cleaned)
    cleaned = re.sub(r"\s+", "_", cleaned)
    cleaned = re.sub(r"_+", "_", cleaned)
    cleaned = cleaned.strip(" ._")

    if len(cleaned) > max_len:
        cleaned = cleaned[:max_len].rstrip(" ._")

    if not cleaned:
        cleaned = f"{fallback}_{datetime.now().strftime('%Y%m%d_%H%M%S')}"

    stem_head = cleaned.split(".", 1)[0].upper()
    if stem_head in _WIN_RESERVED_NAMES:
        cleaned = f"{fallback}_{cleaned}"

    return cleaned


def _dedup_preserve(items: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for raw in items:
        item = str(raw).strip()
        key = item.lower()
        if item and key not in seen:
            seen.add(key)
            out.append(item)
    return out


def _clean_list_item(raw: str) -> str:
    s = raw.strip()
    if len(s) >= 2 and s[0] == s[-1] and s[0] in {"'", '"'}:
        s = s[1:-1].strip()
    return s


def _parse_inline_list(value: str) -> list[str]:
    v = value.strip()
    if not v:
        return []
    if v.startswith("[") and v.endswith("]"):
        v = v[1:-1].strip()
    if not v:
        return []
    return _dedup_preserve([_clean_list_item(part) for part in _INLINE_LIST_SPLIT_RE.split(v)])


def _parse_frontmatter(text: str) -> tuple[dict[str, Any], str, bool]:
    """Parse optional lightweight YAML-like frontmatter (`--- ... ---`) from Markdown."""
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    lines = normalized.split("\n")

    first_idx = 0
    while first_idx < len(lines) and not lines[first_idx].strip():
        first_idx += 1

    if first_idx >= len(lines) or lines[first_idx].strip() != "---":
        return {}, normalized.strip(), False

    end_idx = -1
    for i in range(first_idx + 1, len(lines)):
        if lines[i].strip() == "---":
            end_idx = i
            break

    if end_idx == -1:
        return {}, normalized.strip(), False

    meta: dict[str, Any] = {}
    current_list_key: str | None = None

    for raw_line in lines[first_idx + 1 : end_idx]:
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue

        if stripped.startswith("- ") and current_list_key:
            item = _clean_list_item(stripped[2:])
            if item:
                meta.setdefault(current_list_key, []).append(item)
            continue

        if ":" in raw_line:
            key_raw, val_raw = raw_line.split(":", 1)
            key = key_raw.strip().lower()
            val = val_raw.strip()
            if key in {"phrases_2pt", "keywords_1pt"}:
                if val:
                    meta[key] = _parse_inline_list(val)
                    current_list_key = None
                else:
                    meta[key] = []
                    current_list_key = key
            else:
                meta[key] = _clean_list_item(val)
                current_list_key = None

    body = "\n".join(lines[end_idx + 1 :]).strip()
    return meta, body, True


def _strip_stopwords_from_text(text: str) -> str:
    cleaned = text.lower()
    # Replace longer stopwords first so compound fillers like "为什么" / "怎么办" are cleanly removed
    for sw in sorted(_STOPWORDS, key=len, reverse=True):
        if len(sw) >= 2 and sw in cleaned:
            cleaned = cleaned.replace(sw, " ")
    return cleaned


def _extract_segments(text: str) -> list[str]:
    """Extract clean CJK and ASCII terms from arbitrary text, filtering stopwords."""
    cleaned = _strip_stopwords_from_text(text)
    terms: list[str] = []

    for match in _ASCII_WORD_RE.findall(cleaned):
        tok = match.lower().strip("_-")
        if len(tok) >= 2 and tok not in _STOPWORDS:
            terms.append(tok)

    for chunk in _CJK_SPLIT_RE.split(cleaned):
        for run in _CJK_RUN_RE.findall(chunk):
            if run not in _STOPWORDS:
                terms.append(run)

    return _dedup_preserve(terms)


def _extract_auto_terms(stem: str, title: str, body: str) -> tuple[list[str], list[str]]:
    """Automatically derive phrases_2pt and keywords_1pt for frontmatter-less notes."""
    phrases: list[str] = []
    keywords: list[str] = []

    # 1. Filename stem & heading/title segments -> higher-priority phrases
    clean_stem = re.sub(r"^\d+[_-]+", "", stem).replace("_", " ").replace("-", " ").strip()
    for source in (title, clean_stem):
        if not source:
            continue
        segs = _extract_segments(source)
        for seg in segs:
            if len(seg) >= 2 and seg not in _STOPWORDS:
                phrases.append(seg)
            # For longer CJK titles (e.g. "巴西咖啡经济"), also index 2-char sub-terms
            if _CJK_RUN_RE.fullmatch(seg) and len(seg) > 2:
                for i in range(0, len(seg) - 1):
                    sub = seg[i : i + 2]
                    if sub not in _STOPWORDS:
                        keywords.append(sub)

    # 2. Emphasized terms in body (【...】, **...**, subheadings)
    for groups in _EMPHASIS_RE.findall(body):
        raw_em = next((g for g in groups if g), "")
        for seg in _extract_segments(raw_em):
            if 2 <= len(seg) <= 12 and seg not in _STOPWORDS:
                keywords.append(seg)

    # 3. Frequent terms in body
    freq: Counter[str] = Counter()
    cleaned_body = _strip_stopwords_from_text(body)
    for tok in _ASCII_WORD_RE.findall(cleaned_body):
        t = tok.lower().strip("_-")
        if len(t) >= 3 and t not in _STOPWORDS:
            freq[t] += 1
    for chunk in _CJK_SPLIT_RE.split(cleaned_body):
        for run in _CJK_RUN_RE.findall(chunk):
            if 2 <= len(run) <= 6 and run not in _STOPWORDS:
                freq[run] += 1
            elif len(run) > 6:
                for n in (2, 3):
                    for i in range(0, len(run) - n + 1):
                        sub = run[i : i + n]
                        if sub not in _STOPWORDS:
                            freq[sub] += 1

    for term, count in freq.most_common(12):
        if count >= 2 or len(keywords) < 6:
            keywords.append(term)

    phrases_clean = _dedup_preserve(phrases)[:10]
    phrase_lower = {p.lower() for p in phrases_clean}
    keywords_clean = [k for k in _dedup_preserve(keywords) if k.lower() not in phrase_lower][:16]
    return phrases_clean, keywords_clean


def _extract_query_terms(q_lower: str) -> list[str]:
    """Extract meaningful non-stopword tokens from a user query for plain-note fallback."""
    cleaned = _strip_stopwords_from_text(q_lower)
    terms: list[str] = []

    for tok in _ASCII_WORD_RE.findall(cleaned):
        t = tok.lower().strip("_-")
        if len(t) >= 3 and t not in _STOPWORDS:
            terms.append(t)

    for chunk in _CJK_SPLIT_RE.split(cleaned):
        for run in _CJK_RUN_RE.findall(chunk):
            if run not in _STOPWORDS:
                terms.append(run)
                # Also allow 2-char prefixes/slices for compound query runs like "巴西咖啡"
                if len(run) >= 4:
                    for i in range(0, len(run) - 1, 2):
                        sub = run[i : i + 2]
                        if len(sub) == 2 and sub not in _STOPWORDS:
                            terms.append(sub)

    return _dedup_preserve(terms)


class KnowledgeRouter:
    """Scores and selects at most N relevant Vic3 knowledge cards per turn.

    Supports both a Markdown knowledge directory (recursively loading ``*.md``
    including ``saved/*.md``, ignoring ``README.md``) and legacy JSON card files.
    """

    def __init__(
        self,
        knowledge_path: Path | str,
        max_cards_per_turn: int = 2,
        max_total_chars: int = 660,
    ) -> None:
        self.path = Path(knowledge_path)
        self._default_max_cards = int(max_cards_per_turn)
        self._default_max_chars = int(max_total_chars)
        self.max_cards_per_turn = self._default_max_cards
        self.max_total_chars = self._default_max_chars
        self.cards: list[dict[str, Any]] = []
        self._lock = threading.RLock()
        self._load()

    def _is_json_mode(self) -> bool:
        if self.path.is_dir():
            return False
        if self.path.suffix.lower() == ".json":
            return True
        return self.path.is_file() and self.path.suffix.lower() != ".md"

    @property
    def saved_dir(self) -> Path:
        """Directory where user-saved Markdown notes are persisted."""
        if self._is_json_mode():
            return self.path.parent / "saved"
        return self.path / "saved"

    def reload(self) -> int:
        """Reload all knowledge cards from disk and return the total card count."""
        with self._lock:
            self._load()
            return len(self.cards)

    def _load(self) -> None:
        self.max_cards_per_turn = self._default_max_cards
        self.max_total_chars = self._default_max_chars
        self.cards = []

        if not self.path.exists():
            return

        if self._is_json_mode():
            self._load_json(self.path)
            if self.saved_dir.is_dir():
                self._load_markdown_dir(self.saved_dir, seen_ids={str(c.get("id", "")) for c in self.cards})
        elif self.path.is_dir():
            self._load_markdown_dir(self.path)
        elif self.path.is_file() and self.path.suffix.lower() == ".md":
            card = self._parse_markdown_file(self.path, root=self.path.parent, seen_ids=set())
            if card:
                self.cards.append(card)

    def _load_json(self, json_path: Path) -> None:
        try:
            with json_path.open("r", encoding="utf-8-sig") as f:
                data = json.load(f)
        except (OSError, json.JSONDecodeError):
            return
        if not isinstance(data, dict):
            return
        self.max_cards_per_turn = int(data.get("max_cards_per_turn", self._default_max_cards))
        self.max_total_chars = int(data.get("max_total_chars", self._default_max_chars))
        raw_cards = data.get("cards", [])
        if isinstance(raw_cards, list):
            self.cards = [c for c in raw_cards if isinstance(c, dict)]

    @property
    def guides_dir(self) -> Path:
        """Directory holding Tier-2 deep AAR/country guides read on-demand by the AI."""
        if self._is_json_mode() or (self.path.exists() and self.path.is_file()):
            return self.path.parent / "guides"
        return self.path / "guides"

    def list_deep_guides(self) -> list[tuple[str, str]]:
        """Return [(filename, title)] for Tier-2 deep guides inside ``guides/``."""
        gdir = self.guides_dir
        if not gdir.is_dir():
            return []
        result: list[tuple[str, str]] = []
        for md_path in sorted(gdir.glob("*.md"), key=lambda p: p.name.lower()):
            if (
                not md_path.is_file()
                or md_path.name.lower() == "readme.md"
                or md_path.name.startswith(".")
            ):
                continue
            title = md_path.stem
            try:
                raw = md_path.read_text(encoding="utf-8-sig")
                meta, body, _ = _parse_frontmatter(raw)
                if meta.get("title"):
                    title = str(meta["title"]).strip()
                else:
                    for line in body.splitlines():
                        stripped = line.strip()
                        if stripped.startswith("#"):
                            title = stripped.lstrip("#").strip() or title
                            break
            except OSError:
                pass
            result.append((md_path.name, title[:28]))
        return result

    def format_deep_guides_index(self) -> str:
        """Return a compact 1-line catalog of available Tier-2 local deep guides."""
        guides = self.list_deep_guides()
        if not guides:
            return ""
        gdir_abs = str(self.guides_dir.resolve())
        items = "、".join(f"{fname}({title})" for fname, title in guides)
        return f"[本地深度攻略目录(仅当参考知识不足时用文件工具读1篇)] {gdir_abs}：{items}"

    def _load_markdown_dir(self, root_dir: Path, seen_ids: set[str] | None = None) -> None:
        used_ids = seen_ids if seen_ids is not None else set()
        md_files = sorted(
            (
                p
                for p in root_dir.rglob("*.md")
                if p.is_file()
                and p.name.lower() != "readme.md"
                and not p.name.startswith(".")
                and not p.name.startswith("~")
                and "guides" not in [part.lower() for part in p.relative_to(root_dir).parts[:-1]]
            ),
            key=lambda p: p.relative_to(root_dir).as_posix().lower(),
        )

        for md_path in md_files:
            card = self._parse_markdown_file(md_path, root=root_dir, seen_ids=used_ids)
            if card is not None:
                used_ids.add(str(card["id"]))
                self.cards.append(card)

    def _parse_markdown_file(
        self,
        md_path: Path,
        root: Path,
        seen_ids: set[str],
    ) -> dict[str, Any] | None:
        try:
            raw_text = md_path.read_text(encoding="utf-8-sig")
        except OSError:
            return None

        meta, body, has_frontmatter = _parse_frontmatter(raw_text)
        if not body:
            return None

        # Extract leading `# Heading` if title was not set in frontmatter
        title = str(meta.get("title", "")).strip()
        body_lines = body.split("\n")
        if not title and body_lines and body_lines[0].lstrip().startswith("#"):
            heading = body_lines[0].lstrip("#").strip()
            if heading:
                title = heading
                rest = "\n".join(body_lines[1:]).strip()
                if rest:
                    body = rest

        if not title:
            title = re.sub(r"^\d+[_-]+", "", md_path.stem).replace("_", " ").strip() or md_path.stem

        # Build unique card ID
        rel_stem = md_path.relative_to(root).with_suffix("").as_posix().replace("/", "_")
        base_id = str(meta.get("id", "")).strip() or rel_stem
        card_id = base_id
        suffix = 2
        while card_id in seen_ids:
            card_id = f"{base_id}_{suffix}"
            suffix += 1

        phrases_2pt = list(meta.get("phrases_2pt", [])) if isinstance(meta.get("phrases_2pt"), list) else []
        keywords_1pt = list(meta.get("keywords_1pt", [])) if isinstance(meta.get("keywords_1pt"), list) else []

        auto_keywords = not has_frontmatter or (not phrases_2pt and not keywords_1pt)
        if auto_keywords:
            auto_p, auto_k = _extract_auto_terms(md_path.stem, title, body)
            phrases_2pt = _dedup_preserve(phrases_2pt + auto_p)
            keywords_1pt = _dedup_preserve(keywords_1pt + auto_k)

        return {
            "id": card_id,
            "title": title,
            "phrases_2pt": phrases_2pt,
            "keywords_1pt": keywords_1pt,
            "content": body,
            "source_path": str(md_path),
            "_auto_keywords": auto_keywords,
        }

    def save_note(self, title: str, keywords: list[str], content: str) -> Path:
        """Save a new strategy note to ``knowledge/saved/`` as Markdown and hot-reload it.

        Returns the path to the written ``.md`` file.
        """
        clean_content = str(content).replace("\r\n", "\n").replace("\r", "\n").strip()
        if not clean_content:
            raise ValueError("攻略内容不能为空")

        clean_title = str(title).replace("\r", " ").replace("\n", " ").strip()
        if not clean_title:
            first_line = clean_content.splitlines()[0].strip("# 【】[]- ")
            clean_title = first_line[:20].strip() or "未命名攻略"

        raw_keywords = [
            str(k).replace("\r", " ").replace("\n", " ").strip()
            for k in (keywords or [])
            if str(k).strip()
        ]

        with self._lock:
            target_dir = self.saved_dir
            target_dir.mkdir(parents=True, exist_ok=True)
            target_dir_resolved = target_dir.resolve()

            stem = sanitize_filename(clean_title, fallback="note")
            file_path = target_dir / f"{stem}.md"
            idx = 2
            while file_path.exists():
                file_path = target_dir / f"{stem}_{idx}.md"
                idx += 1

            # Defense-in-depth path containment check
            resolved_target = file_path.resolve()
            if target_dir_resolved not in resolved_target.parents:
                raise ValueError(f"非法的保存路径: {file_path}")

            card_id = f"saved_{file_path.stem}"
            phrases_2pt = _dedup_preserve([clean_title] + raw_keywords)
            auto_p, auto_k = _extract_auto_terms(file_path.stem, clean_title, clean_content)
            phrase_lower = {p.lower() for p in phrases_2pt}
            keywords_1pt = [
                k for k in _dedup_preserve(auto_p + auto_k) if k.lower() not in phrase_lower
            ][:12]

            md_lines = [
                "---",
                f"id: {card_id}",
                f"title: {clean_title}",
                f"phrases_2pt: {', '.join(phrases_2pt)}",
                f"keywords_1pt: {', '.join(keywords_1pt)}",
                "---",
                clean_content,
                "",
            ]
            payload = "\n".join(md_lines)

            tmp_path = target_dir / f".{file_path.name}.tmp.{os.getpid()}"
            try:
                with tmp_path.open("w", encoding="utf-8", newline="\n") as f:
                    f.write(payload)
                os.replace(tmp_path, file_path)
            finally:
                if tmp_path.exists():
                    try:
                        tmp_path.unlink()
                    except OSError:
                        pass

            self._load()
            return file_path

    _CONTEXT_BOOST_CUES = (
        "开局", "前期", "中期", "后期", "套路", "策略", "思路", "规划", "发展",
        "建什么", "造什么", "出什么", "点什么", "先干嘛", "怎么做", "怎么打",
        "对手", "邻居", "破局", "运营", "建议", "方向", "改革", "扩张", "防御",
        "宣战", "结盟", "附庸", "胜利", "路线", "打法", "配置", "局势", "复盘",
    )

    def select(
        self,
        question: str,
        exclude_ids: set[str] | None = None,
        context_hint: str | None = None,
    ) -> list[dict[str, Any]]:
        """Return up to ``max_cards_per_turn`` unseen cards matching the question.

        Uses 2-point phrase matching + 1-point keyword matching (plus safe
        title/content token fallback for frontmatter-less user Markdown notes).
        When ``context_hint`` (e.g. saved ``campaign_setup`` with country/opponents)
        is supplied and the question asks for strategy/gameplay advice, cards matching
        ``context_hint`` get a gentle boost so the player's chosen country/faction guide
        is prioritized automatically.
        Returns an empty list when no keywords match (zero token waste).
        """
        q_lower = question.strip().lower()
        if not q_lower:
            return []

        hint_lower = (context_hint or "").strip().lower()
        allow_hint = bool(hint_lower) and any(cue in q_lower for cue in self._CONTEXT_BOOST_CUES)

        with self._lock:
            if not self.cards:
                return []

            excluded = exclude_ids or set()
            scored: list[tuple[int, int, dict[str, Any]]] = []
            query_terms: list[str] | None = None

            for idx, card in enumerate(self.cards):
                card_id = str(card.get("id", ""))
                if card_id in excluded:
                    continue

                score = 0
                matched_phrases: set[str] = set()
                for phrase in card.get("phrases_2pt", []):
                    p = str(phrase).strip().lower()
                    if p and p not in matched_phrases and p in q_lower:
                        matched_phrases.add(p)
                        score += 2

                matched_keywords: set[str] = set()
                for kw in card.get("keywords_1pt", []):
                    k = str(kw).strip().lower()
                    if k and k not in matched_keywords and k in q_lower:
                        matched_keywords.add(k)
                        score += 1

                # Gentle faction/opponent boost from persistent campaign_setup
                if allow_hint:
                    hint_bonus = 0
                    for phrase in card.get("phrases_2pt", []):
                        p = str(phrase).strip().lower()
                        if p and p not in matched_phrases and p in hint_lower:
                            hint_bonus += 2
                    for kw in card.get("keywords_1pt", []):
                        k = str(kw).strip().lower()
                        if k and len(k) >= 2 and k not in matched_keywords and k in hint_lower:
                            hint_bonus += 1
                    score += min(hint_bonus, 3)

                # Fallback matching for user-dropped plain .md notes without frontmatter
                if card.get("_auto_keywords"):
                    if query_terms is None:
                        query_terms = _extract_query_terms(q_lower)
                    title_lower = str(card.get("title", "")).lower()
                    content_lower = str(card.get("content", "")).lower()
                    extra_hits = 0
                    for term in query_terms:
                        if term in matched_phrases or term in matched_keywords:
                            continue
                        if term in title_lower:
                            score += 2
                            matched_phrases.add(term)
                        elif extra_hits < 3 and term in content_lower:
                            score += 1
                            matched_keywords.add(term)
                            extra_hits += 1

                if score >= 1:
                    scored.append((score, -idx, card))

            if not scored:
                return []

            scored.sort(key=lambda item: (item[0], item[1]), reverse=True)

            selected: list[dict[str, Any]] = []
            total_chars = 0
            for _score, _neg_idx, card in scored:
                if len(selected) >= self.max_cards_per_turn:
                    break
                content = str(card.get("content", ""))
                if selected and (total_chars + len(content) > self.max_total_chars):
                    continue
                if not selected and len(content) > self.max_total_chars:
                    trimmed = dict(card)
                    trimmed["content"] = content[: max(1, self.max_total_chars - 1)].rstrip() + "…"
                    selected.append(trimmed)
                    total_chars += len(trimmed["content"])
                    continue
                selected.append(card)
                total_chars += len(content)

            return selected

    @staticmethod
    def format_cards(cards: list[dict[str, Any]]) -> str:
        """Format selected cards into a compact reference block."""
        if not cards:
            return ""
        lines = ["[参考知识]"]
        for card in cards:
            title = str(card.get("title", card.get("id", "")))
            content = str(card.get("content", "")).strip()
            lines.append(f"- 【{title}】{content}")
        return "\n".join(lines)
