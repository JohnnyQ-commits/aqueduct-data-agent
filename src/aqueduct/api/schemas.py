"""API 契约单一事实源 — 前端 frontend/src/types 手工对齐本文件。

字段量小，不引 OpenAPI 代码生成；改这里 = 改契约，必须同步前端类型。
"""

from __future__ import annotations

from pydantic import BaseModel, Field


class RunSummary(BaseModel):
    """运行列表条目：历史条目扫盘派生，运行中条目来自内存 session。"""

    name: str
    title: str = ""  # 业务标题（恢复自需求首 H1；空=回退 name）
    digest: str = ""  # 需求摘要首行（列表卡片第二行；空=不展示）
    status: str  # waiting_confirm | running | completed | failed | halted
    created_at: str  # ISO 8601（UTC）
    artifact_count: int
    artifacts: list[str] = []  # 交付物文件名（详情页直接用，省一个端点）
    duration_seconds: float | None = None  # task log 首尾时间戳差（未知=None）
    phase_durations: dict[str, float] = {}  # 各阶段耗时（phase=N 首尾差）
    current: bool = False  # 是否内存中的当前运行


class RunAccepted(BaseModel):
    name: str


class ConfirmQuestion(BaseModel):
    summary: str
    questions: list[str] = []


class RunResult(BaseModel):
    success: bool
    halted: bool
    errors: list[str] = []
    degradations: list[str] = []
    artifacts: list[str] = []  # 文件名列表


class CurrentRun(BaseModel):
    exists: bool
    name: str = ""  # 当前运行的运行名（前端详情页用它判断 live vs 历史）
    status: str = "idle"  # idle | running | waiting_confirm | done | failed | halted
    idx: int = 0
    duration_seconds: float | None = None
    requirement: str = ""  # 提交的需求原文（详情页"需求原文"面板）
    confirm: ConfirmQuestion | None = None
    result: RunResult | None = None


class LogTail(BaseModel):
    """task log 尾部行（实时日志面板数据源，按行读取防大文件全量载入）。"""

    lines: list[str] = []


class RunRequest(BaseModel):
    requirement: str = Field(min_length=1, description="需求文档全文（markdown）")
    name: str | None = Field(default=None, description="运行名，缺省从需求首标题派生")


class ConfirmPayload(BaseModel):
    action: str = Field(pattern="^(continue|stop|skip)$")
    answers: list[str] = Field(
        default=[],
        description="按位置对齐 questions，空串=未答，勿压缩数组（跳答某题时占位）",
    )


class ConfirmAck(BaseModel):
    accepted: bool


class LineageField(BaseModel):
    target_field: str
    sources: list[dict] = []  # [{table, field}]


class LineagePayload(BaseModel):
    target_table: str
    source_tables: list[str] = []
    field_lineage: list[LineageField] = []
