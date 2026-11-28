"""fedgraph — Hermes 联邦知识图谱的 clean-room 参考实现。

单一 sqlite 文件 + namespace 联邦分区 + 每轮 pre_llm_call 注入 +
后台 weaver 候选台账 + 纠错闭环。纯标准库，零运行时依赖。

本包不是 Hermes 生产数据的复制：schema 与设计被提炼，真实用户内容一个字
也不包含。数据库路径永远由调用方传入。
"""

__version__ = "1.0.0"

from .schema import SCHEMA_VERSION, initialize_database
from .graph import (
    DEFAULT_READ_NAMESPACES,
    EDGE_TYPES,
    LIVE_STATUSES,
    NODE_KINDS,
    SHARED_CORE_KINDS,
    STATUSES,
    Edge,
    FederatedGraph,
    Namespace,
    Node,
)
from .inject import BACKEND_ROLES, InjectionAssembler, bound_text, execution_discipline, pre_llm_call, user_model_projection
from .weaver import (
    WeaverCandidate,
    accept_candidate,
    build_extraction_job,
    list_candidates,
    persist_candidates,
    reject_candidate,
)
from .feedback import consume_feedback, list_open_feedback, report_error, submit_feedback

__all__ = [
    "__version__",
    "SCHEMA_VERSION",
    "initialize_database",
    "DEFAULT_READ_NAMESPACES",
    "EDGE_TYPES",
    "LIVE_STATUSES",
    "NODE_KINDS",
    "SHARED_CORE_KINDS",
    "STATUSES",
    "Edge",
    "FederatedGraph",
    "Namespace",
    "Node",
    "InjectionAssembler",
    "BACKEND_ROLES",
    "bound_text",
    "execution_discipline",
    "pre_llm_call",
    "user_model_projection",
    "WeaverCandidate",
    "accept_candidate",
    "build_extraction_job",
    "list_candidates",
    "persist_candidates",
    "reject_candidate",
    "consume_feedback",
    "list_open_feedback",
    "report_error",
    "submit_feedback",
]
