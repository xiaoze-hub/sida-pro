"""技能网关「业务有效性」判定(2026-12-12, P0b 埋点)。

## 为什么需要这个模块

`POST /api/skills/{name}/run` 此前只有 HTTP 200 / 500 两种结局, 但多数 handler 的失败是
**软失败**: 上游超时、无数据、解析失败都返回一段说明文本 + HTTP 200。后果有三:
  1. 调用方看到 200 就以为"拿到数据了";
  2. 日志里没有"这次是没数据, 还是上游挂了"的证据, 排障只能看正文;
  3. 用量统计把 `no_data` 算成成功调用, 可用性被高估。

## 口径(写死在这里, 由测试钉住)

- `technical_ok`: 请求走通、handler 没抛异常(HTTP 层成功);
- `effective`: **唯一**的"拿到有效数据"判据 = `status == "ok"`;
- 其余状态都属于"技术成功但业务没有有效数据"(或技术上失败)。

HTTP 200 只说明 `technical_ok`, **不再**等价于 `effective`。

状态取值固定六种(`ALL_STATUSES`), 与 P0b 的口径一一对应:

    ok                有效数据
    no_data           无数据(空结果/暂无/上游回空)
    upstream_timeout  上游超时
    parse_failed      解析失败
    forbidden         权限拒绝(档位/凭证/越权)
    unknown           未知(证据不足; 不知道就不猜)

## 判定原则: 只认显式标记, 证据不足标 unknown

handler 的措辞是既有的、可核对的约定(`...获取失败: ...`、`暂无...`、`无数据，不猜。`),
异常类型也是确定的; 本模块不做语义猜测 —— 把"没数据"写成"有数据"比标 unknown 更糟。

标记只在输出**前 `_HEAD_SCAN` 字符**内匹配: 失败/无数据的说明总在开头, 而长文本
(资讯列表/研报摘要/公告正文)里出现"超时""暂无"这类词属于数据内容, 不能当成失败。

本模块是**纯函数**, 不碰 DB / 网络 / 缓存 / 时钟, 便于在任一进程内单测。
"""

from __future__ import annotations

import asyncio
import json
import re
from dataclasses import dataclass
from typing import Any, Iterable

STATUS_OK = "ok"
STATUS_NO_DATA = "no_data"
STATUS_UPSTREAM_TIMEOUT = "upstream_timeout"
STATUS_PARSE_ERROR = "parse_failed"
STATUS_FORBIDDEN = "forbidden"
STATUS_UNKNOWN = "unknown"

#: 固定六态 —— 对外字段/日志/统计都只认这六个, 不自造第七个。
ALL_STATUSES: tuple[str, ...] = (
    STATUS_OK,
    STATUS_NO_DATA,
    STATUS_UPSTREAM_TIMEOUT,
    STATUS_PARSE_ERROR,
    STATUS_FORBIDDEN,
    STATUS_UNKNOWN,
)

#: 中文标签(前端/文档直接展示; 与 ALL_STATUSES 同序)。
LABELS: dict[str, str] = {
    STATUS_OK: "有效数据",
    STATUS_NO_DATA: "无数据",
    STATUS_UPSTREAM_TIMEOUT: "上游超时",
    STATUS_PARSE_ERROR: "解析失败",
    STATUS_FORBIDDEN: "权限拒绝",
    STATUS_UNKNOWN: "未知",
}

#: 需要人工关注的态(日志用 WARNING 级别; no_data 是正常业务态, 用 INFO)。
ATTENTION_STATUSES = frozenset({STATUS_UPSTREAM_TIMEOUT, STATUS_PARSE_ERROR, STATUS_FORBIDDEN})

#: 只看输出前 N 字符找失败/无数据标记 —— 见模块 docstring 最后一段。
_HEAD_SCAN = 200

#: 去掉 `[数据源: xxx]` 这类前缀后, 实质内容少于该长度视为"没有数据"。
_MIN_EFFECTIVE_CHARS = 4

# 标记表: 取值全部来自现有 handler 的真实措辞(逐条 grep 过), 不臆造。
_FAILURE_MARKERS = (
    "获取失败",
    "查询失败",
    "读取失败",
    "调用失败",
    "执行失败",
    "请求失败",
    "接口异常",
    "返回异常",
)
_TIMEOUT_MARKERS = (
    "超时",
    "timeout",
    "Timeout",
    "timed out",
    "Timed out",
    "ReadTimeout",
    "ConnectTimeout",
)
_PARSE_MARKERS = (
    "解析失败",
    "JSONDecodeError",
    "Expecting value",
    "Expecting ',' delimiter",
    "Unterminated string",
    "UnicodeDecodeError",
    "格式错误",
    "无法解析",
    "不是合法 JSON",
)
_FORBIDDEN_MARKERS = (
    "无权限",
    "权限不足",
    "权限拒绝",
    "未授权",
    "forbidden",
    "Forbidden",
    "PRO_REQUIRED",
)
#: 注意: 刻意不收裸 "403"/"500" —— 行情/研报正文里的数字会被误判。
_NO_DATA_MARKERS = (
    "无数据",
    "暂无",
    "没有数据",
    "未获取到",
    # 2026-12-12 真实上游样本抽查补充: get_stock_quote 取不到数据时开头是
    # 「未能获取 CN:600519 的行情数据。 口径：取不到（库无新鲜快照 / 实时源不可用）」,
    # 原标记表漏了这两句 → 被误判成 ok。两句都只在前 200 字符内生效。
    "未能获取",
    "取不到",
    "无法获取",
    "无记录",
    "无结果",
    "数据缺失",
    "未返回数据",
    "数据源未就绪",
    "不猜",
    "不伪造",
)

#: 输出开头的方括号标签(`[数据源: tencent]` / `[市场扫描榜]`), 不计入"实质内容"。
_LEADING_TAG_RE = re.compile(r"^(?:\s*\[[^\]\n]{0,40}\]\s*)+")


@dataclass(frozen=True)
class DataQuality:
    """一次调用的业务有效性判定(不可变; 取值恒在 `ALL_STATUSES` 内)。"""

    status: str
    evidence: str = ""
    technical_ok: bool = True

    def __post_init__(self) -> None:
        if self.status not in ALL_STATUSES:  # 防御: 拼错的状态会污染统计口径
            raise ValueError(f"未知的 data_status: {self.status!r}")

    @property
    def label(self) -> str:
        return LABELS[self.status]

    @property
    def effective(self) -> bool:
        """唯一判据: 拿到有效数据。"""
        return self.status == STATUS_OK

    def as_fields(self) -> dict[str, Any]:
        """展开成响应/日志新增字段(与 SkillRunResponse 的新增列同名)。"""
        return {
            "data_status": self.status,
            "data_status_label": self.label,
            "data_effective": self.effective,
            "data_status_evidence": _evidence_text(self.evidence),
        }


def _evidence_text(value: Any) -> str:
    """证据只留可读的短标记(标记词/异常类名), 永不包含正文。"""
    text = re.sub(r"\s+", " ", str(value or "")).strip()
    return text[:64]


def _match(text: str, markers: Iterable[str]) -> str | None:
    for marker in markers:
        if marker and marker in text:
            return marker
    return None


def _substantive(text: str) -> str:
    """去掉开头标签与所有空白后的实质内容(用于"空的 200"判定)。"""
    body = _LEADING_TAG_RE.sub("", str(text or ""))
    return re.sub(r"\s+", "", body)


def _cause_in_head(head: str) -> DataQuality | None:
    """失败信封里的原因归类: `...获取失败: <原因>`。"""
    for status, markers in (
        (STATUS_UPSTREAM_TIMEOUT, _TIMEOUT_MARKERS),
        (STATUS_PARSE_ERROR, _PARSE_MARKERS),
        (STATUS_FORBIDDEN, _FORBIDDEN_MARKERS),
        (STATUS_NO_DATA, _NO_DATA_MARKERS),
    ):
        hit = _match(head, markers)
        if hit:
            return DataQuality(status, f"failure_cause:{hit}")
    return None


def _classify_json_text(raw: str, *, technical_ok: bool) -> DataQuality:
    try:
        obj = json.loads(raw)
    except Exception:  # noqa: BLE001 —— 看着像 JSON 却解析不了 = 解析失败
        return DataQuality(STATUS_PARSE_ERROR, "json_decode", technical_ok)
    return _classify_obj(obj, technical_ok=technical_ok)


def _classify_obj(obj: Any, *, technical_ok: bool) -> DataQuality:
    if isinstance(obj, (dict, list)) and not obj:
        return DataQuality(STATUS_NO_DATA, "json_empty", technical_ok)
    if isinstance(obj, dict):
        # 平台内结构化扫描类 handler 用 available=False 明确表达"没有数据"
        if "available" in obj and obj.get("available") is False:
            return DataQuality(STATUS_NO_DATA, "json_available_false", technical_ok)
        for err_key in ("error", "err"):
            err = obj.get(err_key)
            if isinstance(err, str) and err.strip():
                got = classify_result(f"获取失败: {err}", technical_ok=technical_ok)
                if got.status != STATUS_OK:
                    return got
                return DataQuality(STATUS_UNKNOWN, "json_error", technical_ok)
        for data_key in ("data", "items", "rows"):
            value = obj.get(data_key)
            if isinstance(value, (dict, list)) and not value:
                return DataQuality(STATUS_NO_DATA, f"json_{data_key}_empty", technical_ok)
    return DataQuality(STATUS_OK, "", technical_ok)


def classify_result(text: Any, *, technical_ok: bool = True) -> DataQuality:
    """从 handler 的输出文本判定业务有效性。

    Args:
        text: handler 返回的字符串(非字符串会先转 str)。
        technical_ok: 该次调用在技术层面是否成功(默认 True: 走到这一步说明没抛异常)。

    Returns:
        `DataQuality`; `effective` 为 True 当且仅当确实拿到了有效数据。
    """
    raw = "" if text is None else str(text)
    if not raw.strip():
        return DataQuality(STATUS_NO_DATA, "empty_output", technical_ok)

    head = raw.strip()[:_HEAD_SCAN]

    # 1) 结构化载荷: handler 有直接返回 JSON 串的(空对象/空数组也是"无数据")
    if head.startswith("{"):
        return _classify_json_text(raw.strip(), technical_ok=technical_ok)

    # 2) 失败信封: "xx获取失败: <原因>" —— 原因决定归类, 没原因就如实标 unknown
    fail_hit = _match(head, _FAILURE_MARKERS)
    if fail_hit:
        cause = _cause_in_head(head)
        if cause is not None:
            return DataQuality(cause.status, cause.evidence, technical_ok)
        return DataQuality(STATUS_UNKNOWN, f"failure:{fail_hit}", technical_ok)

    # 3) 显式状态标记(顺序 = 优先级: 拒权 > 超时 > 解析 > 无数据)
    for status, markers in (
        (STATUS_FORBIDDEN, _FORBIDDEN_MARKERS),
        (STATUS_UPSTREAM_TIMEOUT, _TIMEOUT_MARKERS),
        (STATUS_PARSE_ERROR, _PARSE_MARKERS),
        (STATUS_NO_DATA, _NO_DATA_MARKERS),
    ):
        hit = _match(head, markers)
        if hit:
            return DataQuality(status, f"marker:{hit}", technical_ok)

    # 4) 实质内容下限: 只剩 "[数据源: xxx]" 或几个标点 = 没有数据
    if len(_substantive(raw)) < _MIN_EFFECTIVE_CHARS:
        return DataQuality(STATUS_NO_DATA, "too_short", technical_ok)

    return DataQuality(STATUS_OK, "", technical_ok)


def classify_exception(exc: BaseException, *, technical_ok: bool = False) -> DataQuality:
    """从异常判定状态(handler 抛异常 / 上游调用失败)。

    只按**类型**(含 MRO 类名, 避免 import httpx/openai 只为判超时)归类;
    判不出来一律 unknown, 不按异常文案猜业务含义。
    """
    cls_names = [c.__name__ for c in type(exc).__mro__]
    lowered = " ".join(cls_names).lower()
    status_code = getattr(exc, "status_code", None)
    code = status_code if isinstance(status_code, int) else None
    suffix = f":status={code}" if code is not None else ""

    if isinstance(exc, (TimeoutError, asyncio.TimeoutError)) or "timeout" in lowered:
        return DataQuality(STATUS_UPSTREAM_TIMEOUT, f"exc:{type(exc).__name__}{suffix}", technical_ok)
    if (
        isinstance(exc, (json.JSONDecodeError, UnicodeDecodeError))
        or "jsondecode" in lowered
        or "decodeerror" in lowered
    ):
        return DataQuality(STATUS_PARSE_ERROR, f"exc:{type(exc).__name__}{suffix}", technical_ok)
    if isinstance(exc, PermissionError) or code in (401, 403) or "forbidden" in lowered or "permission" in lowered:
        return DataQuality(STATUS_FORBIDDEN, f"exc:{type(exc).__name__}{suffix}", technical_ok)
    return DataQuality(STATUS_UNKNOWN, f"exc:{type(exc).__name__}{suffix}", technical_ok)


def classify_rejection(status_code: int, detail: Any = None) -> DataQuality:
    """鉴权/档位/配额在**执行前**被拒(没拿到数据, 也没跑 handler)。

    402 + `PRO_REQUIRED`(档位不足的转化口径)、401/403 都算权限拒绝;
    429(配额/限流)、404(未知 skill)归 unknown —— 它们是"没跑", 不是"没权限"。
    """
    code = ""
    if isinstance(detail, dict):
        code = str(detail.get("code") or "")
    if status_code in (401, 403) or code == "PRO_REQUIRED":
        return DataQuality(STATUS_FORBIDDEN, f"reject:{status_code}{':' + code if code else ''}", technical_ok=False)
    return DataQuality(STATUS_UNKNOWN, f"reject:{status_code}{':' + code if code else ''}", technical_ok=False)


def quality_from_cached(cached: Any) -> DataQuality:
    """缓存命中: 沿用写入时存下的判定, **绝不**对缓存体重新猜。

    旧缓存条目没有这些字段(部署前的 3 分钟 TTL 内), 如实标 unknown。
    """
    if isinstance(cached, dict):
        status = str(cached.get("data_status") or "")
        if status in ALL_STATUSES:
            return DataQuality(status, str(cached.get("data_status_evidence") or ""), technical_ok=True)
    return DataQuality(STATUS_UNKNOWN, "cache_legacy", technical_ok=True)


def summarize(qualities: Iterable[DataQuality]) -> dict[str, Any]:
    """按状态计数 + 有效率(没有样本时 `effective_rate=None`, **不返回 0**)。

    供后续统计接口/看板直接复用, 避免每个调用点自己算一遍口径。
    """
    counts = {s: 0 for s in ALL_STATUSES}
    total = 0
    for q in qualities:
        counts[q.status] = counts.get(q.status, 0) + 1
        total += 1
    effective = counts[STATUS_OK]
    return {
        "calls": total,
        "effective": effective,
        "effective_rate": (round(effective / total, 4) if total else None),
        "by_status": counts,
    }
