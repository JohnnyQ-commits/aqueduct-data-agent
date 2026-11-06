"""配置管理 — 基于 pydantic-settings 的环境变量配置。

所有配置通过 `AQUEDUCT_` 前缀的环境变量加载，
支持可选的 .env 文件。

兼容 Anthropic 官方变量名（ANTHROPIC_DEFAULT_HAIKU_MODEL 等），
后续接入其他厂商时只需在 _FALLBACK_VAR_MAP 中追加映射。

用法:
    from aqueduct.config.settings import get_settings

    settings = get_settings()
    print(settings.knowledge_dir)  # 知识目录路径
"""

from __future__ import annotations

import logging
import os
from functools import lru_cache
from pathlib import Path

from pydantic import Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

logger = logging.getLogger(__name__)


def _find_project_root() -> Path:
    """查找项目根目录。

    策略：从当前文件向上搜索，找到包含 pyproject.toml 的目录。
    如未找到，回退到固定层级（src/aqueduct/config/settings.py → 上溯 4 级）。
    """
    # 从当前文件向上搜索 pyproject.toml
    current = Path(__file__).resolve().parent
    for _ in range(10):  # 最多向上 10 级
        if (current / "pyproject.toml").exists():
            return current
        parent = current.parent
        if parent == current:  # 到达文件系统根目录
            break
        current = parent
    # 回退：固定层级
    return Path(__file__).resolve().parent.parent.parent.parent


_PROJECT_ROOT = _find_project_root()

# 第三方变量名 → AQUEDUCT_ 字段名映射（兼容 Anthropic 官方变量名）
# 后续接入 Codex / DeepSeek / 千问等厂商时，在此追加映射即可
_FALLBACK_VAR_MAP: dict[str, str] = {
    "ANTHROPIC_DEFAULT_HAIKU_MODEL": "default_analysis_model",
    "ANTHROPIC_DEFAULT_SONNET_MODEL": "default_medium_model",
    "ANTHROPIC_DEFAULT_OPUS_MODEL": "default_heavy_model",
}


class Settings(BaseSettings):
    """Aqueduct 应用配置。

    所有字段均可通过环境变量覆盖：
        AQUEDUCT_KNOWLEDGE_DIR=/path/to/knowledge
        AQUEDUCT_LOG_LEVEL=DEBUG
        等。
    """

    model_config = SettingsConfigDict(
        env_prefix="AQUEDUCT_",  # 环境变量前缀
        env_file=str(_PROJECT_ROOT / ".env"),  # 从项目根目录解析 .env
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # === 项目根目录 ===

    project_root: Path = Field(
        default=_PROJECT_ROOT,
        description="项目根目录，其他相对路径基于此解析。",
    )

    # === 目录配置 ===

    knowledge_dir: Path = Field(
        default=Path("knowledge/domains"),
        description="静态业务域本体目录（示例域，提交到 git）。支持域目录模式和扁平模式。",
    )

    dynamic_knowledge_dir: Path = Field(
        default=Path("internal/knowledge"),
        description="动态业务域本体目录（运行时生成，gitignored）。Phase 6 知识回流写入此目录。",
    )

    prompt_dir: Path = Field(
        default=Path("src/aqueduct/skills/prompt"),
        description="Skill Prompt 模板目录（.tpl.md 文件）。",
    )

    output_dir: Path = Field(
        default=Path("output"),
        description="生成产物默认输出目录。",
    )

    workspace_dir: Path = Field(
        default=Path("workspace"),
        description="工作目录，存放输入需求文档和全流程输出物。",
    )

    # === 日志配置 ===

    log_level: str = Field(
        default="INFO",
        description="日志级别：DEBUG / INFO / WARNING / ERROR。",
    )

    log_format: str = Field(
        default="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        description="日志消息格式。",
    )

    # === LLM 配置 ===

    default_analysis_model: str = Field(
        default="claude-haiku-4-5-20251001",
        description="轻量分析任务模型（Haiku 档）。可通过环境变量 AQUEDUCT_DEFAULT_ANALYSIS_MODEL 覆盖。",
    )

    default_medium_model: str = Field(
        default="claude-sonnet-4-6-20250514",
        description="中等生成任务模型（Sonnet 档）。可通过环境变量 AQUEDUCT_DEFAULT_MEDIUM_MODEL 覆盖。",
    )

    default_heavy_model: str = Field(
        default="claude-opus-4-7-20250514",
        description="重度生成任务模型（Opus 档）。可通过环境变量 AQUEDUCT_DEFAULT_HEAVY_MODEL 覆盖。",
    )

    # === 工作流配置 ===

    max_workflow_steps: int = Field(
        default=20,
        description="工作流 DAG 最大步数。",
    )

    workflow_timeout_seconds: int = Field(
        default=3600,
        description="工作流最大执行时间（秒）。",
    )

    max_fix_iterations: int = Field(
        default=3,
        description=(
            "审查→修复循环最大迭代次数。converge-20261103 实录：C4→C2→C1 "
            "收敛中 halt——2 轮烧完时只剩 1 个 Critical，第 3 轮就能活过来。"
        ),
    )

    review_parse_oracle: bool = Field(
        default=True,
        description=(
            "审查语法声称的机械 oracle 改判开关（Phase 4.5，第二十一刀）。"
            "LLM 审查的语法残缺类 Critical 先过 sqlglot 解析，解析干净即"
            "降级 Confirm（疑似审查幻觉）。False 时审查发现照旧处理。"
        ),
    )

    review_enforce: bool = Field(
        default=True,
        description=(
            "审查门禁开关（Phase 4.5）。False 时审查发现仅记录（进 _review_issues"
            " 供记分卡呈现），不触发修复循环、不 halt——评估基线快速通过模式。"
            "注意 max_fix_iterations=0 不是旁路：那是首轮 Critical 即 halt。"
        ),
    )

    auto_resume_attempts: int = Field(
        default=1,
        description=(
            "管道失败后自动断点续跑次数（0=关闭）。降级收尾（success=False 且未 halt）"
            "且存在干净 checkpoint 前缀时，自动带 resume 重启、只重跑降级部分"
            "（网关停摆窗实录：全量 45min 损失 → 续跑仅 ~12min）。防确定性缺陷"
            "空转：新尝试的前缀无增长即提前停止。首 Phase 降级（无前缀可复用）"
            "和 halt（用户终止）不自动续跑。"
        ),
    )

    sql_self_fix_rounds: int = Field(
        default=1,
        description=(
            "Phase 4 生成自检轮数（TODO-8，0=关闭）。sql_gen 后本地 linter 发现"
            "ERROR 级违规时，在生成端就地调用 sql_fix 自修正（与审查侧修复同一"
            "提示词契约）——linter Critical 若留到审查侧，需支付 review→fix→"
            "re-review 两轮审查（~26min）的完整回环，就地修复只花一次 sql_fix。"
            "修复必须让 ERROR 数严格下降才接受，否则回退原 SQL；修不动保持原状，"
            "审查侧现场复检门禁照常兜底。"
        ),
    )

    # === LLM 重试配置 ===

    llm_backend: str = Field(
        default="auto",
        description=(
            "LLM 后端强制选择：auto（自动探测，有 claude CLI 时优先 CLI）/ "
            "sdk（Anthropic SDK 直连，流式 + 真实 token 统计）/ cli（claude-cli 别名）/ "
            "claude-cli（子进程代理）。"
        ),
    )

    llm_max_retries: int = Field(
        default=2,
        description="LLM 调用超时后最大重试次数（指数退避）。",
    )

    llm_timeout_seconds: int = Field(
        default=900,
        description="单次 LLM 调用超时时间（秒）。长输出任务（doc_gen/sql_gen）建议 ≥ 900。",
    )

    llm_cli_effort: str = Field(
        default="",
        description=(
            "CLI 后端 claude 调用追加的 --effort 思考档位（low / high / max），"
            "空串=不下发该参数（官方 CLI 默认行为）。始终思考的推理模型网关侧"
            "拒绝 thinking-off 请求（400 该模型始终思考），且思考预算在大 prompt"
            " 下被网关忽略（实测 80k prompt + budget 8192 仍烧 ~24k tokens 思考）——"
            "--effort 是唯一服务端限思考通道。注意 medium 档网关不认（400），"
            "仅 low / high / max 有效。"
        ),
    )

    llm_cli_effort_by_task: dict[str, str] = Field(
        default_factory=dict,
        description=(
            "CLI 后端 effort 按任务分档覆盖（去模板化 P2），JSON 映射 "
            "task_type → 档位（low / high / max）："
            'AQUEDUCT_LLM_CLI_EFFORT_BY_TASK=\'{"design_ddl": "high"}\'。'
            "重判断任务（design_ddl/sql_gen）与轻量任务共用全局单值只能齐涨齐跌；"
            "budget_tokens 大 prompt 被网关忽略，effort 是唯一通道。"
            "未列出的任务回退 llm_cli_effort 全局单值；空默认行为与全局单值一致。"
        ),
    )

    llm_thinking_budget_tokens: int = Field(
        default=0,
        description=(
            "SDK 后端思考预算（token 数），0 表示不发送该参数。"
            "始终思考的推理模型（如 glm-5.3）默认档思考量大：实测同一任务无预算 17.7s、"
            "预算 1024 时 4.4s，且无预算时思考可能烧光 max_tokens 导致正文为空。"
            "注意：仅 SDK 后端生效；官方 API 非思考模型保持 0。"
        ),
    )

    llm_thinking_budget_by_task: dict[str, int] = Field(
        default_factory=dict,
        description=(
            "思考预算按任务分档覆盖（PERF-8），JSON 映射 task_type → token 数："
            'AQUEDUCT_LLM_THINKING_BUDGET_BY_TASK=\'{"sql_gen": 20000, "summarize": 1024}\'。'
            "未列出的任务回退 llm_thinking_budget_tokens 全局单值；映射值 0 = 该任务"
            "不发思考参数。空默认（不设置）行为与全局单值完全一致。"
        ),
    )

    llm_spiral_abort_tokens: int = Field(
        default=24000,
        description=(
            "SDK 流式思考螺旋提前中止阈值（累计 output_tokens），0 表示关闭。"
            "始终思考的模型可能陷入只思考不出正文的螺旋并烧光 max_tokens"
            "（实测 32768 烧光、1014s 空响应）。"
            "标定（2026-09-01 v3/v4 对照实锤）：健康深度思考分布 3600~22000"
            "（design_ddl ~17000 / sql_gen ~19000 / sql_review ~22000），"
            "12000 会误杀全部重生成任务；思考超 ~24000 后 max_tokens=32768 "
            "里正文空间已不足、结构性注定失败，24000 ≈ '还有救'的边界。"
            "双信号取大者：message_delta 累计 output_tokens（网关仅流末尾发送）"
            "+ 本地 thinking_delta 字符估算；超阈值仍无正文即中止，"
            "返回空内容交由上层空响应重试（螺旋非确定，重试即重新掷骰子）。"
        ),
    )

    llm_max_context_tokens: int = Field(
        default=200_000,
        description="LLM 上下文窗口最大 token 数。超过此值触发自动截断。",
    )

    # === 外部 SQL 输入 ===

    external_sql_path: str = Field(
        default="",
        description="外部 SQL 文件路径。非空时 Phase 4 跳过 LLM 生成，直接读取该文件。",
    )

    # === 校验配置 ===

    sql_max_file_size_kb: int = Field(
        default=512,
        description="SQL 文件最大尺寸（KB）。",
    )

    allowed_sql_extensions: list[str] = Field(
        default=[".sql"],
        description="允许的 SQL 文件扩展名。",
    )

    # === 执行配置 ===

    execution_enabled: bool = Field(
        default=True,
        description="是否启用 SQL 执行能力（DQC 验证）。True=有 DP_* 配置就执行，False=强制不执行。",
    )

    execution_timeout_seconds: int = Field(
        default=300,
        description="单条 SQL 执行超时时间（秒）。",
    )

    execution_max_rows: int = Field(
        default=1000,
        description="SQL 执行最大返回行数。",
    )

    # === 平台声明（开源通用化） ===

    platform: str = Field(
        default="auto",
        description=(
            "平台适配器声明（开源通用化）：none=强制离线（零平台能力，管道以本地校验降级"
            "运行——Phase1 静态分析 / Phase4 本地校验 / Phase5 SQL 供手工执行）；"
            "auto=自动探测（MCP 已配置→表结构元数据，execution_enabled=True→SQL 执行与 "
            "DQC 执行——与既有各触点门控 1:1 对齐，零行为变化）；bdp=清单驱动（包内 "
            "bdp_manifest.json 声明 capability→transport，transport 就绪探针判定实际能力"
            "——dp-cookie-http 探 DP_* 凭证可解析（os.environ 优先、.env 回退），"
            "凭证缺失时不声明能力，门禁跳过而非执行时报错）。"
        ),
    )

    def __init__(self, **data):
        """注入第三方环境变量 fallback。

        pydantic-settings 的 mode="before" validator 执行时默认值已填充，
        无法区分"用户设置"与"硬编码默认值"。改为在 __init__ 中提前注入：
        当 AQUEDUCT_ 前缀的环境变量未设置（os.environ 和 .env 中均无）时，
        从 _FALLBACK_VAR_MAP 中读取第三方变量名注入 os.environ。

        后续接入 Codex / DeepSeek / 千问等厂商时，只需在 _FALLBACK_VAR_MAP
        中追加映射即可。
        """
        self._inject_fallback_env_vars()
        super().__init__(**data)

    @classmethod
    def _inject_fallback_env_vars(cls) -> None:
        """将 _FALLBACK_VAR_MAP 中的第三方变量注入 os.environ。

        仅当 AQUEDUCT_ 前缀对应的字段未被设置时（os.environ 中无对应变量）才注入，
        不覆盖已有值。
        """
        for env_key, field_name in _FALLBACK_VAR_MAP.items():
            aqueduct_key = f"AQUEDUCT_{field_name.upper()}"
            if aqueduct_key not in os.environ and env_key in os.environ:
                os.environ[aqueduct_key] = os.environ[env_key]

    @model_validator(mode="after")
    def _resolve_paths(self) -> Settings:
        """将相对路径解析为基于 project_root 的绝对路径。"""
        root = self.project_root
        for field_name in (
            "knowledge_dir",
            "dynamic_knowledge_dir",
            "prompt_dir",
            "output_dir",
            "workspace_dir",
        ):
            path: Path = getattr(self, field_name)
            if not path.is_absolute():
                setattr(self, field_name, root / path)
        return self

    @model_validator(mode="after")
    def _validate_config(self) -> Settings:
        """配置合法性校验。"""
        from ..exceptions import ConfigError

        # 校验日志级别
        valid_levels = {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}
        if self.log_level.upper() not in valid_levels:
            raise ConfigError(
                f"无效的日志级别: {self.log_level!r}，可选值: {', '.join(sorted(valid_levels))}"
            )

        # 校验执行参数
        if self.execution_max_rows <= 0:
            raise ConfigError(f"execution_max_rows 必须为正整数，当前值: {self.execution_max_rows}")
        if self.execution_timeout_seconds <= 0:
            raise ConfigError(
                f"execution_timeout_seconds 必须为正数，当前值: {self.execution_timeout_seconds}"
            )

        # 校验平台声明（fail fast：配置错误不带病运行）
        valid_platforms = {"none", "auto", "bdp"}
        if (self.platform or "auto").strip().lower() not in valid_platforms:
            raise ConfigError(f"无效的 platform 声明: {self.platform!r}，可选: none / auto / bdp")

        return self

    @model_validator(mode="after")
    def _warn_empty_models(self) -> Settings:
        """模型 ID 为空时发出警告。"""
        empty = []
        for name in ("default_analysis_model", "default_medium_model", "default_heavy_model"):
            if not getattr(self, name):
                empty.append(name)
        if empty:
            logger.warning(
                "以下 LLM 模型配置为空，将使用 ClaudeLLM 默认值: %s",
                ", ".join(empty),
            )
        return self

    def thinking_budget_for(self, task_type: str) -> int:
        """PERF-8: 解析任务的思考预算——按任务分档覆盖优先，未列出回退全局单值。"""
        return self.llm_thinking_budget_by_task.get(task_type, self.llm_thinking_budget_tokens)

    def cli_effort_for(self, task_type: str) -> str:
        """去模板化 P2: 解析任务的 CLI effort 档位——任务覆盖 > 全局回退。

        仅认 low / high / max（medium 档网关 400，见网关三硬结论），
        非法值（含大小写变体）视为未配置——宁可不发参数也不发会被
        网关拒收的档位。
        """
        valid = {"low", "high", "max"}
        task_effort = self.llm_cli_effort_by_task.get(task_type, "").strip().lower()
        if task_effort in valid:
            return task_effort
        global_effort = (self.llm_cli_effort or "").strip().lower()
        return global_effort if global_effort in valid else ""


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """获取缓存的配置实例。

    调用 `get_settings.cache_clear()` 可重新从环境变量加载。
    """
    return Settings()
