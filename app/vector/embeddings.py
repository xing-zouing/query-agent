"""可插拔文本向量。

默认 HashEmbedder 基于字符 n-gram 哈希，零下载、可离线运行，适合演示与
小规模语义缓存；生产环境建议切换到 BGE / bge-m3 等中文向量模型。

注意：切换 Embedding 维度后必须重建向量集合（scripts/bootstrap.py --reset）。
"""
from __future__ import annotations

import hashlib
import math
import os
import re
import unicodedata
from functools import lru_cache
from typing import Protocol

from app.core.config import Settings, get_settings
from app.core.logging import get_logger

logger = get_logger(__name__)

_CJK_RE = re.compile(r"[一-鿿]+")
_WORD_RE = re.compile(r"[a-z0-9_]+")

# 领域同义词归一，提升轻量向量模型对改写问法的鲁棒性
_SYNONYMS: list[tuple[str, str]] = [
    ("地区", "大区"), ("区域", "大区"), ("分区", "大区"),
    ("营收", "销售额"), ("收入", "销售额"), ("gmv", "销售额"), ("成交额", "销售额"),
    ("毛利", "利润"), ("商品", "产品"), ("类别", "品类"), ("分类", "品类"),
    ("每月", "月"), ("月度", "月"), ("订单量", "订单数"), ("订单数量", "订单数"),
    ("客户数量", "客户数"), ("客户总数", "客户数"),
    ("销售员", "员工"), ("销售代表", "员工"), ("销售经理", "员工"),
    ("排名", "排序"), ("排行", "排序"),
]
_FILLERS = ("请帮我", "帮我", "查询一下", "统计一下", "看一下", "一下", "请", "我想", "看看", "告诉我")


class Embedder(Protocol):
    dim: int
    name: str

    def embed_documents(self, texts: list[str]) -> list[list[float]]: ...

    def embed_query(self, text: str) -> list[float]: ...


def _normalize_text(text: str) -> str:
    text = unicodedata.normalize("NFKC", text or "").lower()
    for filler in _FILLERS:
        text = text.replace(filler, "")
    for source, target in _SYNONYMS:
        text = text.replace(source, target)
    return re.sub(r"\s+", " ", text).strip()


class HashEmbedder:
    """字符 n-gram 哈希向量：中文按 2/3-gram，英文数字按词切分。"""

    name = "hash-ngram"

    def __init__(self, dim: int = 512):
        self.dim = max(64, int(dim))

    def _tokens(self, text: str) -> list[str]:
        tokens: list[str] = []
        for run in _CJK_RE.findall(text):
            if len(run) == 1:
                tokens.append(run)
            for n in (2, 3):
                tokens.extend(run[i : i + n] for i in range(max(0, len(run) - n + 1)))
        tokens.extend(_WORD_RE.findall(text))
        return tokens

    def _embed_one(self, text: str) -> list[float]:
        vec = [0.0] * self.dim
        counts: dict[str, int] = {}
        for token in self._tokens(_normalize_text(text)):
            counts[token] = counts.get(token, 0) + 1
        for token, count in counts.items():
            digest = hashlib.blake2b(token.encode("utf-8"), digest_size=8).digest()
            h = int.from_bytes(digest, "little")
            index = h % self.dim
            sign = 1.0 if (h >> 40) & 1 else -1.0
            vec[index] += sign * (1.0 + math.log(count))
        norm = math.sqrt(sum(v * v for v in vec))
        if norm < 1e-12:
            vec[0] = 1.0
            return vec
        return [v / norm for v in vec]

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        return [self._embed_one(t) for t in texts]

    def embed_query(self, text: str) -> list[float]:
        return self._embed_one(text)


class SentenceTransformerEmbedder:
    """本地中文向量模型（可选依赖 sentence-transformers）。"""

    def __init__(self, model_name: str, batch_size: int = 32, hf_endpoint: str = ""):
        endpoint = (hf_endpoint or os.getenv("HF_ENDPOINT", "")).strip()
        if endpoint:
            # 必须在导入 sentence_transformers / huggingface_hub 之前设置
            os.environ["HF_ENDPOINT"] = endpoint
            os.environ["HUGGINGFACE_HUB_BASE_URL"] = endpoint
        try:
            from sentence_transformers import SentenceTransformer
        except ImportError as exc:  # pragma: no cover - 可选依赖
            raise RuntimeError(
                "未安装 sentence-transformers，请执行 pip install -r requirements-ml.txt"
            ) from exc

        self._model = SentenceTransformer(model_name, device="cpu")
        self.dim = int(self._model.get_sentence_embedding_dimension())
        self.batch_size = batch_size
        self.name = f"st:{model_name}"

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        arr = self._model.encode(
            texts,
            batch_size=self.batch_size,
            normalize_embeddings=True,
            show_progress_bar=False,
            convert_to_numpy=True,
        )
        return [row.tolist() for row in arr]

    def embed_query(self, text: str) -> list[float]:
        return self.embed_documents([text])[0]


class ChromaDefaultEmbedder:
    """Chroma 自带 all-MiniLM-L6-v2（首次使用会下载 ONNX 模型）。"""

    name = "chroma-default"

    def __init__(self):
        from chromadb.utils.embedding_functions import DefaultEmbeddingFunction

        self._ef = DefaultEmbeddingFunction()
        self.dim = 384

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        return [list(map(float, v)) for v in self._ef(texts)]

    def embed_query(self, text: str) -> list[float]:
        return self.embed_documents([text])[0]


@lru_cache(maxsize=8)
def _build_embedder(provider: str, model_name: str, dim: int, hf_endpoint: str) -> Embedder:
    provider = (provider or "hash").lower()
    if provider in ("st", "sentence-transformers", "sentence_transformers"):
        try:
            return SentenceTransformerEmbedder(model_name, hf_endpoint=hf_endpoint)
        except Exception as exc:
            logger.warning("加载本地向量模型失败，回退 hash embedder: %s", exc)
    if provider in ("chroma", "default"):
        try:
            return ChromaDefaultEmbedder()
        except Exception as exc:
            logger.warning("加载 Chroma 默认向量模型失败，回退 hash embedder: %s", exc)
    return HashEmbedder(dim)


def get_embedder(settings: Settings | None = None) -> Embedder:
    settings = settings or get_settings()
    return _build_embedder(
        settings.embedding_provider,
        settings.embedding_model,
        settings.embedding_dim,
        settings.hf_endpoint,
    )


def reset_embedder() -> None:
    _build_embedder.cache_clear()
