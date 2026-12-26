"""应用运行时上下文（依赖注入容器）。"""
from __future__ import annotations

from dataclasses import dataclass

from app.agent.intent import HybridIntentClassifier
from app.agent.orchestrator import Orchestrator
from app.auth.service import AuthService
from app.cache.semantic_cache import SemanticCache
from app.core.config import Settings
from app.core.limits import AsyncRWLock, ConcurrencyGate, TokenBucketRateLimiter
from app.db.executor import SQLExecutor
from app.db.schema import SchemaCatalog
from app.db.schema_index import SchemaIndex
from app.db.versions import VersionManager
from app.llm.service import LLMService
from app.rag.knowledge_base import KnowledgeBase
from app.text2sql.generator import SQLGenerator
from app.text2sql.optimizer import SQLOptimizer
from app.text2sql.templates import TemplateRegistry, TemplateSelector
from app.vector.embeddings import Embedder
from app.vector.store import VectorStore
from app.write.actions import WriteRegistry
from app.write.service import WriteService


@dataclass
class AppContext:
    settings: Settings
    llm: LLMService
    store: VectorStore
    embedder: Embedder
    catalog: SchemaCatalog
    schema_index: SchemaIndex
    knowledge: KnowledgeBase
    cache: SemanticCache
    executor: SQLExecutor
    optimizer: SQLOptimizer
    generator: SQLGenerator
    templates: TemplateRegistry
    template_selector: TemplateSelector
    auth: AuthService
    version_manager: VersionManager
    rw_lock: AsyncRWLock
    write_registry: WriteRegistry
    write_service: WriteService
    classifier: HybridIntentClassifier
    limiter: TokenBucketRateLimiter
    gate: ConcurrencyGate
    orchestrator: Orchestrator
