# -*- coding: utf-8 -*-
"""P3a 行为提醒的**证据门禁**：样本不足不提醒，证据不过硬只说「观察」。

## 为什么要门禁
“你总是追高”这种话，用 3 笔成交就能编出来。所以每条提醒必须先过三道门：
1. **样本量**：低于该维度的 `MIN_SAMPLE` → `insufficient`，只显示「样本不足（n<x）」；
2. **区间下界**：用 Wilson 95% 下界（不是点估计）与阈值比较 —— 点估计刚过线不算数；
3. **参数固定**：阈值写在代码里并落进证据 JSON，不按结论反向调参。

## 等级
- `insufficient`：n < min，不给数字；
- `adequate`：样本够、但下界未达阈值 → 结论是「未发现该行为」，不算提醒；
- `weak`：点估计达阈值但下界没过 → 「观察中」，不提醒（可能只是小样本波动）；
- `strong`：n ≥ 2×min 且下界达阈值 → 生成提醒。

## 已知局限（务必在页面展示）
未做多重比较校正：同时看多个维度/环境时，偶发「看起来显著」的概率会上升。
因此提醒文案里保留样本量与下界，供人自己判断，不写「必然」「一定」。
"""
from __future__ import annotations

import logging
import math
from typing import Any

logger = logging.getLogger(__name__)

#: 环境 key → 中文（结论文案给用户看，不直接吐 up/range/down）
ENV_LABELS: dict[str, str] = {
    "all": "全环境",
    "up": "指数上行",
    "range": "指数震荡",
    "down": "指数下行",
    "unknown": "环境未知",
}

#: 各维度最小样本量（已平仓回合数）
MIN_SAMPLE: dict[str, int] = {
    "chase_high": 10,
    "exit_early": 10,
    "defense_breach": 8,
    "off_plan": 10,
}
#: 触发提醒的比例阈值（点估计 + 下界都要过）
THRESHOLD: dict[str, float] = {
    "chase_high": 0.40,
    "exit_early": 0.40,
    "defense_breach": 0.30,
    "off_plan": 0.40,
}
DIMENSION_LABELS: dict[str, str] = {
    "chase_high": "追高买入",
    "exit_early": "早离场（卖飞）",
    "defense_breach": "跌穿防守位",
    "off_plan": "计划外交易",
}


def wilson_lower(hits: int, n: int, z: float = 1.96) -> float | None:
    """二项比例的 Wilson 95% 下界；n=0 返回 None（不给数字）。"""
    if n <= 0:
        return None
    p = hits / n
    denom = 1 + z * z / n
    centre = p + z * z / (2 * n)
    margin = z * math.sqrt((p * (1 - p) + z * z / (4 * n)) / n)
    return max(0.0, (centre - margin) / denom)


def grade_evidence(dimension: str, hits: int, n: int) -> dict[str, Any]:
    min_n = MIN_SAMPLE.get(dimension, 10)
    thr = THRESHOLD.get(dimension, 0.40)
    lb = wilson_lower(hits, n)
    p = (hits / n) if n else None
    if n < min_n:
        grade = "insufficient"
    elif lb is not None and lb >= thr:
        grade = "strong" if n >= 2 * min_n else "adequate"
    elif p is not None and p >= thr:
        grade = "weak"
    else:
        grade = "adequate"
    return {
        "grade": grade,
        "min_sample": min_n,
        "threshold": thr,
        "n": n,
        "hits": hits,
        "rate": round(p, 6) if p is not None else None,
        "wilson_lower": round(lb, 6) if lb is not None else None,
        "will_remind": bool(n >= min_n and lb is not None and lb >= thr),
    }


def _fmt_pct(v: float | None) -> str:
    return "--" if v is None else f"{v * 100:.1f}%"


def build_finding(
    dimension: str,
    environment: str,
    *,
    n: int,
    hits: int,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    ev = grade_evidence(dimension, hits, n)
    label = DIMENSION_LABELS.get(dimension, dimension)
    env_text = ENV_LABELS.get(str(environment), str(environment))
    if ev["grade"] == "insufficient":
        statement = (
            f"{env_text}：{label} 样本不足（{n} < {ev['min_sample']} 个已平仓回合），"
            "不给比例、不做提醒。"
        )
    elif ev["will_remind"]:
        statement = (
            f"{env_text}：{n} 个已平仓回合中 {hits} 笔{label}（{_fmt_pct(ev['rate'])}，"
            f"95% 下界 {_fmt_pct(ev['wilson_lower'])}，阈值 {_fmt_pct(ev['threshold'])}）。"
        )
    elif ev["grade"] == "weak":
        statement = (
            f"{env_text}：{label} 点估计 {_fmt_pct(ev['rate'])}（{hits}/{n}）过阈值，"
            f"但 95% 下界只有 {_fmt_pct(ev['wilson_lower'])}，证据不足以下结论，先观察。"
        )
    else:
        statement = (
            f"{env_text}：{label} {hits}/{n}（{_fmt_pct(ev['rate'])}），"
            f"未见达到阈值（{_fmt_pct(ev['threshold'])}）的证据。"
        )
    severity = "notice" if ev["will_remind"] else ("info" if ev["grade"] != "insufficient" else "info")
    return {
        "dimension": dimension,
        "environment": environment,
        "severity": severity,
        "evidence_grade": ev["grade"],
        "sample_size": n,
        "effect": ev["rate"],
        "statement": statement,
        "evidence": {**ev, "label": label, "caveat": "未做多重比较校正，多维度同时观察时偶发显著概率上升", **(extra or {})},
    }


def build_reminders(findings: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """只有证据达标的结论才变成提醒；其余结论留在 findings 里可查。"""
    out: list[dict[str, Any]] = []
    for f in findings:
        ev = f.get("evidence") or {}
        if not ev.get("will_remind"):
            continue
        dimension = str(f.get("dimension"))
        env = str(f.get("environment") or "all")
        text = (
            f"【{DIMENSION_LABELS.get(dimension, dimension)}｜"
            f"{ENV_LABELS.get(env, env)}】{f.get('statement')}"
            f"建议把这条写进下一次的事前计划（例如明确允许的追高幅度、防守位与持有上限），"
            f"下个统计周期再复核。"
        )
        out.append({
            "reminder_key": f"{dimension}:{env}",
            "dimension": dimension,
            "environment": env,
            "text": text,
            "evidence_grade": f.get("evidence_grade"),
            "sample_size": int(f.get("sample_size") or 0),
        })
    return out


def build_findings(
    grouped: dict[str, dict[str, Any]],
    *,
    dims: tuple[str, ...] = ("chase_high", "exit_early", "defense_breach", "off_plan"),
) -> list[dict[str, Any]]:
    """把 features.summarize 的分组汇总转成结论行（维度 × 环境）。

    `grouped` 形如 `{"all": {...}, "up": {...}, "range": {...}, "down": {...}}`。
    每个维度都产出一行 —— 包括「样本不足」，让页面能明确显示缺多少样本。
    """
    out: list[dict[str, Any]] = []
    for env, agg in grouped.items():
        for dim in dims:
            if dim == "chase_high":
                n = int((agg.get("chase") or {}).get("known") or 0)
                hits = int((agg.get("chase") or {}).get("n") or 0)
            elif dim == "exit_early":
                n = int((agg.get("early_exit") or {}).get("known") or 0)
                hits = int((agg.get("early_exit") or {}).get("n") or 0)
            elif dim == "defense_breach":
                n = int((agg.get("defense_breach") or {}).get("known") or 0)
                hits = int((agg.get("defense_breach") or {}).get("n") or 0)
            elif dim == "off_plan":
                plan = agg.get("plan") or {}
                n = int(agg.get("roundtrips") or 0)
                hits = int(plan.get("off_plan") or 0) + int(plan.get("off_plan_price") or 0)
            else:
                continue
            out.append(build_finding(dim, env, n=n, hits=hits))
    return out
