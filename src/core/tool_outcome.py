"""按工具的结构化字段或首行声明判定证据状态，不从新闻、备注或页脚猜测。"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import date

_LABEL_RE = re.compile(r"^(?:\[[^\]\n]{1,40}\]|【[^】\n]{1,40}】)\s*")

DENIED_PREFIXES = (
    "无权限", "需要登录", "权限不足", "未授权", "该工具需要已登录的用户身份",
)
#: 显式声明「这次没取到」（不是拒权，也不是"没有数据"）
FAILED_PREFIXES = (
    "工具执行出错", "取数失败", "读取异常", "未知工具", "本轮不使用工具",
    "请提供股票代码",
)
#: 显式声明「本条没有数据」——**只在带标签的首行**认（`[市场扫描榜] 暂无三榜快照…`、
#: `[盘后复盘] 无数据。`）。无标签的同名词太容易是正文（"暂无涨停"），见下方正则。
NO_DATA_PREFIXES = ("暂无", "无数据", "未取到")
#: 首行是复合文案的失败声明（如 registry 的预算拒绝，前缀是本轮配方名）
_FAILED_PATTERNS = (
    re.compile(r"^.+?的工具预算（\d+\s*次）已用尽"),
    # 执行层的白名单拒绝：`{配方名} 本轮不使用工具 \`x\`…`
    re.compile(r"^.{0,30}? 本轮不使用工具 "),
    # 各 handler 自己的失败开场（`同花顺热榜查询失败: …` / `…拉取出错: …`）。
    # 只认**首行**且必须带冒号：正文里出现"失败"二字是行情描述，不是这条证据的状态。
    re.compile(r"^.{0,24}?(?:失败|出错|报错|异常)[:：（]"),
)
#: 无标签首行里的「没有数据」自述（工具自己写的开场，不是数据里的字）
_NO_DATA_PATTERNS = (
    # `同花顺热榜暂无数据(可能非交易时段…)` / `东财异动池暂无数据(…)`
    re.compile(r"^[^。\n]{0,24}?暂无数据"),
    # `通达信客户端(TQ)当前取不到该数据(...)`
    re.compile(r"^[^。\n]{0,16}?取不到该数据"),
)

#: 数据日的**声明行**。只有工具自己说"数据日是 X"才算数：
#: 正文里最晚的日期、页脚日期、未来事项日期都不是数据日（2026-11-10 复审阻断）。
_DECL_DAY = r"(\d{4}-\d{2}-\d{2})"
_DECL_STALE_RE = re.compile(r"^快照已过期[:：]\s*数据日\s*" + _DECL_DAY)
_DECL_DAY_RE = re.compile(r"^数据日\s*" + _DECL_DAY)
_DECL_UNKNOWN_MARKERS = (
    "数据日期未核实", "数据日期未知", "基准日未知", "时效不可判断",
)
#: 首行可能带的装饰字符（⚠️ 等）
_HEAD_NOISE = " \t\u26a0\ufe0f\u3000"


def _first_line(text: str) -> str:
    """正数第一行（去掉装饰字符）—— 声明只可能出现在这里。"""
    for line in str(text or "").splitlines():
        body = line.strip()
        if body:
            return body.lstrip(_HEAD_NOISE)
    return ""


def _declaration(text: str) -> tuple[str, str]:
    """首行 → (域名标签, 标签后的正文)。无标签时标签为空串。

    标签是 renderer 自己写在首行的域名（`[市场扫描榜] `、`【盘后复盘证据】 `），
    声明词跟在它后面。只剥**一个**前缀标签，不做任何其它清洗。
    """
    head = _first_line(text)
    match = _LABEL_RE.match(head)
    if not match:
        return "", head
    return match.group(0).strip(), head[match.end():].strip()


def _json_payload(text: str) -> dict | None:
    """工具返回的 JSON 对象；不是对象就返回 None（不做任何修补/猜测）。"""
    body = str(text or "").strip()
    if not body or body[0] not in "{[":
        return None
    try:
        payload = json.loads(body)
    except Exception:  # noqa: BLE001 - 非 JSON 是常态（多数工具回人话）
        return None
    return payload if isinstance(payload, dict) else None


GAP_LABELS = {
    "budget_exhausted": "调用额度已用完", "no_data": "暂无数据", "denied": "无权限",
    "stale": "数据已过期", "failed": "取数失败", "timeout": "查询超时",
    "skipped": "未执行", "missing": "未取到",
}
_BUDGET = re.compile(r"^(?:.+?的工具预算[（(]\d+\s*次[）)]已用尽|已达到本次问答的工具调用上限|工具预算已用尽)")
_ABSENT = re.compile(r"^(?:(?:CN:)?\d{6}\s*)?(?:未能获取|暂无数据|无数据|暂无可用|未取到|数据不足|取不到数据|未获取到|暂无行情|暂无有效)")
_DIAGNOSTIC = re.compile(r"(?i)\b(?:trace[_-]?id|request[_-]?id|api[_-]?key|authorization)\b[\"']?\s*[:=]|^Traceback \(most recent call last\)")


@dataclass(frozen=True)
class ToolOutcome:
    status: str
    as_of: str = ""
    source: str = "unknown"
    caliber: str = "unknown"


def tool_text(raw: object) -> str:
    if isinstance(raw, (dict, list)):
        return json.dumps(raw, ensure_ascii=False, default=str)
    return str(raw or "").strip()


def _status(text: str, obj: dict | None) -> str:
    if not text.strip() or text.strip() in ("{}", "[]", "null"):
        return "no_data"
    if obj is not None:
        state = str(obj.get("status") or "").lower()
        if obj.get("denied") is True or state in ("denied", "forbidden", "unauthorized"):
            return "denied"
        if state in ("budget_exhausted", "timeout", "skipped"):
            return state
        if obj.get("stale") is True or state in ("stale", "expired") or obj.get("data_date_status") == "stale":
            return "stale"
        if state in ("failed", "error") or obj.get("error") or obj.get("success") is False:
            return "failed"
        if (obj.get("available") is False or state in ("empty", "unavailable", "missing", "no_data")
                or ("data" in obj and obj["data"] in (None, [], {}, ""))):
            return "no_data"
        if obj.get("ok") is False:
            return "failed"
    label, body = _declaration(text)
    if label.startswith(("[数据源", "【数据源")) and not body:
        body = _first_line(text.partition("\n")[2])
        if not body:
            return "no_data"
    if _BUDGET.match(body):
        return "budget_exhausted"
    if body.startswith(DENIED_PREFIXES + ("权限校验失败", "未开通该功能")) or "（升级 Pro 后可用" in body:
        return "denied"
    if body.startswith(("快照已过期", "数据已过期", "数据过期", "行情已过期")):
        return "stale"
    if (body.startswith(FAILED_PREFIXES + ("本次对话还没有绑定股票", "情绪周期: 涨停池数据获取失败",
                                          "情绪周期：涨停池数据获取失败"))
            or any(p.match(body) for p in _FAILED_PATTERNS)
            or _DIAGNOSTIC.search(text)):
        return "failed"
    if (body.startswith(("暂无实时资讯数据", "暂无策略信号（未找到"))
            or (label and body.startswith(NO_DATA_PREFIXES))
            or _ABSENT.match(body) or any(p.match(body) for p in _NO_DATA_PATTERNS)):
        return "no_data"
    return "ok"


def _short(value: object) -> str:
    return value.strip()[:100] if isinstance(value, str) and value.strip() and not _DIAGNOSTIC.search(value) else "unknown"


def classify(text: str) -> ToolOutcome:
    """显式来源、口径、已核实数据日才随结果传递；失败回执不带上游正文。"""
    obj = _json_payload(text)
    status = _status(text, obj)
    label, body = _declaration(text)
    info = obj or {}
    source = info.get("source")
    if not source and label.startswith(("[数据源:", "[数据源：")):
        source = label[5:-1]
    day = ""
    if info.get("data_date_status") in ("verified", "stale"):
        day = str(info.get("data_date") or "")
    elif not label and (match := _DECL_STALE_RE.match(body) or _DECL_DAY_RE.match(body)):
        day = match.group(1)
    if day:
        try:
            day = date.fromisoformat(day).isoformat()
        except ValueError:
            day = ""
    return ToolOutcome(status, day, _short(source), _short(info.get("caliber")))
