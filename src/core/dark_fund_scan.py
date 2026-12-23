# -*- coding: utf-8 -*-
"""全市场暗盘资金 TOP 扫描(设计稿 §6.1「暗盘资金 TOP 榜 .tck/thsdk」, A6, 2026-09-01)。

把 thsdk 批量 DDE 主力资金流接成全市场扫描, 替代 market_scan.scan() 里
dark_top 用的 OHLC 分摊对照项(approximation=True)。核心差异:

  - 旧 dark_top: 逐只拉 K 线 + OHLC 分摊估暗盘, 慢(全市场 60s)且是**对照项**非真实暗盘
  - 新 scan_dark_fund_top: thsdk `get_dde_flow` **批量**接口(200只/批, 全市场 5141 只
    约 26 批 ≈ 16s), 拿同花顺官方**主力净流入**, 是真实资金流。

## 诚实口径(重要)

- `main_net_wan` = thsdk DDE **主力净流入**(同花顺官方口径), 属「主力/大单资金」,
  严格说不等于「暗盘拆单资金」(暗盘 = 拆单隐藏意图, 见 dark_flow._detect_split_orders)。
  字段用 source 显式标注 `thsdk_dde`, 不冒充暗盘。
- `.tck` 融合: 对持仓股且有 .tck 文件的, 附加 postmarket_review 的委托号级精确暗盘
  (tck_dark_net), 与主力净流入并列, 让使用者自行对照, 不混成单一数字。
"""
from __future__ import annotations

import logging
from datetime import datetime
from typing import Callable, Optional

from src.core.caliber import DIRECTION_THS

logger = logging.getLogger(__name__)

# 全市场扫描默认市场(北交所 USTM 在代码表里 0 只, 不扫)
DEFAULT_MARKETS = ("USHA", "USZA")
DEFAULT_BATCH = 200

# int32 溢出哨兵值阈值: thsdk 盘后对无真实资金流数据的股票(尤其次新股)返回
# 2^31-1(2147483647) 或 2^31(2147483648) 作占位, 绝对值 >= 此阈值的判定为无效并过滤。
INT32_SENTINEL = 2_147_483_000


def _load_codes_and_names(
    l2, *, diagnostics: dict | None = None
) -> tuple[dict[str, str], dict[str, list[str]]]:
    """拉全市场代码表 → (6位代码→名称映射, 市场→6位代码列表)。

    get_stock_cn_lists 返回 THS 代码(USZA002346), 剥前缀得 6 位代码。
    诊断只保留异常类型：SDK 异常/日志可能携带账户信息，不返回原始文本。
    """
    name_map: dict[str, str] = {}
    by_market: dict[str, list[str]] = {}
    try:
        df = l2.get_stock_cn_lists()
        if df is None or len(df) == 0:
            if diagnostics is not None:
                diagnostics["code_list_error"] = "empty_code_list"
            return name_map, by_market
        for _, row in df.iterrows():
            raw = str(row.get("代码", ""))
            if len(raw) < 6:
                continue
            prefix = raw[:4]
            six = raw[4:]
            name_map[six] = str(row.get("名称", "") or "")
            by_market.setdefault(prefix, []).append(six)
        if not name_map and diagnostics is not None:
            diagnostics["code_list_error"] = "no_valid_codes"
    except Exception as e:  # noqa: BLE001
        logger.warning("[暗盘TOP] 全市场代码表拉取失败: %s", type(e).__name__)
        if diagnostics is not None:
            diagnostics["code_list_error"] = type(e).__name__
    return name_map, by_market


def coverage_status(result: dict) -> str:
    """Apply publication gate; missing/partial scan is not a complete ranking."""
    universe = int(result.get("universe") or 0)
    computed = int(result.get("computed") or 0)
    if universe <= 0:
        return "universe_missing"
    if computed <= 0:
        return "computed_empty"
    if result.get("empty_batches") or result.get("failed_batches"):
        return "partial"
    batches = result.get("batches")
    if not isinstance(batches, int) or isinstance(batches, bool) or batches <= 0:
        return "unverified"
    return "complete"


def scan_dark_fund_top(
    top_n: int = 20,
    markets: tuple[str, ...] = DEFAULT_MARKETS,
    batch_size: int = DEFAULT_BATCH,
    l2=None,
) -> dict:
    """全市场主力资金流(thsdk DDE) TOP 扫描。

    Args:
        top_n: 榜保留条数
        markets: 市场前缀(USHA 沪 / USZA 深)
        batch_size: 每批代码数(实测 200 只/批约 0.6s)

    Returns:
        {
          "generated_at": iso,
          "universe": 全市场代码数,
          "computed": 成功拿到资金流的股票数,
          "top": [{
             "symbol", "name", "ths_code",
             "main_net_wan": 主力净流入(万元),
             "main_net_vol": 同花顺 DDE「主力净量」原始值(非百分比/非占比; 量纲未定),
             "main_net_ratio": main_net_vol 的兼容别名(同值, 已弃用),
             "total_amount_wan": 总成交额(万元),
             "source": "thsdk_dde",
          }]  按 main_net_wan 降序
        }
    """
    if l2 is None:
        from data_source.thsdk_l2 import THSDKL2

        l2 = THSDKL2()

    uni = scan_dde_universe(markets=markets, batch_size=batch_size, l2=l2)
    rows = list(uni["rows"])
    rows.sort(key=lambda x: -x["main_net_wan"])
    result = {
        "generated_at": uni["generated_at"],
        "universe": uni["universe"],
        "computed": uni["computed"],
        "top": rows[:top_n],
        # 诊断字段(2026-12-12): 空/异常批次要能被页面和巡检看到, 否则「返回空」无从判断
        "batches": uni.get("batches"),
        "empty_batches": uni.get("empty_batches"),
        "failed_batches": uni.get("failed_batches"),
        "last_error": uni.get("last_error") or None,
        "code_list_error": uni.get("code_list_error") or None,
        # P1: 返回值带 caliber(B3/3.4), 下游不得据此做主力意图/方向性判定
        "caliber": "ths",
        "direction_semantics": DIRECTION_THS,
    }
    result["coverage_status"] = coverage_status(result)
    return result


def scan_dde_universe(
    markets: tuple[str, ...] = DEFAULT_MARKETS,
    batch_size: int = DEFAULT_BATCH,
    l2=None,
    *,
    progress: "Callable[[int, int, str], None] | None" = None,
    empty_retry: int = 1,
) -> dict:
    """全市场 thsdk DDE 主力净流入扫描 → **归一化行**(不排序/不截断)。

    供 `scan_dark_fund_top`(TOP 榜)与 `war_report`(TOP+BOTTOM 主力动向)复用。
    返回:
      {"generated_at": iso, "universe": 全市场代码数, "computed": 成功拿到资金流的股票数,
       "rows": [归一化行(字段同 scan_dark_fund_top 的 top 项)],
       "batches": 批次数, "empty_batches": 空返回批次数, "failed_batches": 异常批次数,
       "last_error": 最后一条批错误(诊断用)}
    行已过滤 int32 溢出哨兵; 金额单位 万元。

    `empty_retry`(2026-12-12): 空返回**不等于没有数据**。实测同一账户并发两个 THS
    会话时, 后到会话每条查询都返回空 DataFrame(不抛异常, SDK 日志里有
    `tcp read head error...`) —— 生产上表现为整轮扫描「返回空」。拿到空时补一次
    重试(0.5s 后新开会话), 并把空/异常批次如实计数, 供调用方判断是真无数据还是
    数据源故障, 不再一句「返回空(未登录)」糊过去。
    """
    import time as _time

    if l2 is None:
        from data_source.thsdk_l2 import THSDKL2

        l2 = THSDKL2()

    diagnostics: dict[str, str] = {}
    name_map, by_market = _load_codes_and_names(l2, diagnostics=diagnostics)
    universe = sum(len(v) for v in by_market.values())

    all_rows: list[dict] = []
    total_batches = sum(
        max(0, (len(by_market.get(m, [])) + batch_size - 1) // batch_size) for m in markets
    )
    done = 0
    empty_batches = 0
    failed_batches = 0
    last_error = ""
    for mkt in markets:
        codes = by_market.get(mkt, [])
        for i in range(0, len(codes), batch_size):
            batch = codes[i : i + batch_size]
            if not batch:
                continue
            rows = None
            err = ""
            for attempt in range(max(0, int(empty_retry)) + 1):
                try:
                    dde = l2.get_dde_flow(",".join(batch), market=mkt, detail=False)
                except Exception as e:  # noqa: BLE001 - 单批失败不拖垮整轮
                    err = f"{type(e).__name__}: {str(e)[:80]}"
                    break
                if dde is not None and len(dde):
                    rows = dde.to_dict("records")
                    break
                if attempt < int(empty_retry):
                    _time.sleep(0.5)  # 空返回多半是会话被并发顶掉 → 换一次会话重试
            done += 1
            if rows:
                all_rows.extend(rows)
            elif err:
                failed_batches += 1
                last_error = err
                logger.warning("[暗盘TOP] %s 第%d批失败: %s", mkt, i // batch_size, err)
            else:
                empty_batches += 1
            if progress is not None:
                try:
                    progress(done, total_batches, mkt)
                except Exception:  # noqa: BLE001 - 进度上报绝不影响扫描
                    pass

    rows = _normalize_rows(all_rows, name_map)
    return {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "universe": universe,
        "computed": len(rows),
        "rows": rows,
        "batches": total_batches,
        "empty_batches": empty_batches,
        "failed_batches": failed_batches,
        "last_error": last_error,
        "code_list_error": diagnostics.get("code_list_error"),
    }


def _normalize_rows(all_rows: list[dict], name_map: dict[str, str]) -> list[dict]:
    """thsdk DDE 原始行 → 归一化行(代码/名称/主力净流入(万)/净量/总额/口径)。

    过滤 int32 溢出哨兵值(盘后无真实数据的次新股返回 2^31-1/2^31 占位)。
    """
    def _f(v):
        try:
            return float(v)
        except (TypeError, ValueError):
            return None

    out: list[dict] = []
    for r in all_rows:
        raw_code = str(r.get("代码", ""))
        six = raw_code[4:] if raw_code[:4] in ("USHA", "USZA", "USTM") else raw_code
        main_net = _f(r.get("主力净流入"))
        if main_net is None:
            continue
        # 过滤 int32 溢出哨兵值(盘后无真实数据的次新股返回 2^31-1/2^31 占位)
        if abs(main_net) >= INT32_SENTINEL:
            continue
        # 主力净量同理过滤溢出(2147483648)。同花顺 DDE「主力净量」**非百分比/非占比**,
        # 精确量纲未登记 → 以中性名 main_net_vol 暴露(旧名 main_net_ratio 兼容别名, 已弃用)。
        ratio = _f(r.get("主力净量"))
        if ratio is not None and abs(ratio) >= INT32_SENTINEL:
            ratio = None
        total_amt = _f(r.get("总金额"))
        if total_amt is not None and abs(total_amt) >= INT32_SENTINEL:
            total_amt = None
        out.append(
            {
                "symbol": six,
                "name": name_map.get(six, ""),
                "ths_code": raw_code,
                "main_net_wan": round(main_net / 1e4, 2),       # 元 → 万元
                "main_net_vol": ratio,
                "main_net_ratio": ratio,  # deprecated 兼容别名(旧快照消费者)
                # 总金额溢出/缺失 → None(不编造成 0)
                "total_amount_wan": round(total_amt / 1e4, 2) if total_amt is not None else None,
                "source": "thsdk_dde",
                # P1(audit-20260915): 口径标签 — thsdk DDE 同花顺大单口径, 禁用于主力意图判定
                "caliber": "ths",
            }
        )
    return out


def attach_tck_dark(top: list[dict], positions_symbols: list[str]) -> list[dict]:
    """.tck 融合: 对持仓股且有 .tck 文件的, 附加委托号级精确暗盘净额。

    不覆盖 main_net_wan(主力资金流), 而是并列加 tck_dark_net 字段,
    让使用者自行对照「主力资金」与「委托号级暗盘」两个口径。
    """
    from src.core.postmarket_review import dark_review_from_tck

    syms = set(positions_symbols)
    out = []
    for item in top:
        it = dict(item)
        if item["symbol"] in syms:
            try:
                rev = dark_review_from_tck(item["symbol"])
                if rev.get("available"):
                    it["tck_dark_net_wan"] = round((rev.get("main_net") or 0.0) / 1e4, 2)
                    it["tck_available"] = True
                else:
                    it["tck_available"] = False
            except Exception as e:  # noqa: BLE001
                logger.debug("[暗盘TOP] .tck 融合失败 %s: %s", item["symbol"], e)
                it["tck_available"] = False
        out.append(it)
    return out
