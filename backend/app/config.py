"""
从 `.env` 读密钥和端点；`Settings` 类集中管理 DeepSeek 对话模型、本地 embedding/rerank、
Qdrant、MySQL 和检索后端；健康检查用它报告配置就绪状态。
"""

from pathlib import Path
from dotenv import load_dotenv
from typing import Literal

# 仓库根目录 = backend/app/config.py 向上 2 级（app -> backend -> 仓库根）
BASE_DIR = Path(__file__).resolve().parents[2]
load_dotenv(BASE_DIR / ".env")

from pydantic_settings import BaseSettings, SettingsConfigDict  

class Settings(BaseSettings):
    """集中管理 .env 配置。未设置的键留空，由 /api/health 报告，不在启动时崩溃。"""

    model_config = SettingsConfigDict(
        env_file=BASE_DIR / ".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # ---- 对话模型：DeepSeek 官方 OpenAI 兼容接口 ----
    deepseek_api_key: str = ""
    deepseek_base_url: str = "https://api.deepseek.com/v1"
    chat_model: str = "deepseek-flash"
    chat_temperature: float = 0.1
    chat_enable_thinking: bool = False  # False=关闭 DeepSeek thinking，控制抽取时延与成本
    # 服务端审核并发度（同时送审的合同份数）
    # 默认 2 起步，稳妥后可试 3~5（env: REVIEW_WORKERS）
    review_workers: int = 2

    # ---- 向量模型：本地 OpenAI 兼容 embedding 服务 ----
    embedding_api_key: str = ""
    embedding_base_url: str = ""
    embedding_model: str = ""
    embedding_dim: int = 1024
    embedding_batch_size: int = 10  # 本地服务批量上限，可按部署调整
    rerank_provider: Literal["local", "http"] = "local"
    rerank_api_key: str = ""
    rerank_base_url: str = ""
    rerank_model: str = ""
    rerank_top_pool: int = 10  # rerank 前，每路召回/RRF 融合的候选池大小

    # ---- 向量库 / 数据库 ----
    qdrant_url: str = "http://127.0.0.1:6333"
    qdrant_api_key: str = ""
    qdrant_collection: str = "contract_policies"
    qdrant_regulation_collection: str = "contract_regulations"  # 法规库集合（平台化第二数据源）
    qdrant_case_collection: str = "contract_cases"  # 案例库集合（平台化第三数据源）
    database_url: str = ""  # MySQL

    # ---- 检索后端：Qdrant 不可用时自动退回内存----
    retrieval_backend: Literal["auto", "qdrant", "memory"] = "auto"  
    # 检索模式：hybrid=向量+BM25 经 RRF 融合（默认，报告引用更稳）/ vector=仅向量（回退对比用）
    retrieval_mode: Literal["hybrid", "vector"] = "hybrid"

    @property
    def chat_api_key(self) -> str:
        """DeepSeek 对话模型密钥。"""
        return self.deepseek_api_key

    @property
    def rerank_ready(self) -> bool:
        """rerank 配置是否可用：本地模型看模型名，HTTP 服务看地址+模型名。"""
        if self.rerank_provider == "local":
            return bool(self.rerank_model)
        return bool(self.rerank_base_url and self.rerank_model)

    @property
    def embedding_ready(self) -> bool:
        """本地 embedding 服务是否已配置到可发起调用的程度。"""
        return bool(self.embedding_base_url and self.embedding_model)

    @property
    def env_ready(self) -> dict:
        """供健康检查报告：哪些关键配置缺失。"""
        return {
            "chat_api_key_set": bool(self.chat_api_key),
            "embedding_api_key_set": bool(self.embedding_api_key),
            "embedding_ready": self.embedding_ready,
            "embedding_base_url_set": bool(self.embedding_base_url),
            "embedding_model_set": bool(self.embedding_model),
            "rerank_ready": self.rerank_ready,
            "qdrant_url": self.qdrant_url,
            "retrieval_backend": self.retrieval_backend,
            "database_url_set": bool(self.database_url),  # MySQL 持久化是否配置
        }


settings = Settings()
