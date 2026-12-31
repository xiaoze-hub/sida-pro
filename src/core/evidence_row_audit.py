"""依据行数字对账：把「哪一条依据里的数在本轮取数里找不到」落到**行**粒度。

为什么要到行：现有 `number_audit.annotate` 只给整段回答加一句脚注（"N 个数字未在工具返回中
找到出处"），用户看到脚注还得自己回正文找是哪一行。依据常写成 markdown 表格，一行一个
维度，落到行才好核对。

**它不说的话（与 evidence-provenance.ts 的纪律一致）**：
- 不说"某行来自某个工具"——本轮链路没有「依据行 → step」的关联，任何按关键词/顺序的
  归属都是伪造；
- 不说"某数是编造的"——只陈述"本轮工具返回与注入上下文里没有这个读数"这一可复核事实；
- 没有依据段就没有行级结论（`rows=[]` + `reason`），不拿整段回答凑一行。

整段只审核一次。按原文行号分配同一份审核结果，保留表头、段落等上下文对数字归属的影响。
没有行号的旧记录沿用数字交集逻辑。
"""
from __future__ import annotations

import re
from collections.abc import Iterator

from src.core.number_audit import _norm as _norm_token
from src.core.number_audit import audit as _audit_numbers
from src.core.number_audit import extract_claims

# 段落标记：与前端 `answer-sections.ts` 的边界词对齐 —— 依据段后面常跟【数据缺口】【免责】
# 这类段而不带【预案】/【口径】，边界认窄了会把它们折进依据、当"依据行"报给用户。
_BOUNDARY_WORDS = (
    "结论", "依据", "证据", "预案", "口径", "风险", "操作",
    "数据缺口", "缺口", "数据缺失", "缺失数据", "免责", "置信度", "来源",
    "统计", "说明", "备注", "局限", "下一步", "追问",
)
_WORDS_ALT = "|".join(_BOUNDARY_WORDS)
# 两种真实写法都要认：`【依据】`（中文方括号段）与 `### 数据缺口`（markdown 标题分节）。
_MARKER_RE = re.compile(
    r"(?:【\s*(?P<bracket>" + _WORDS_ALT + r")[^】]*】)"
    r"|(?:^#{1,6}\s*(?P<heading>" + _WORDS_ALT + r")[^\n]*(?:\n|$))",
    re.M,
)
# annotate 追加的对账脚注：正文之外的附言，不能当成依据行再核一遍（否则把脚注自己报回来）。
_FOOTER_RE = re.compile(r"^(?:-{3,}|⚠️|数字对账)")
_TABLE_SEP_RE = re.compile(r"^\|?[\s:|-]+\|[\s:|-]*$")
_DECORATION_RE = re.compile(r"^\s*(?:#{1,6}\s*|>\s?|[-*+]\s+|\d+[.)]\s+)")
_HEADER_CELLS = {"维度", "关键读数", "口径", "项", "读数", "来源", "依据"}
# 行数上限：正常依据段不超过 10 行；异常长的表格不逐行核（返回里如实标 truncated）。
MAX_ROWS = 24


def _norm(token: str) -> float | None:
    return _norm_token(token)


def _strip(text: str) -> str:
    out = text.replace("**", "").replace("__", "").replace("`", "")
    return _DECORATION_RE.sub("", out).strip()


class _Section(str):
    """保持字符串契约，同时携带依据段在原文里的首行位置。"""

    first_line: int


def evidence_section(answer: str) -> str | None:
    """取出依据段落原文（`【依据】` 或 `### 依据`）；没有该段返回 None（不拿全文凑）。"""
    if not answer:
        return None
    marks = list(_MARKER_RE.finditer(answer))
    for i, m in enumerate(marks):
        if (m.group("bracket") or m.group("heading")) == "依据":
            end = marks[i + 1].start() if i + 1 < len(marks) else len(answer)
            section = _Section(answer[m.end():end])
            section.first_line = answer.count("\n", 0, m.end())
            return section
    return None


def _row_lines(section: str) -> Iterator[tuple[int, str]]:
    """先按原文编号，再跳过空行、表头等，保持与整篇审核的 checks.line 一致。"""
    for number, raw in enumerate((section or "").splitlines(), start=getattr(section, "first_line", 0)):
        line = raw.strip()
        if not line or line.startswith("---") or set(line) <= {"|", "-", ":", " "}:
            continue
        if _TABLE_SEP_RE.match(line) or _FOOTER_RE.match(_strip(line)):
            continue
        cells = [c.strip() for c in line.strip("|").split("|")] if line.startswith("|") else []
        if cells and all(c in _HEADER_CELLS for c in cells if c):
            continue  # 表头
        text = _strip(" ".join(cells) if cells else line)
        if text:
            yield number, text


def split_rows(section: str) -> list[str]:
    """依据段落 → 行（表格行、列表项、普通段落行都算一行）；脚注行剔除。"""
    return [text for _, text in _row_lines(section)]


def rows_from_audit(audit_result: dict, section: str) -> tuple[list[dict], bool]:
    """新审核按原文行号归属，避免误标另一标的同值。旧审核兼容按 token 交集。"""
    raw_bad = [str(t) for t in (audit_result.get("unverified") or [])]
    checks = audit_result.get("checks")
    by_line: dict[int, list[str]] = {}
    if checks:
        for check in checks:
            if check["status"] == "unverified":
                by_line.setdefault(check["line"], []).append(check["value"])
    rows: list[dict] = []
    truncated = False
    for index, (line, text) in enumerate(_row_lines(section)):
        claims = extract_claims(text)
        if not claims:
            continue
        if len(rows) >= MAX_ROWS:
            truncated = True
            break
        bad_tokens = set(by_line.get(line, []) if checks else raw_bad)
        bad_values = {v for t in bad_tokens if (v := _norm(t)) is not None} if not checks else set()
        rows.append({
            "index": index,
            "text": text,
            "claims": claims,
            "unverified": [c for c in claims if c in bad_tokens or _norm(c) in bad_values],
        })
    return rows, truncated
