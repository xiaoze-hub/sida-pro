"""数智参谋的执行轨迹(Agent 内核 P0, 2026-10-20)。

问题: 参谋现在只留「回答文本」。出了「竞价被别名成 strongest」这类事故, 只能翻日志猜;
配方/提示词改好改坏也没有回放依据, 评测全靠人工抽检 18 次。

做法: 每次问答一行 `copilot_runs`, 每步工具调用一行 `copilot_steps`。
三处刻意的克制:
- `result_digest` 只存前 500 字 —— 工具返回里有用户持仓/自选, 全量落库是二次留存;
- **图表快照摘要**只存前 8 位 —— 完整摘要是"本轮凭据", 落库就等于跨轮可复用
  (2026-11-17 审计缺口 2: 工具参数与"摘要 <64hex>"曾被原样写进 copilot_steps);
- 所有写入都吞异常 —— 轨迹是旁路, 绝不能因为记录失败把用户的问题搞挂。

读取侧(回放 UI / 评测集)见 `docs/design/agent-kernel.md` P2。
"""

from __future__ import annotations

import json
import time
import uuid
from contextvars import ContextVar
from datetime import datetime, timezone

import logging

from src.db.session import SessionLocal
from src.core.timezone import db_now_naive

logger = logging.getLogger(__name__)

MAX_ARG_CHARS = 2000
MAX_DIGEST_CHARS = 500
MAX_QUESTION_CHARS = 500


def _clip(text: str | None, limit: int) -> str | None:
    if text is None:
        return None
    s = str(text)
    return s if len(s) <= limit else s[:limit] + "…"


#: 外部（异步执行体 copilot_jobs）已经先建好 run 行时，用它把 run_id 传进来复用。
#: 2026-10-25 生产实测事故：异步提交建了一条 run，`send_message` 里的 _run_tool_loop
#: 又开了一条 —— 同一问题两条记录（一条 0 步的空壳 + 一条有轨迹的），
#: ok_rate / tool_calls / 成本统计全部重复计数。自改造(RST)的度量基础就是轨迹，
#: 重复计数会让任何对照结论失真，所以必须一条执行一条轨迹。
EXTERNAL_RUN_ID: ContextVar[str | None] = ContextVar("copilot_external_run_id", default=None)


class CopilotTrace:
    """一次问答的轨迹句柄；写库失败不影响主链路。"""

    def __init__(
        self,
        *,
        conversation_id: int | None = None,
        user_id: int | None = None,
        recipe: str | None = None,
        question: str | None = None,
        reuse_run_id: str | None = None,
    ) -> None:
        self.run_id = reuse_run_id or str(uuid.uuid4())
        #: 复用外部已建的 run 行时不再 INSERT（否则主键冲突 / 重复计数）
        self._reuse = bool(reuse_run_id)
        self.conversation_id = conversation_id
        self.user_id = user_id
        self.recipe = recipe
        self.question = _clip(question, MAX_QUESTION_CHARS)
        self.sequence = 0
        self.tool_calls = 0
        # 内存里也留一份步骤摘要 —— finish 时据此推断 ok/degraded/error。
        # 不查库的原因: 轨迹写库本身可能失败(旁路), 推断不能依赖它成功。
        self.steps: list[dict] = []
        #: 阶段打点(2026-11-21)。只放观测到的瞬时量: stage/ms/ok。
        #: **刻意不落库**: copilot_runs/copilot_steps 没有阶段列, 迁移不在本次范围;
        #: 结构化低敏日志(copilot.stage)是本轮唯一事实源, 读取侧基线只用 run 级
        #: 墙钟, 不把「没测到」写成 0。
        self.stages: list[dict] = []
        self._started = time.perf_counter()

    # -- 写入 ---------------------------------------------------------------
    def open(self) -> None:
        """落 running 行。失败不抛。

        复用外部 run 行时**不插入**，只把那条 queued 行标成 running ——
        一次执行只能有一条轨迹。
        """
        try:
            from src.db.models import CopilotRun

            db = SessionLocal()
            try:
                if self._reuse:
                    row = db.query(CopilotRun).filter(CopilotRun.run_id == self.run_id).one_or_none()
                    if row is not None:
                        # 取消或心跳接管后不能被迟到的执行体重新开启。
                        db.query(CopilotRun).filter(
                            CopilotRun.run_id == self.run_id,
                            CopilotRun.status.in_(("queued", "running")),
                        ).update({
                            CopilotRun.status: "running",
                            CopilotRun.error: None,
                            CopilotRun.recipe: self.recipe or row.recipe,
                        }, synchronize_session=False)
                        db.commit()
                        return
                    # 行不在了（被清库/回滚）→ 退回正常插入，别把执行搞挂
                db.add(CopilotRun(
                    run_id=self.run_id,
                    conversation_id=self.conversation_id,
                    user_id=self.user_id,
                    recipe=self.recipe,
                    question=self.question,
                    status="running",
                    created_at=db_now_naive(),
                ))
                db.commit()
            finally:
                db.close()
        except Exception as e:  # noqa: BLE001 - 轨迹是旁路, 但必须留痕
            # 2026-10-20 教训: 完全静默会让「表建好了却没数据」无从查起(生产实测踩过)
            logger.warning("[trace] open 写库失败: %s: %s", type(e).__name__, e)
        finally:
            self.mark_stage("run_open")

    def step(
        self,
        tool: str,
        args: dict | None = None,
        *,
        ok: bool = True,
        error: str | None = None,
        result: str | None = None,
        elapsed_ms: int | None = None,
    ) -> None:
        """记一步工具调用。失败不抛。"""
        from src.harness.redaction import redact_step_args, redact_step_result

        # 只有"摘要类工具"(get_chan_structure)的 args/result 才收缩摘要 ——
        # 其它工具结果里的普通哈希不能一起打断(见 redaction 模块头注释)。
        args = redact_step_args(tool, args)
        result = redact_step_result(tool, result)
        self.sequence += 1
        self.tool_calls += 1
        self.steps.append({"tool": str(tool), "ok": bool(ok), "error": error})
        try:
            from src.db.models import CopilotStep

            db = SessionLocal()
            try:
                db.add(CopilotStep(
                    run_id=self.run_id,
                    seq=self.sequence,
                    tool=str(tool)[:64],
                    args=_clip(json.dumps(args or {}, ensure_ascii=False, default=str), MAX_ARG_CHARS),
                    ok=bool(ok),
                    error=_clip(error, 500),
                    result_digest=_clip(result, MAX_DIGEST_CHARS),
                    elapsed_ms=elapsed_ms,
                    created_at=db_now_naive(),
                ))
                db.commit()
            finally:
                db.close()
        except Exception as e:  # noqa: BLE001 - 旁路, 但必须留痕
            logger.warning("[trace] 写库失败: %s: %s", type(e).__name__, e)

    def set_recipe(self, recipe_id: str | None) -> None:
        """路由确定后回写配方 id（内存 + 已落库的 running 行）。失败不抛。"""
        self.recipe = _clip(recipe_id, 48) if recipe_id is not None else None
        try:
            from src.db.models import CopilotRun

            db = SessionLocal()
            try:
                row = db.query(CopilotRun).filter(CopilotRun.run_id == self.run_id).one_or_none()
                if row is not None:
                    row.recipe = self.recipe
                    db.commit()
            finally:
                db.close()
        except Exception as e:  # noqa: BLE001 - 旁路, 但必须留痕
            logger.warning("[trace] 写库失败: %s: %s", type(e).__name__, e)

    def mark_stage(self, name: str, *, ok: bool = True, detail: str | None = None) -> None:
        """记一个阶段耗时(毫秒, 自本轮开始)。

        **低敏契约**: 结构化日志只写 run_id / stage / ms / ok / detail。
        `detail` 只允许放枚举式短标签(如 "degraded"、"timeout"), 不许放用户问题、
        工具参数、持仓或任何可识别个人的内容 —— 这是日志, 不是回放库。

        阶段名截到 32 字符; 本方法永不抛异常(阶段观测不能把问答搞挂)。
        现状: 仅供日志与内存观测。没有阶段列之前**不落库**, 基线不会凭空补阶段。
        """
        try:
            stage = (str(name) if name is not None else "unknown")[:32] or "unknown"
            elapsed_ms = int((time.perf_counter() - self._started) * 1000)
            self.stages.append({"stage": stage, "ms": elapsed_ms, "ok": bool(ok)})
            payload = {
                "run_id": self.run_id,
                "stage": stage,
                "ms": elapsed_ms,
                "ok": bool(ok),
            }
            if detail:
                payload["detail"] = _clip(str(detail), 120)
            logger.info("[copilot.stage] %s", json.dumps(payload, ensure_ascii=False, default=str))
        except Exception as e:  # noqa: BLE001 - 观测是旁路
            logger.debug("[trace] mark_stage 失败(忽略): %s: %s", type(e).__name__, e)

    # -- 状态推断 -----------------------------------------------------------
    def _infer_status(self, status: str, error: str | None) -> tuple[str, str | None]:
        """把「工具全败/部分失败」从 ok 里拆出来, 让治理页看得到失败率。

        规则(调用方显式传非 ok 时不覆盖):
        - 无工具调用 → ok;
        - 全失败 → error;
        - 部分失败 → degraded;
        - 全成功 → ok。
        并把 failed_tools 计数与首个错误写进 error(已有错误保留在前)。
        """
        steps = list(getattr(self, "steps", []) or [])
        total = len(steps)
        failed = [s for s in steps if not s.get("ok")]
        n_failed = len(failed)

        detail: str | None = None
        if n_failed:
            first = failed[0]
            first_err = first.get("error")
            detail = f"failed_tools={n_failed}/{total}"
            if first_err:
                detail += f"; first_error={first.get('tool')}: {first_err}"
            else:
                detail += f"; first_error_tool={first.get('tool')}"

        merged = error
        if detail and detail not in (merged or ""):
            merged = f"{merged} | {detail}" if merged else detail

        if status != "ok":
            return status, merged          # 调用方显式状态优先(timeout/error/degraded)
        if total == 0:
            return ("error" if error else "ok"), merged
        if n_failed == total:
            return "error", merged
        if n_failed:
            return "degraded", merged
        return "ok", merged

    def finish(self, *, status: str = "ok", error: str | None = None) -> None:
        """收尾。ok/error 之外还可能是 degraded（部分工具失败）。"""
        status, error = self._infer_status(status, error)
        elapsed_ms = int((time.perf_counter() - self._started) * 1000)
        # 阶段观测先落日志: 终态推断已完成, 这里只报「这一轮跑到收尾用了多久」。
        self.mark_stage("run_finish", ok=(status == "ok"), detail=status)
        try:
            from src.db.models import CopilotRun

            db = SessionLocal()
            try:
                row = db.query(CopilotRun).filter(CopilotRun.run_id == self.run_id).one_or_none()
                if row is None:
                    db.add(CopilotRun(
                        run_id=self.run_id,
                        conversation_id=self.conversation_id,
                        user_id=self.user_id,
                        recipe=self.recipe,
                        question=self.question,
                        status=status,
                        error=_clip(error, 500),
                        tool_calls=self.tool_calls,
                        elapsed_ms=elapsed_ms,
                        created_at=db_now_naive(),
                        finished_at=db_now_naive(),
                    ))
                else:
                    # 原子限制活跃态：不能把已取消或被接管的任务改回成功。
                    db.query(CopilotRun).filter(
                        CopilotRun.run_id == self.run_id,
                        CopilotRun.status.in_(("queued", "running", "paused")),
                    ).update({
                        CopilotRun.status: status,
                        CopilotRun.recipe: self.recipe,
                        CopilotRun.error: _clip(error, 500),
                        CopilotRun.tool_calls: self.tool_calls,
                        CopilotRun.elapsed_ms: elapsed_ms,
                        CopilotRun.finished_at: db_now_naive(),
                    }, synchronize_session=False)
                db.commit()
            finally:
                db.close()
        except Exception as e:  # noqa: BLE001 - 旁路, 但必须留痕
            logger.warning("[trace] 写库失败: %s: %s", type(e).__name__, e)


def start_copilot_run(
    *,
    conversation_id: int | None = None,
    user_id: int | None = None,
    recipe: str | None = None,
    question: str | None = None,
) -> CopilotTrace | None:
    """开一条轨迹。任何异常都返回 None，调用方按"没有轨迹"继续跑。"""
    try:
        trace = CopilotTrace(
            conversation_id=conversation_id,
            user_id=user_id,
            recipe=recipe,
            question=question,
            reuse_run_id=EXTERNAL_RUN_ID.get(),
        )
        trace.open()
        return trace
    except Exception:  # noqa: BLE001
        return None


def set_recipe(trace: CopilotTrace | None, recipe_id: str | None) -> None:
    """路由确定后把本轮命中的配方 id 回写进轨迹(内存 + 已落库的 running 行)。

    单列成模块函数而不是只留方法: 调用点(chat.py)在路由之后手里是
    `trace | None`, 这里统一吞掉 None 与写失败 —— 轨迹是旁路, 不能因为
    「记配方」把用户的问题搞挂。

    2026-12-12 (P0b 埋点): 同一处把「本轮任务」绑到 LLM 归因上下文
    (`llm_context.task = recipe:<id>`, reason=route), 于是本次请求内后续所有
    LLM 调用都在 `llm_usage_attribution` 日志里带得出"为了哪个配方花的 token"。
    没配方(trace 为 None 或 recipe_id 空)时回落 task=chat —— 不编造任务。
    请求级 contextvar 随任务结束销毁, 因此不 unbind(与 bind_chat 用法一致)。
    """
    try:
        from src.core.llm_context import bind_task

        bind_task(task=(f"recipe:{recipe_id}" if recipe_id else "chat"), reason="route")
    except Exception as e:  # noqa: BLE001 - 归因是旁路
        logger.debug("[trace] LLM 任务归因绑定失败(忽略): %s: %s", type(e).__name__, e)
    if trace is None:
        return
    try:
        trace.set_recipe(recipe_id)
    except Exception as e:  # noqa: BLE001 - 旁路, 但必须留痕
        logger.warning("[trace] set_recipe 失败(忽略): %s: %s", type(e).__name__, e)


def finish_copilot_run(trace: CopilotTrace | None, *, status: str = "ok", error: str | None = None) -> None:
    """收尾并把状态分类: 全败 error / 部分失败 degraded / 全成 ok。

    调用方只交代「自己知道的」状态; 工具层的成败由 trace.steps 说话。
    显式传了非 ok(timeout/error/degraded)的调用方不覆盖 —— 那通常是更上游、
    更准确的判断, 不该被工具成败降级掉。
    """
    if trace is None:
        return
    try:
        # 与 finish() 内部那次推断等价且幂等(status 已非 ok 直接早返回,
        # error 里已有的 detail 不会重复追加), 这里显式做一次是为了让
        # 「按 steps 推断」这个契约落在对外入口上, 调用方不必知道 finish 的实现。
        status, error = trace._infer_status(status, error)
        trace.finish(status=status, error=error)
    except Exception:  # noqa: BLE001
        pass


def bind_llm_context(user, trace) -> None:
    """把本轮 user_id/run_id 绑到 contextvar，供 ai_client 写 llm_usage 时归因（P3）。

    吞掉所有异常：归因失败绝不能影响问答。不 unbind —— 请求任务结束上下文即销毁。
    """
    try:
        from src.core.llm_context import bind_chat

        bind_chat(
            user_id=getattr(user, "id", None),
            run_id=(getattr(trace, "run_id", None) if trace is not None else None),
        )
    except Exception:  # noqa: BLE001
        logger.debug("LLM 归因绑定失败(忽略)", exc_info=True)
