"""
模型工厂：统一对外暴露 get_chat_model / get_embedding_model / get_reranker。

另放一件跨模块共用的模型输出工具：recover_completion——从结构化输出的解析报错里
还原模型原始 JSON（抽取与盲审都要用，不各留一份副本）。
"""

from __future__ import annotations
import json
from typing import Any

import httpx
from functools import lru_cache
from langchain_core.embeddings import Embeddings
from langchain_openai import ChatOpenAI
from pydantic import SecretStr

from backend.app.config import settings


def get_chat_model(
    model: str | None = None,
    temperature: float | None = None,
    enable_thinking: bool | None = None,
    timeout: float | None = None,
) -> ChatOpenAI:
    """DeepSeek 对话模型。抽取消掉 thinking 以控制时延/成本。"""
    return ChatOpenAI(
        model=model or settings.chat_model,
        temperature=settings.chat_temperature if temperature is None else temperature,
        api_key=SecretStr(settings.chat_api_key),
        base_url=settings.deepseek_base_url,
        timeout=timeout,
        extra_body={
            "enable_thinking": (
                settings.chat_enable_thinking
                if enable_thinking is None
                else enable_thinking
            )
        },
    )


class OpenAICompatEmbeddings(Embeddings):
    """OpenAI 兼容 embedding 端点封装；可直接指向本地向量模型。

    本地服务常不需要鉴权；`api_key` 为空时不发送 Authorization 头。
    """

    def __init__(
        self,
        model: str,
        base_url: str,
        api_key: str = "",
        batch_size: int = 10,
    ) -> None:
        self.model = model
        self.api_key = api_key
        self.base_url = base_url.rstrip("/")
        self.batch_size = batch_size

    def _embed(self, texts: list[str]) -> list[list[float]]:
        """调一次 OpenAI 兼容 /embeddings 接口，按 index 排序保证与输入同序。"""
        headers = {"Authorization": f"Bearer {self.api_key}"} if self.api_key else {}
        resp = httpx.post(
            f"{self.base_url}/embeddings",
            headers=headers,
            json={"model": self.model, "input": texts},
            timeout=60.0,
        )
        resp.raise_for_status()
        data = resp.json()["data"]
        ordered = sorted(data, key=lambda item: item["index"])
        return [item["embedding"] for item in ordered]

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        """批量向量化：按 batch_size 分批调 _embed。"""
        results: list[list[float]] = []
        for i in range(0, len(texts), self.batch_size):
            results.extend(self._embed(texts[i : i + self.batch_size]))
        return results

    def embed_query(self, text: str) -> list[float]:
        """单条文本向量化（检索 query / 维度探测用）。"""
        return self._embed([text])[0]


class OpenAICompatReranker:
    """通用 rerank 客户端，适配常见 /rerank 协议。"""

    def __init__(self, model: str, base_url: str, api_key: str = "", timeout: float = 30.0):
        self.model = model
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.timeout = timeout

    def rank(self, query: str, documents: list[str], top_n: int | None = None) -> list[tuple[int, float]]:
        """返回 [(原文档下标, 相关性分)]，按相关性降序。"""
        if not documents:
            return []
        headers = {"Authorization": f"Bearer {self.api_key}"} if self.api_key else {}
        resp = httpx.post(
            f"{self.base_url}/rerank",
            headers=headers,
            json={
                "model": self.model,
                "query": query,
                "documents": documents,
                "top_n": len(documents) if top_n is None else min(top_n, len(documents)),
            },
            timeout=self.timeout,
        )
        resp.raise_for_status()
        data = resp.json()
        results = data.get("results", data if isinstance(data, list) else [])
        ranked: list[tuple[int, float]] = []
        for item in results:
            index = int(item.get("index", -1))
            if 0 <= index < len(documents):
                ranked.append((index, float(item.get("relevance_score", item.get("score", 0.0)))))
        return sorted(ranked, key=lambda item: item[1], reverse=True)


class FlagEmbeddingReranker:
    """进程内本地 rerank，直接使用 HuggingFace 缓存里的 CrossEncoder 模型。"""

    @staticmethod
    def rank(query: str, documents: list[str], top_n: int | None = None) -> list[tuple[int, float]]:
        """调用 FlagReranker，返回 [(原文档下标, 归一化相关性分)]。"""
        if not documents:
            return []
        model = _local_flag_reranker(settings.rerank_model)
        scores = model.compute_score(
            [[query, document] for document in documents],
            normalize=True,
        )
        if not isinstance(scores, list):
            scores = [scores]
        if len(scores) != len(documents):
            raise RuntimeError(
                f"rerank 分数数量不一致：期望 {len(documents)}，实际 {len(scores)}"
            )
        ranked = sorted(
            ((index, float(score)) for index, score in enumerate(scores)),
            key=lambda item: item[1],
            reverse=True,
        )
        return ranked if top_n is None else ranked[:top_n]


@lru_cache(maxsize=1)
def _local_flag_reranker(model_name: str):
    """加载本地 rerank 单例；HuggingFace 已有缓存时不联网。"""
    from FlagEmbedding import FlagReranker

    return FlagReranker(model_name, use_fp16=True)


def get_embedding_model() -> Embeddings:
    """本地向量模型（OpenAI 兼容端点）。"""
    return OpenAICompatEmbeddings(
        model=settings.embedding_model,
        api_key=settings.embedding_api_key,
        base_url=settings.embedding_base_url,
        batch_size=settings.embedding_batch_size,
    )


def get_reranker() -> OpenAICompatReranker | None:
    """按配置返回本地或 HTTP reranker；未配置时返回 None。"""
    if not settings.rerank_ready:
        return None
    if settings.rerank_provider == "local":
        return FlagEmbeddingReranker()
    return OpenAICompatReranker(
        model=settings.rerank_model,
        base_url=settings.rerank_base_url,
        api_key=settings.rerank_api_key,
    )


def check_env_ready() -> dict[str, Any]:
    """供健康检查/冒烟脚本：返回关键配置就绪情况，不抛异常。"""
    return {
        "chat_model": settings.chat_model,
        "chat_api_key_set": bool(settings.chat_api_key),
        "embedding_model": settings.embedding_model,
        "embedding_api_key_set": bool(settings.embedding_api_key),
        "embedding_base_url_set": bool(settings.embedding_base_url),
        "rerank_ready": settings.rerank_ready,
        "qdrant_url": settings.qdrant_url,
        "retrieval_backend": settings.retrieval_backend,
        "database_url_set": bool(settings.database_url),
    }


def recover_completion(exc: Exception) -> dict | None:
    """从 with_structured_output 的解析报错里还原模型原始 JSON。"""
    text = str(exc)
    marker = text.find("completion ")
    if marker < 0:
        return None
    start = text.find("{", marker)
    if start < 0:
        return None
    try:
        raw, _ = json.JSONDecoder().raw_decode(text, start)
    except Exception:  # noqa: BLE001 — 报错文本形态不可控，捞不出来就当没得还原
        return None
    return raw if isinstance(raw, dict) else None
