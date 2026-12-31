"""按标的、交易日、指标和单位对账。只报告缺口，不改正文，不把工具原文写回公开消息。"""
from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import date
from math import isfinite

# 各量纲先在内部换算，手、股、倍、百分比均不能直接充当金额。
_SCALE = {"万亿": 1e12, "万亿元": 1e12, "亿": 1e8, "亿元": 1e8, "万元": 1e4, "万": 1e4,
          "万股": 1e4, "万手": 1e4, "亿股": 1e8, "亿手": 1e8}
_UNITS = ("万亿元", "万亿", "亿元", "万元", "亿手", "万手", "亿股", "万股", "个百分点",
          "%", "亿", "万", "倍", "手", "股", "元")
_MONEY_UNITS = ("万亿元", "万亿", "亿元", "万元", "亿", "万", "元")
_NUM_RE = re.compile(
    r"(?<![\d.])([+-]?\d+(?:,\d{3})*(?:\.\d+)?)(?:[ \t]*(" + "|".join(_UNITS) + r"))?"
)
_CODE = re.compile(
    r"(?<![a-zA-Z\d_.])(?:CN[:：]|SH|SZ|BJ)?(\d{6})(?:\.(?:SH|SZ|BJ|HK))?"
    r"(?![a-zA-Z\d_]|\.\d|[ \t]*(?:万|亿|手|股(?!票|价)|元|倍|%))", re.I,
)
_DATE = re.compile(
    r"(?<!\d)(?:(20\d\d)[-/.年](\d{1,2})[-/.月](\d{1,2})日?|(20\d{6})(?!\.\d|[ \t]*[万亿手股元倍%]))(?!\d)"
    r"|(?<!\d)(\d{1,2})月(\d{1,2})日"
)
_CLOCK = re.compile(r"\d{1,2}:\d{2}(?::\d{2}(?:\.\d+)?)?")
_RELATIVE_DAY = re.compile(r"(今天|今日|本交易日)|(昨天|昨日)|(上(?:一|个|一个)?交易日|前一交易日)")
_DAY_LABELS = ("今日", "昨日", "上一交易日")
_SPACED_SIGN = re.compile(r"([^\s\d|])[ \t]*([+-])[ \t]+(?=\d)")
_IDENTIFIER = re.compile(r"(?i)(?:trace[_ -]?id|request[_ -]?id|https?://)[^，；。\n]*")
_SIGNS = str.maketrans("＋－−％", "+--%")
_PLACEHOLDER = re.compile(r"(?:[甲乙丙丁戊己庚辛壬癸](?:股票|公司|股|票)|(?:股票|标的)[甲乙丙丁ABCD])")
_PRICE = {"现价", "收盘", "开盘", "昨收", "最高", "最低", "成本", "筹码峰", "筹码带", "支撑", "压力"}
_MARKET_METRICS = {"成交额", "成交量", "市值", "流通市值", "主力净额", "超大单", "大单", "中单", "小单",
                   "封板率", "炸板率"}
_LABELS = {
    "现价": "当前价格|当前价|最新价格|最新价|股价|价格|现价|报价",
    "收盘": "收盘价?|收于|报收", "昨收": "前收盘价?|昨收盘价?|昨收|前收",
    "开盘": "开盘价?|今开", "最高": "最高价?|日高", "最低": "最低价?|日低",
    "成本": "底仓成本|持仓成本|成本价?(?!带)|底仓", "筹码峰": "筹码峰", "筹码带": "筹码带|成本带",
    "支撑": "支撑位?", "压力": "压力位?|阻力位?", "获利盘": "获利盘",
    "涨跌": "涨跌幅?|涨幅|跌幅|上涨|下跌|小涨|小跌|微涨|微跌|大涨|大跌|收涨|收跌|涨|跌",
    "成交额": "成交金额|成交额|交易额", "成交量": "成交量|交易量",
    "封板率": "封板率", "炸板率": "炸板率",
    "换手率": "换手率?", "量比": "量比", "振幅": "振幅",
    "市值": "总市值|市值", "流通市值": "流通市值",
    "市盈率": r"市盈率|PE(?:_?TTM)?\b", "市净率": r"市净率|PB\b",
    "外盘": "外盘", "内盘": "内盘", "买撤单率": "买撤单率", "卖撤单率": "卖撤单率",
    "主力净额": "主力(?:资金)?(?:净流入|净流出|净额|净买入|净卖出)|净流入|净流出",
    "超大单": "超大单(?:净流入|净流出|净额)?", "大单": "大单(?:净流入|净流出|净额)?",
    "中单": "中单(?:净流入|净流出|净额)?", "小单": "小单(?:净流入|净流出|净额)?",
    "营收": "营业收入|营收", "净利润": "归母净利润|净利润|净利", "毛利率": "毛利率",
    "市盈率增长比": "PEG", "持仓": "持仓量?|股数",
    "浮动盈亏": "浮动盈亏|浮盈|浮亏|盈亏|亏损|盈利|相对底仓成本|距底仓|距成本",
    "价差": "价差|相差|差值|差额",
}
_METRIC = re.compile("|".join(f"(?P<m{i}>{pat})" for i, pat in enumerate(_LABELS.values())), re.I)
_KEYS = tuple(_LABELS)
_CHANGE = re.compile(r"同比|环比")
_DOWN = re.compile(r"下跌|微跌|收跌|跌幅|下降|下滑|降低|减少|回落|下挫|净流出|净卖出|流出|浮亏|亏损|(?<!涨)跌")
_UP = re.compile(r"上涨|微涨|收涨|涨幅|上升|增长|增加|提升|净流入|净买入|流入|浮盈|盈利|涨(?!跌)")
# 只从带有明确名称的标的标题或可识别的成对名称中学习别名，不做外部行情调用。
_NAME = re.compile(
    r"(?:^|[，,；;。|\n、：:\s])[\s*#-]*([\u4e00-\u9fff]{2,6}?)"
    r"(?=\s*(?:的|今日|昨日)?(?:收盘|开盘|现价|涨跌|上涨|下跌|成交[量额]|营收|净利|同比|环比|换手率|主力净流))"
)
_ADJACENT_NAME = re.compile(r"([\u4e00-\u9fff]{2,6})\s*[（(]\s*$")
_ADJACENT_LINK = re.compile(r"[\s:：()（）#-]*")
_NON_NAMES = re.compile(
    r"今日|昨日|本日|今天|昨天|截至|达到|报收|最新|当前|股票代码|标的|该股|^公司$|实时|行情|累计|"
    r"同比|环比|分别|第.只|该公司|本公司|上一日|前日|本期|上期|本季度|上季度|全市场|两市|沪深京|"
    r"主力|净利|营收|收入|利润|股价|股数|持仓|成本|成交|前一|上个|交易日|指数|大盘|相比|相比之下|"
    r"资金|涨幅|下跌|预期|行情|合计|盘中|盘后|排名|本周|本月|年初|数据|快照|预计|其中|相对|上一|收盘|收市"
)


def _mask(pattern: re.Pattern, text: str) -> str:
    return pattern.sub(lambda m: " " * len(m[0]), text)


def _clean(text: str) -> str:
    # 所有替换均等长，保持行号、上下文定位和标题/表格边界。
    text = _mask(_IDENTIFIER, (text or "").translate(_SIGNS))
    text = text.replace("**", "  ").replace("__", "  ").replace(chr(96), " ")
    return _SPACED_SIGN.sub(lambda m: m[1] + " " * (len(m[0]) - 2) + m[2], text)


def _norm(token: str) -> float | None:
    """保留行级对账使用的旧数值接口。"""
    t = (token or "").translate(_SIGNS).replace(",", "").strip()
    unit = next((u for u in _UNITS if t.endswith(u)), "")
    try:
        number = float(t.removesuffix(unit))
    except ValueError:
        return None
    return number if isfinite(number) else None


def _numbers(text: str) -> Iterator[re.Match[str]]:
    masked = _mask(_CLOCK, _mask(_DATE, _mask(_CODE, text)))
    for match in _NUM_RE.finditer(masked):
        if "." in match[1] or match[2]:
            yield match


def extract_claims(text: str) -> list[str]:
    """维持旧去重接口。实际审核逐一检查每次出现的数字。"""
    return list(dict.fromkeys(m[1] + (m[2] or "") for m in _numbers(_clean(text))))


def _date_of(m: re.Match) -> str:
    try:
        if m[4]:
            return date.fromisoformat(m[4]).isoformat()
        day = date(int(m[1] or 2000), int(m[2] or m[5]), int(m[3] or m[6]))
        return day.isoformat() if m[1] else day.isoformat()[5:]
    except ValueError:
        return "invalid"


def _canonical(name: str) -> str:
    code = _CODE.fullmatch(name.strip())
    return code[1] if code else name.strip()


def _aliases(texts: list[tuple[str, str]]) -> dict[str, str]:
    """只合并有唯一代码/分组对应关系的简称，重名留作未归属。"""
    names: dict[str, set[str]] = defaultdict(set)
    for owner, text in texts:
        if owner and not owner.isdigit():
            names[owner].add(owner)
        for raw in text.splitlines():
            line = re.sub(r"\s+", " ", raw)
            codes = list(_CODE.finditer(line))
            mentions = {m[0] for m in _PLACEHOLDER.finditer(line)}
            mentions.update(m[1] for m in _NAME.finditer(line)
                            if not _NON_NAMES.search(m[1]) and not _PLACEHOLDER.search(m[1]))
            for code in codes:
                match = _ADJACENT_NAME.search(line[:code.start()])
                if match and not _NON_NAMES.search(match[1]):
                    names[match[1]].add(code[1])
            for name in mentions:
                ids = names[name]  # 无代码的明示名称也可独立区分
                if owner.isdigit() and not codes and len(mentions) == 1:
                    ids.add(owner)
                # 同句混用简称和代码时，不能把前一只的简称映射给后一只代码。
                start = line.index(name)
                for code in codes:
                    between = (line[code.end():start] if code.end() <= start
                               else line[start + len(name):code.start()])
                    if _ADJACENT_LINK.fullmatch(between):
                        ids.add(code[1])
    return {key: next(iter(ids)) if len(ids) == 1 else key for key, ids in names.items()}


def _metric(text: str) -> str:
    matches = list(_METRIC.finditer(text))
    key = _KEYS[matches[-1].lastindex - 1] if matches else ""
    change = _CHANGE.search(text)
    if change:
        base = next((_KEYS[m.lastindex - 1] for m in reversed(matches)
                     if m.start() < change.start() and _KEYS[m.lastindex - 1] != "涨跌"), "")
        return base + change[0]
    return key


@dataclass(frozen=True)
class _Reading:
    token: str
    unit: str
    value: float
    digits: int
    symbol: str
    day: str
    metric: str
    line: int
    start: int
    end: int
    conflict: bool = False
    origin: tuple[str, str] | None = None

    @property
    def amount(self) -> float:
        return self.value * _SCALE.get(self.unit, 1.0)

    @property
    def dimension(self) -> str:
        if self.unit in _MONEY_UNITS:
            return "金额" if self.unit != "元" or self.metric not in _PRICE else "价格"
        if self.unit.endswith(("手", "股")):
            return self.unit[-1]
        if not self.unit and self.metric in _PRICE:
            return "价格"
        return self.unit or "裸数"


def _mentions(line: str, patterns: re.Pattern | None, aliases: dict[str, str]) -> list[tuple[int, str]]:
    found = [(m.start(), m[1]) for m in _CODE.finditer(line)]
    if patterns:
        found.extend((m.start(), aliases[m[0]]) for m in patterns.finditer(line))
    return sorted(found)


def _readings(text: str, aliases: dict[str, str], owner: str = "", tool: str = "") -> list[_Reading]:
    """在段落和表格中解析读数，保留出现位置。明确的行内标识优先于段落标题。"""
    values = []
    patterns = re.compile("|".join(map(re.escape, sorted(aliases, key=len, reverse=True)))) if aliases else None
    heading = heading_day = ""
    columns: list[str] = []
    position = 0
    for line_no, raw in enumerate(text.splitlines(keepends=True)):
        offset, position = position, position + len(raw)
        line = raw.rstrip("\r\n")
        symbols = _mentions(line, patterns, aliases)
        dates = [(m.start(), _date_of(m)) for m in _DATE.finditer(line)]
        if not dates:
            dates = [(m.start(), _DAY_LABELS[m.lastindex - 1]) for m in _RELATIVE_DAY.finditer(line)]
        numbers = list(_numbers(line))
        table = line.strip().startswith("|")
        if not table and line.strip():
            columns = []
        if not numbers:
            if table and not re.fullmatch(r"[\s|:-]+", line):
                columns = line.split("|")
            elif not table and (symbols or dates or line.lstrip().startswith(("#", "【", "---"))):
                heading = symbols[0][1] if len({s for _, s in symbols}) == 1 else ""
                heading_day = dates[0][1] if len(dates) == 1 else ""
            continue

        previous_end = 0
        subject = heading or owner
        day = dates[0][1] if len(dates) == 1 else heading_day
        last_metric = ""
        grouped_direction = 0
        grouped: list[str] = []
        for m in numbers:
            num, unit = m[1], m[2] or ""
            amount = _norm(num)
            if amount is None:
                continue
            prefix = line[previous_end:m.start()]
            local = list(dict.fromkeys(sym for pos, sym in symbols if previous_end <= pos < m.start()))
            if local:
                grouped = local if len(local) > 1 and "分别" in prefix else []
                subject = local[0] if len(local) == 1 else "?"
                grouped_direction = 0
            in_group = bool(grouped)
            if grouped:
                subject = grouped.pop(0)
            for pos, value in dates:
                if previous_end <= pos < m.start():
                    day = value
            column = line.count("|", 0, m.start()) if columns else 0
            label = columns[column] if columns and column < len(columns) else ""
            col_syms = []
            if label:
                col_syms = _mentions(label, patterns, aliases)
                if len(col_syms) == 1:
                    subject = col_syms[0][1]
                if col_day := _DATE.search(label):
                    day = _date_of(col_day)

            metric = _metric(prefix) or _metric(label)
            if not metric and (in_group or col_syms
                               or re.fullmatch(r"[\s/×≈=至~～－–—()（）和、与-]+", prefix)):
                metric = last_metric
            if metric in {"同比", "环比"} and not local and last_metric in {"营收", "净利润", "毛利率"}:
                metric = last_metric + metric
            if unit.endswith("股") and "×" in prefix and last_metric == "浮动盈亏":
                metric = "持仓"
            if ("≈" in prefix or "=" in prefix) and last_metric == "持仓" and "×" in line[:m.start()]:
                metric = "浮动盈亏"
            if unit == "%" and metric in _PRICE:
                metric = "涨跌" if num.startswith(("+", "-")) else ""
            # 不把紧跟“涨到/跌至”的价格本身变成负数，也不让“涨跌幅”这个字段暗示方向。
            clause = re.split(r"[，,。；;|｜]", prefix)[-1]
            direction = 0
            if metric not in _PRICE and not re.search(r"(?:涨|跌|降|升)(?:到|至)", clause):
                words = clause.replace("涨跌", "").replace("盈亏", "")
                down, up = bool(_DOWN.search(words)), bool(_UP.search(words))
                direction = -1 if down and not up else 1 if up and not down else 0
            if in_group:
                direction = grouped_direction = direction or grouped_direction
            explicit = -1 if num.startswith("-") else 1 if num.startswith("+") else 0
            conflict = bool(explicit and direction and explicit != direction and amount)
            if not explicit and direction < 0:
                amount = -amount
            values.append(_Reading(
                num + unit, unit, amount, len(num.partition(".")[2]), subject, day,
                metric, line_no, offset + m.start(), offset + m.end(), conflict,
                (owner, tool) if tool else None,
            ))
            previous_end, last_metric = m.end(), metric
    return values


def _comparable(a: _Reading, b: _Reading) -> bool:
    if a.dimension == b.dimension:
        return True
    if {a.unit, b.unit} == {"", "元"}:
        return a.metric in _PRICE or b.metric in _PRICE or not (a.metric and b.metric)
    if {a.unit, b.unit} == {"", "倍"}:
        return a.metric == b.metric and a.metric in {"市盈率", "市净率", "量比"}
    return False


def _close(claim: _Reading, amount: float, *, approximate: bool = False) -> bool:
    """金额、股数等先统一单位再按回答精度比较；方向不参与舍入。"""
    if claim.value * amount < 0:
        return False
    value = amount / _SCALE.get(claim.unit, 1.0)
    if approximate and abs(amount) >= 1000:
        return abs(value - claim.value) <= abs(value) * .01
    if claim.unit in _SCALE and abs(value - claim.value) > abs(value) * .015:
        return False
    return abs(round(value, claim.digits) - claim.value) < 1e-8


def _derive(claim: _Reading, readings: list[_Reading]) -> list[_Reading]:
    """只对有明确角色的同股、同一日读数做计算，不能拿任意两个数凑出命中。"""
    if claim.metric not in {"浮动盈亏", "价差", "涨跌"}:
        return []
    if claim.unit not in ("%", "元", "", "万元", "万", "亿", "亿元"):
        return []

    def unique(labels: set[str]) -> _Reading | None:
        choices = {r.amount: r for r in readings if r.metric in labels and r.unit in ("", "元")}
        return next(iter(choices.values())) if len(choices) == 1 else None

    current = unique({"现价", "收盘"})
    base = unique({"昨收"} if claim.metric == "涨跌" else {"成本"})
    if not current or not base or base.value <= 0 or current.value <= 0:
        return []
    if current.day != base.day:
        return []
    delta = current.value - base.value
    if claim.unit == "%":
        possible = [delta / base.value * 100]
        if claim.metric == "价差":
            possible += [abs(delta) / current.value * 100, abs(delta) / base.value * 100]
    else:
        possible = [delta]
        if claim.metric == "价差":
            possible.append(abs(delta))
    if any(_close(claim, value) for value in possible):
        return [current, base]
    if claim.metric == "浮动盈亏" and claim.unit in _MONEY_UNITS:
        shares = {r.amount: r for r in readings if r.metric == "持仓" and r.unit.endswith("股")
                  and r.day == current.day and r.amount > 0}
        if len(shares) == 1:
            count = next(iter(shares.values()))
            if _close(claim, count.amount * delta, approximate=True):
                return [current, base, count]
    return []


_CONTEXT_WIDTH = 40      # 上下文总长上限（含省略号）
_CONTEXT_PAD = 16        # 前后各取多少字
_AMOUNT_UNITS = _MONEY_UNITS
_VOLUME_UNITS = ("手", "股", "倍")


def _kind_of(token: str) -> str:
    """数字口径分类：price / percent / amount / other。

    顺序要紧：`万元` 也 endswith `元`，`万手` 不能落进金额桶（折成元会造出假的 100 倍关系）。
    """
    t = token or ""
    if t.endswith(("%", "个百分点")):
        return "percent"
    if t.endswith(_VOLUME_UNITS):  # 万手/亿股/倍 先于金额判定
        return "other"
    if t.endswith(_AMOUNT_UNITS):
        return "amount"
    # 裸小数无单位：价格是最常见口径（32.80 / 61.93）。只做展示归类，不当量纲断言。
    return "price" if "." in t else "other"


def _snippet(text: str, start: int, end: int) -> str:
    """取数字附近的一小段原句，总长 ≤ _CONTEXT_WIDTH，两头截断处补省略号。"""
    left = max(0, start - _CONTEXT_PAD)
    right = min(len(text), end + _CONTEXT_PAD)
    body = re.sub(r"\s+", " ", text[left:right]).strip()
    marks = (1 if left > 0 else 0) + (1 if right < len(text) else 0)
    body = body[: _CONTEXT_WIDTH - marks]
    return ("…" if left > 0 else "") + body + ("…" if right < len(text) else "")


def _match(
    claim: _Reading, readings: list[_Reading],
) -> tuple[str, list[_Reading], dict | None]:
    """只返回判定类别和本次用到的读数，不公开工具正文或异常消息。"""
    if claim.conflict:
        return "conflicting_direction", [], None
    if not readings:
        return "no_evidence", [], None
    # 未标日期的单份即时报价允许「今日」，不借用带昨日标签的历史读数。
    today_undated = claim.day == "今日" and not any(r.day for r in readings)
    if claim.day and not today_undated:
        dated = [r for r in readings if r.day and claim.day != "invalid" and
                 (r.day == claim.day or (len(claim.day) == 5 and r.day.endswith(claim.day)))]
        if not dated or len({r.day for r in dated}) > 1:
            return "date_unverified", [], None
        readings = dated

    candidates = [r for r in readings if r.metric == claim.metric] if claim.metric else readings
    if not candidates and not any(r.metric for r in readings):
        candidates = [r for r in readings if not r.metric]
    if not claim.day and len({r.day for r in candidates if r.day}) > 1:
        return "ambiguous_date", [], None
    peers = [r for r in candidates if _comparable(claim, r)]
    if not claim.metric and len({r.metric for r in peers if r.metric}) > 1:
        return "ambiguous_metric", [], None
    for r in peers:
        if _close(claim, r.amount):
            return "verified", [r], None
    for r in peers:
        if _close(claim, -r.amount) and r.amount * claim.value < 0:
            return "direction_mismatch", [r], None
    if not any(r.metric == claim.metric for r in peers):
        derived = _derive(claim, readings)
        if derived:
            return "derived", derived, None
    if claim.unit in _MONEY_UNITS and claim.amount:
        for r in peers:
            if r.unit not in _MONEY_UNITS or not r.amount:
                continue
            ratio = abs(claim.amount / r.amount)
            if not ratio:
                continue
            factor = max(ratio, 1 / ratio)
            for multiple in (100, 10000):
                if abs(factor / multiple - 1) <= .015:
                    return "magnitude", [r], {"claim": claim.token, "evidence": r.token, "factor": multiple}
    if candidates and not peers:
        return "unit_mismatch", [], None
    if not candidates:
        return "metric_unverified", [], None
    return "value_unverified", peers if len(peers) == 1 else [], None


def audit(
    answer: str, evidence: str, question: str = "", *, evidence_by_symbol: dict[str, str] | None = None,
    evidence_by_tool: dict[str, list[tuple[str, str]]] | None = None,
) -> dict:
    """核验每次出现的硬数字。空字典不回落到混合文本，空键仅承载市场级工具的输出。

    保留原有 unverified、unverified_items 等字段。checks 按原文顺序给出行号、标的、
    日期、指标、判定原因和参与对比的数字。工具输出、提示词和源异常均不进入明细。
    """
    answer, question = _clean(answer), _clean(question)
    scoped = evidence_by_symbol is not None or evidence_by_tool is not None
    if evidence_by_tool is None:
        grouped = evidence_by_symbol if evidence_by_symbol is not None else {"": evidence}
        evidence_by_tool = {k: [("", v)] for k, v in grouped.items()}
    # 每个工具分开解析，避免上一份工具的日期标题或表头污染下一份结果。
    records = [(_canonical(k), tool, _clean(v)) for k, entries in evidence_by_tool.items()
               for tool, v in entries or [("", "")]]
    sources = [(owner, value) for owner, _, value in records]
    aliases = _aliases([("", answer)])
    aliases.update(_aliases(sources))  # 原始数据中的别名优先，不能由模型改写
    claims = _readings(answer, aliases)
    readings: dict[str, list[_Reading]] = defaultdict(list)
    for owner, tool, text in records:
        for r in _readings(text, aliases, owner, tool):
            if r.conflict and r.metric != "主力净额":
                continue
            if r.symbol != "?" and not (owner and r.symbol != owner):
                readings[r.symbol].append(r)

    subjects = {key for key, _ in sources if key} | {s for s in readings if s}
    mentioned = {c.symbol for c in claims if c.symbol and c.symbol != "?"}
    question_symbols = {m[1] for m in _CODE.finditer(question)}
    question_symbols.update(aliases.get(m[0], m[0]) for m in _PLACEHOLDER.finditer(question))
    owners = subjects | mentioned | question_symbols
    # 单标的原文可能只写中文名，工具只有代码。无名行可按唯一工具归属，
    # 具名行仍需明确匹配；多标的回答不得沿用该捷径。
    explicit = any(s.isdigit() or _PLACEHOLDER.fullmatch(s) for s in mentioned)
    unscoped = (subjects if len(subjects) == 1 and len(mentioned) <= 1 and not explicit
                and not question_symbols else owners)
    default = "?" if len(unscoped) > 1 else next(iter(unscoped), "")
    # 市场工具也可能返回具名的个股行。这些行已归入自己的标的，只有未具名的市场
    # 汇总指标可以独立核验。不能用市场输出里没有代码的价格去补多股、漏股的行情。
    aggregate_metrics = ({r.metric for r in readings.get("", [])} & _MARKET_METRICS
                         if scoped else set())
    # 用户给出的成本、持仓只适用于本人输入。问题里猜测的行情不能当作本轮取数证据。
    supplied = [r for r in _readings(question, aliases) if r.metric in {"成本", "持仓"}]
    checks, bad, items, magnitude = [], [], [], []
    for c in claims:
        subject = c.symbol or ("" if c.metric in aggregate_metrics else default)
        if subject == "?":
            reason, basis, mag = "ambiguous_symbol", [], None
        else:
            options = readings.get(subject, [])
            if not subjects and not scoped and len(owners) <= 1:
                options = readings.get("", [])
            reason, basis, mag = _match(c, options)
            if reason in {"no_evidence", "metric_unverified"} and c.metric in {"成本", "持仓"}:
                inputs = [r for r in supplied if (r.symbol or default) == subject]
                origin, values, _ = _match(c, inputs)
                if origin == "verified":
                    reason, basis = "user_input", values

        ok = reason in {"verified", "derived", "user_input"}
        checks.append({
            "line": c.line, "value": c.token, "symbol": subject if subject != "?" else "",
            "date": c.day or (basis[0].day if basis else ""), "metric": c.metric,
            "status": "verified" if ok else "unverified", "reason": reason,
            "evidence": [r.token for r in basis],
        })
        if origins := list(dict.fromkeys(r.origin for r in basis if r.origin)):
            checks[-1]["sources"] = [{"symbol": s, "tool": t} for s, t in origins]
        if not ok:
            bad.append(c.token)
            items.append({"value": c.token, "kind": _kind_of(c.token),
                          "context": _snippet(answer, c.start, c.end)})
            if mag:
                magnitude.append(mag)
    checked = len(checks)
    ratio = len(bad) / checked if checked else 0.0
    severe = bool(magnitude) or len(bad) >= 3 or (checked >= 6 and ratio >= 0.34)
    return {
        "checked": checked, "unverified": bad, "unverified_items": items, "checks": checks,
        "magnitude": magnitude, "ratio": round(ratio, 3),
        "severe": severe or any(c["reason"] in {"direction_mismatch", "conflicting_direction"} for c in checks),
    }


def _magnitude_line(result: dict) -> str:
    """把量级错误写成一句人话：谁的数、取数原文是多少、差多少倍。"""
    items = result.get("magnitude") or []
    if not items:
        return ""
    shown = "；".join(
        f"回答写 {it['claim']}，取数原文 {it['evidence']}（差 {int(it['factor'])} 倍）"
        for it in items[:3]
    )
    more = "" if len(items) <= 3 else f"，另有 {len(items) - 3} 处"
    return (
        f"⚠️ **单位量级不一致**：{shown}{more}。"
        "这类差异一般是万/亿换算错误（把万元当成百万元），**请以取数原文为准**。"
    )


def annotate(answer: str, result: dict) -> str:
    """把对账结论附在回答末尾（不改正文）。"""
    bad = result.get("unverified") or []
    mag_line = _magnitude_line(result)
    if not bad:
        return answer
    if mag_line:
        shown = "、".join(bad[:6]) + ("…" if len(bad) > 6 else "")
        return (
            (answer or "").rstrip()
            + f"\n\n---\n{mag_line}"
            + f"\n\n其余 {len(bad)}/{result['checked']} 个数字（{shown}）未在工具返回中找到出处，请以原始读数为准。"
        )
    shown = "、".join(bad[:6]) + ("…" if len(bad) > 6 else "")
    if result.get("severe"):
        tail = (
            f"\n\n---\n⚠️ **数字对账未通过**：{len(bad)}/{result['checked']} 个数字在本次工具返回里找不到出处"
            f"（{shown}）。这些数可能是模型推算或串位，**请以工具原始读数为准**；"
            "要看准确数字建议只问一只票、单看一个维度。"
        )
    else:
        tail = (
            f"\n\n---\n⚠️ 数字对账：{len(bad)} 个数字（{shown}）未在工具返回中找到出处，"
            "可能是推算值，请以原始读数为准。"
        )
    return (answer or "").rstrip() + tail
