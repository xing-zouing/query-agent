"""中文友好的文档切分：按 Markdown 标题分节，再按句子贪心打包。"""
from __future__ import annotations

import re

_HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*$", re.M)
_SENTENCE_RE = re.compile(r"[^。！？!?；;\n]+[。！？!?；;]?|\n+")


def _normalize(text: str) -> str:
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def _split_sections(text: str) -> list[tuple[str, str]]:
    """返回 [(heading, body)]，保留每节标题。"""
    matches = list(_HEADING_RE.finditer(text))
    if not matches:
        return [("", text)]
    sections: list[tuple[str, str]] = []
    if matches[0].start() > 0:
        sections.append(("", text[: matches[0].start()].strip()))
    for i, match in enumerate(matches):
        heading = match.group(2).strip()
        start = match.end()
        end = matches[i + 1].start() if i + 1 < len(matches) else len(text)
        body = text[start:end].strip()
        if body:
            sections.append((heading, body))
    return sections


def _split_long_segment(segment: str, max_chars: int) -> list[str]:
    if len(segment) <= max_chars:
        return [segment]
    return [segment[i : i + max_chars] for i in range(0, len(segment), max_chars)]


def chunk_text(text: str, max_chars: int = 500, overlap: int = 80) -> list[str]:
    """把文档切成 <= max_chars 的块，块间保留约 overlap 个字符的上下文。"""
    text = _normalize(text)
    if not text:
        return []
    max_chars = max(120, max_chars)
    overlap = max(0, min(overlap, max_chars // 2))

    chunks: list[str] = []
    for heading, body in _split_sections(text):
        segments: list[str] = []
        for seg in _SENTENCE_RE.findall(body):
            seg = seg.strip()
            if not seg:
                continue
            segments.extend(_split_long_segment(seg, max_chars))

        def add_chunk(body_text: str) -> None:
            text_value = body_text.strip()
            if not text_value:
                return
            if heading:
                text_value = f"{heading}\n{text_value}"
            chunks.append(text_value)

        current: list[str] = []
        current_len = 0
        for seg in segments:
            if current and current_len + len(seg) > max_chars:
                add_chunk("".join(current))
                # 保留尾部句子作为重叠上下文
                tail: list[str] = []
                tail_len = 0
                for prev in reversed(current):
                    if tail_len + len(prev) > overlap:
                        break
                    tail.insert(0, prev)
                    tail_len += len(prev)
                current = tail
                current_len = tail_len
            current.append(seg)
            current_len += len(seg)
        if current:
            add_chunk("".join(current))

    # 去重并过滤空白
    seen: set[str] = set()
    result: list[str] = []
    for chunk in chunks:
        key = re.sub(r"\s+", "", chunk)
        if len(key) < 10 or key in seen:
            continue
        seen.add(key)
        result.append(chunk)
    return result


def extract_title(text: str, fallback: str) -> str:
    match = re.search(r"^#\s+(.+)$", text, re.M)
    if match:
        return match.group(1).strip()
    return fallback
