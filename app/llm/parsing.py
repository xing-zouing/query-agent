"""LLM 输出解析与 token 估算。"""
from __future__ import annotations

import json
import re
from typing import Any

_CJK_RE = re.compile(r"[一-鿿]")
_FENCE_RE = re.compile(r"```(?:json|sql)?\s*(.*?)```", re.I | re.S)


def estimate_tokens(text: str) -> int:
    """粗略估算 token：中文约 1 字 1 token，英文约 3.5 字符 1 token。"""
    if not text:
        return 0
    cjk = len(_CJK_RE.findall(text))
    other = max(0, len(text) - cjk)
    return max(1, int(cjk + other / 3.5))


def extract_json(text: str) -> dict[str, Any] | None:
    if not text:
        return None
    candidates = [text.strip()]
    fenced = _FENCE_RE.search(text)
    if fenced:
        candidates.insert(0, fenced.group(1).strip())
    for candidate in candidates:
        try:
            value = json.loads(candidate)
            if isinstance(value, dict):
                return value
        except Exception:
            pass
        start, end = candidate.find("{"), candidate.rfind("}")
        if start != -1 and end > start:
            try:
                value = json.loads(candidate[start : end + 1])
                if isinstance(value, dict):
                    return value
            except Exception:
                continue
    return None


def extract_sql(text: str) -> str:
    """从模型输出中尽量提取 SQL（JSON 解析失败时的兜底）。"""
    if not text:
        return ""
    fenced = _FENCE_RE.search(text)
    if fenced:
        text = fenced.group(1)
    match = re.search(
        r"((?:WITH|SELECT)\b[\s\S]*?)(?:;\s*$|;\s*\n|```|$)", text.strip(), re.I
    )
    if match:
        return match.group(1).strip().rstrip(";").strip()
    return text.strip()
