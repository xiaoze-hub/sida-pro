"""盘前分析 Agent - 开盘前展望今日走势"""

from src.bootstrap.agents import register_agent
import asyncio
import logging
import re
import time
from collections import Counter
from datetime import datetime, date, timedelta
from pathlib import Path
from typing import Any

from src.agents.base import BaseAgent, AgentContext, AnalysisResult, apply_scene_binding
from src.core.ai_client import LLMDegradedError


def _resolve_user_id(context: AgentContext) -> str | None:
    """M3(2026-08-23): 提取 Agent 触发用户 UUID, 系统调度/批量任务返回 None。"""
    user = getattr(context, "user", None)
    if user is None:
        return None
    return getattr(user, "id", None)


def build_history_raw_data(data: dict, *, extra: dict | None = None) -> dict:
    """报告落库的 raw_data 白名单（**不要改成整个 `data` 直存**）。

    2026-11-12 复审: 白名单漏了 `demon_factors` / `demon_factors_frozen_at` /
    `demon_factors_preopen` / `demon_factors_source`, 正文按冻结快照写出了「股性分 88」,
    账本却因为拿不到凭证一律 unknown —— 同一份报告两处矛盾。这里把生成时冻结的凭证
    和可核验来源一起带上, 账本与正文才有同一个事实来源。

    注意 `timestamp` 是**整份报告采集完成时刻**, 不是因子快照的采样时点, 不能拿来
    兜底证明盘前可见(见 `premarket_ambush.demon_evidence_verified`)。
    """
    raw = {
        "us_indices": data.get("us_indices"),
        "global_indices": data.get("global_indices"),
        "timestamp": data.get("timestamp"),
        # 报告版本身份: 盘前凭证只认与这份 raw_data 相同 run_trace_id 的采样(2026-11-12 P0)
        "run_trace_id": data.get("run_trace_id"),
        # 生成时冻结的股性因子快照 + 带时区采样时点 + 可核验来源/一致性指纹
        "demon_factors": data.get("demon_factors"),
        "demon_factors_asof": data.get("demon_factors_asof"),
        "demon_factors_dropped": data.get("demon_factors_dropped"),
        "demon_factors_frozen_at": data.get("demon_factors_frozen_at"),
        "demon_factors_preopen": data.get("demon_factors_preopen"),
        "demon_factors_source": data.get("demon_factors_source"),
        "demon_factors_sha256": data.get("demon_factors_sha256"),
    }
    if extra:
        raw.update(extra)
    return raw


def _report_date(data: dict) -> date | None:
    """报告交易日(来自带时区的采集时间); 解析不了 → None, 由 save_analysis 用今天兜底。"""
    from src.core.premarket_ambush import _norm_day

    day = _norm_day(data.get("timestamp"))
    if day is None:
        return None
    try:
        return date.fromisoformat(day)
    except ValueError:
        return None
from src.core.signals import SignalPackBuilder
from src.core.analysis_history import save_analysis, get_latest_analysis
from src.core.timezone import beijing_now
from src.core.premarket_ambush import factor_snapshot_fingerprint
from src.core.cn_symbol import get_cn_prefix
from src.core.suggestion_pool import save_suggestion
from src.core.context_builder import ContextBuilder
from src.core.context_store import (
    save_agent_context_run,
    save_agent_prediction_outcome,
)
from src.core.signals.structured_output import (
    TAG_START,
    strip_tagged_json,
    try_extract_tagged_json,
)
from src.core.log_context import get_log_context
from src.models.market import MarketCode

logger = logging.getLogger(__name__)

# 盘前建议类型映射
PREMARKET_ACTION_MAP = {
    "准备建仓": {"action": "buy", "label": "准备建仓"},
    "准备加仓": {"action": "add", "label": "准备加仓"},
    "准备减仓": {"action": "reduce", "label": "准备减仓"},
    "设置预警": {"action": "alert", "label": "设置预警"},
    "观望": {"action": "watch", "label": "观望"},
}

PROMPT_PATH = Path(__file__).parent.parent.parent / "prompts" / "premarket_outlook.txt"


@register_agent("premarket_outlook")
class PremarketOutlookAgent(BaseAgent):
    # 2026-10-20: LLM 429/超时时不再"整份不推" —— 已采集到的客观数据必须送到用户手上
    # （盘前 09:05 的事实比全有全无更有价值）。
    allow_degraded_notify = True
    """盘前分析 Agent"""

    name = "premarket_outlook"
    display_name = "盘前分析"
    description = "开盘前综合昨日分析和隔夜信息，展望今日走势"

    async def collect(self, context: AgentContext) -> dict:
        """采集盘前数据"""
        trace_id = (
            get_log_context().get("trace_id")
            or datetime.now().strftime("%m%d%H%M%S%f")[-10:]
        )
        start_ts = time.monotonic()
        symbols = [s.symbol for s in context.watchlist]
        logger.info(
            "[%s] 盘前分析采集开始: watchlist=%s symbols=%s",
            trace_id,
            len(symbols),
            ",".join(symbols[:12]),
        )

        # 1. 获取昨日盘后分析
        yesterday_analysis = get_latest_analysis(
            agent_name="daily_report",
            stock_symbol="*",
            before_date=date.today(),
            user_id=getattr(getattr(context, "user", None), "id", None),
            role=getattr(getattr(context, "user", None), "role", None),
        )
        logger.info(
            "[%s] 昨日盘后回顾: exists=%s content_chars=%s",
            trace_id,
            bool(yesterday_analysis and yesterday_analysis.content),
            len((yesterday_analysis.content if yesterday_analysis else "") or ""),
        )

        # 2. 获取美股指数（隔夜表现）
        us_indices = []
        try:
            from src.core.marketdata_client import get_market_data

            items = get_market_data().index_quotes(["usDJI", "usIXIC", "usINX"])
            for item in items:
                us_indices.append(
                    {
                        "name": item.get("name") or item.get("symbol"),
                        "current": item.get("current_price"),
                        "change_pct": item.get("change_pct"),
                    }
                )
        except Exception as e:
            logger.warning("[%s] 获取美股指数失败: %s", trace_id, e)
        logger.info("[%s] 隔夜指数采集完成: count=%s", trace_id, len(us_indices))

        # 2b. 亚太市场 + 美股期货(yahoo, 免费无 key): 盘前情绪锚
        global_indices: dict = {}
        try:
            from src.core.global_indices import fetch_global_indices

            global_indices = fetch_global_indices()
        except Exception as e:
            logger.warning("[%s] 全球指数采集失败: %s", trace_id, e)

        # 3/4. SignalPack（技术面+持仓+新闻）
        builder = SignalPackBuilder()
        sym_list = [(s.symbol, s.market, s.name) for s in context.watchlist]
        packs = await builder.build_for_symbols(
            symbols=sym_list,
            include_news=True,
            news_hours=72,
            portfolio=context.portfolio,
            include_technical=True,
            include_capital_flow=True,
            include_events=True,
            events_days=7,
        )
        quote_ok = 0
        technical_ok = 0
        news_total = 0
        event_total = 0
        for sym in symbols:
            pack = packs.get(sym)
            if pack and pack.quote:
                quote_ok += 1
            tech = (pack.technical if pack else None) or {}
            if tech and not tech.get("error"):
                technical_ok += 1
            news_total += len((pack.news.items if (pack and pack.news) else []) or [])
            event_total += len((pack.events.items if (pack and pack.events) else []) or [])
        logger.info(
            "[%s] SignalPack完成: total=%s quote_ok=%s technical_ok=%s news_items=%s events=%s",
            trace_id,
            len(symbols),
            quote_ok,
            technical_ok,
            news_total,
            event_total,
        )

        context_builder = ContextBuilder()
        context_pack = await context_builder.build_symbol_contexts(
            agent_name=self.name,
            context=context,
            packs=packs,
            realtime_hours=12,
            extended_hours=72,
            history_days=30,
            kline_days=120,
            persist_snapshot=True,
        )
        symbol_contexts = context_pack.get("symbols", {}) or {}
        quality_overview = context_pack.get("quality_overview", {}) or {}
        low_quality = []
        for sym, item in symbol_contexts.items():
            score = ((item.get("data_quality") or {}).get("score") or 0)
            if int(score) < 70:
                low_quality.append(f"{sym}:{score}")
        logger.info(
            "[%s] 上下文构建完成: symbol_ctx=%s avg=%s min=%s max=%s low_quality=%s",
            trace_id,
            len(symbol_contexts),
            quality_overview.get("avg_score", 0),
            quality_overview.get("min_score", 0),
            quality_overview.get("max_score", 0),
            ",".join(low_quality[:8]) if low_quality else "-",
        )

        # Flatten news for headline section (优先实时，其次扩展，再次历史记忆)
        news_items = []
        try:
            seen = set()
            for sym in [s.symbol for s in context.watchlist]:
                ctx = symbol_contexts.get(sym) or {}
                layered = (ctx.get("news") or {})
                candidates = (
                    layered.get("realtime")
                    or layered.get("extended")
                    or layered.get("history")
                    or []
                )
                for it in candidates[:3]:
                    key = (it.get("source"), it.get("external_id"), it.get("title"))
                    if key in seen:
                        continue
                    seen.add(key)
                    news_items.append(
                        {
                            "source": it.get("source"),
                            "title": it.get("title"),
                            "content": it.get("content") or "",
                            "time": str(it.get("time") or "").split(" ")[-1],
                            "symbols": it.get("symbols") or [sym],
                            "importance": it.get("importance") or 0,
                            "url": it.get("url"),
                        }
                    )
                    if len(news_items) >= 10:
                        break
                if len(news_items) >= 10:
                    break
        except Exception as e:
            logger.warning("[%s] 头条新闻组装失败: %s", trace_id, e)
            news_items = []
        logger.info("[%s] 头条新闻组装完成: count=%s", trace_id, len(news_items))
        logger.info(
            "[%s] 盘前分析采集完成: elapsed_ms=%s",
            trace_id,
            int((time.monotonic() - start_ts) * 1000),
        )

        # 5. 市场情绪(涨停池 + 连板梯队 + 指数快照)
        market_sentiment = {}
        try:
            from src.collectors.market_sentiment_collector import (
                MarketSentimentCollector,
            )

            senti = MarketSentimentCollector()
            summary = senti.get_sentiment_summary()
            indices = senti.get_index_snapshot()
            sectors = senti.get_sector_rotation()
            market_sentiment = {
                "sentiment": summary,
                "indices": indices,
                "sectors": sectors,
            }
            logger.info(
                "[%s] 市场情绪采集完成: limit_up=%s max_streak=%s",
                trace_id,
                (summary or {}).get("limit_up_count", "-"),
                (summary or {}).get("max_streak", "-"),
            )
        except Exception as e:
            logger.warning("[%s] 市场情绪采集失败: %s", trace_id, e)
            market_sentiment = {}

        # 6. 事件驱动扫描(核心:提前发现题材,不追涨停)
        #    全网事件流: 大宗涨价 + 全球重磅科技/低空突发 双轨制
        #    未来催化日历: 未来 3 天事件
        event_stream = []
        catalyst = {}
        try:
            from src.collectors.wudao_mcp_client import WudaoMCPClient

            wclient = WudaoMCPClient()
            ev_resp1 = wclient.call_tool(
                "cls_news",
                {
                    "keyword": "涨价,停产,限产,事故,灾害,战争,地震,台风,减产,提价,涨价函",
                    "hoursAgo": 48,
                    "limit": 30,
                    "format": "json",
                },
            )
            ev_resp2 = wclient.call_tool(
                "cls_news",
                {
                    "keyword": "低空,飞行汽车,特斯拉,马斯克,SpaceX,机器人,算力,eVTOL,航空",
                    "hoursAgo": 24,
                    "limit": 30,
                    "format": "json",
                },
            )
            rows1 = (ev_resp1 or {}).get("rows") or []
            rows2 = (ev_resp2 or {}).get("rows") or []
            seen_content = set()
            for it in (rows1 + rows2):
                if not isinstance(it, dict):
                    continue
                cnt = (it.get("content") or "").strip()
                if not cnt or cnt[:50] in seen_content:
                    continue
                seen_content.add(cnt[:50])
                event_stream.append(
                    {
                        "time": it.get("fullTime") or it.get("time") or "",
                        "level": it.get("level") or "",
                        "content": cnt[:200],
                        "subjects": it.get("subjects") or [],
                        "ref": it.get("ref") or "",
                    }
                )
                if len(event_stream) >= 40:
                    break
            cat_resp = wclient.call_tool(
                "market_catalyst_calendar",
                {"startDate": datetime.now().strftime("%Y-%m-%d"), "endDate": (datetime.now() + timedelta(days=3)).strftime("%Y-%m-%d")},
            )
            if isinstance(cat_resp, dict):
                catalyst = cat_resp
            logger.info(
                "[%s] 事件驱动扫描完成: events=%s catalyst=%s",
                trace_id,
                len(event_stream),
                bool(catalyst),
            )
        except Exception as e:
            logger.warning("[%s] 事件驱动扫描失败: %s", trace_id, e)
            event_stream = []
            catalyst = {}

        # 6.5 个股事件催化预期差(DeepSeek 推理: 当日公告→催化信号+受益链+预期差)
        #     对 watchlist 的 A 股标的并发调 event_catalyst_engine, 输出每只的
        #     预期差分(利好未反应=高预期差=潜伏价值)。限制并发数量防盘前过慢。
        catalyst_analysis: dict[str, dict] = {}
        try:
            import asyncio

            from src.core.event_catalyst_engine import analyze_event_catalyst

            cn_symbols = [
                s.symbol for s in context.watchlist
                if (getattr(s.market, "value", None) or str(s.market)) == "CN"
            ]
            cn_symbols = cn_symbols[:8]

            async def _one_catalyst(sym: str):
                return sym, await asyncio.to_thread(analyze_event_catalyst, sym)

            results = await asyncio.gather(
                *[_one_catalyst(s) for s in cn_symbols], return_exceptions=True
            )
            for item in results:
                if isinstance(item, tuple) and item[1]:
                    catalyst_analysis[item[0]] = item[1]
            logger.info(
                "[%s] 个股事件催化预期差完成: %s/%s",
                trace_id,
                len(catalyst_analysis),
                len(cn_symbols),
            )
        except Exception as e:
            logger.warning("[%s] 个股事件催化预期差失败: %s", trace_id, e)
            catalyst_analysis = {}

        # 6.6 本地未来催化日历(解禁/宏观窗口30天, CKPT1, 失败降级空列表)
        catalyst_local: list = []
        try:
            from src.core.catalyst_calendar import get_calendar

            catalyst_local = get_calendar(30)
            logger.info("[%s] 本地催化日历完成: %s 条", trace_id, len(catalyst_local))
        except Exception as e:
            logger.warning("[%s] 本地催化日历失败: %s", trace_id, e)
            catalyst_local = []

        # 6.7 埋伏榜(规则漏斗 Top8 → LLM 预期差 → 受益落代码, CKPT3+4)
        #     2026-09-07 hotfix: 事件流 subjects 落代码后并入漏斗(事件优先,
        #     同 symbol 去重时事件项在前)。此前只吃本地日历, 无 symbol 的
        #     宏观项多时直接空榜(如 2026-09-07 早盘: 日历 3 条全无 symbol)。
        ambush_list: list = []
        try:
            from src.core.catalyst_screener import build_ambush_list, events_to_calendar

            event_cal = events_to_calendar(event_stream)
            merged_cal = event_cal + (catalyst_local or [])
            ambush_list = await asyncio.to_thread(build_ambush_list, merged_cal, None, 8)
            logger.info(
                "[%s] 埋伏榜完成: %s 条(日历=%s 事件=%s)",
                trace_id,
                len(ambush_list),
                len(catalyst_local),
                len(event_cal),
            )
        except Exception as e:
            logger.warning("[%s] 埋伏榜失败: %s", trace_id, e)
            ambush_list = []

        # 6.8 情绪周期 + 四维埋伏评分(批次C C1/C2/C3) + 妖股因子先锋组(批次C×B 集成)
        mood: dict = {}
        ambush_scored: list = []
        demon_factors: dict = {}
        demon_factors_asof = None
        demon_factors_dropped: list[str] = []
        demon_factors_frozen_at = None
        demon_factors_preopen = False
        demon_factors_evidence = None
        try:
            from src.core.ambush_score import enrich_ambush_list
            from src.core.mood_cycle import current_mood

            mood = current_mood()
            try:
                from src.core.demon_factors import top_demon_factors
                from src.core.premarket_ambush import filter_demon_for_generation
                from src.core.premarket_factor_evidence import (
                    SOURCE_TOP_N,
                    build_snapshot_evidence,
                )

                # 扩大至 Top 50，确保覆盖主线题材中的潜在妖股先锋
                # `_sampled` 是**真实读到的原始快照**(过滤前), 落凭证用这一份; 展示/正文用
                # 门禁过滤后的 kept —— 账本拿到原始样本才能复核「剔除」这一步没做错。
                _sampled = top_demon_factors(50)
                # PIT(2026-11-12, 复审修正): 因子表是每股一行的**当前快照**。生成时看到的
                # 就是当时可见的, 所以这里按「实际完成采样的时点」判定: 09:30 前完成采样时,
                # 当天早上算的快照(factor_date=D)确实已存在; 收盘后重生成时 factor_date=D
                # 已含当天封板事件 → 剔除。保留行只标快照日, 不宣称数据已截至 D-1。
                # 时点必须**带时区**且来自采样完成那一刻(不是报告 timestamp 兜底)。
                _frozen_at = beijing_now()
                _pit = filter_demon_for_generation(
                    _sampled or {},
                    _frozen_at.strftime("%Y-%m-%d"),
                    generated_at=_frozen_at.isoformat(),
                )
                demon_factors = _pit["kept"]
                demon_factors_asof = _pit["asof"]
                demon_factors_dropped = _pit["dropped"]
                demon_factors_preopen = bool(_pit.get("preopen"))
                if _sampled:
                    # 只有真实拿到快照才记凭证时点; 空采样不写「看起来像采样过」的时间。
                    demon_factors_frozen_at = _pit.get("generated_at")
                    demon_factors_evidence = build_snapshot_evidence(
                        snapshot=_sampled,
                        frozen_at=demon_factors_frozen_at,
                        report_day=_frozen_at.strftime("%Y-%m-%d"),
                        dropped=demon_factors_dropped,
                        asof=demon_factors_asof,
                        source=SOURCE_TOP_N,
                        # 绑定到「这一次报告运行」, 账本才不会把同日其他版本的凭证挂过来
                        run_trace_id=trace_id,
                    )
                else:
                    demon_factors_frozen_at = None
                    demon_factors_evidence = None
            except Exception as e:  # noqa: BLE001
                logger.debug("[%s] 先锋组因子不可用: %s", trace_id, e)
            ambush_scored = await asyncio.to_thread(
                enrich_ambush_list,
                ambush_list,
                mood,
                catalyst_local,
                None,
                None,
                None,
                demon_factors,
            )
            # D 批次复盘闭环: 埋伏候选 emit 时快照(禁推候选不入库)
            try:
                from src.core.signal_review import record_signal

                for a in ambush_scored:
                    if a.get("action", "").startswith("禁推"):
                        continue
                    record_signal(
                        "ambush_candidate",
                        a.get("symbol", ""),
                        direction="long",
                        strength=a.get("ambush_total"),
                        payload={
                            "catalyst": a.get("catalyst"),
                            "catalyst_type": a.get("catalyst_type"),
                            "catalyst_date": a.get("catalyst_date"),
                            "gap": a.get("gap"),
                            "dims": a.get("dims"),
                        },
                    )
            except Exception as e:  # noqa: BLE001
                logger.debug("[%s] 候选快照落库失败: %s", trace_id, e)
            logger.info(
                "[%s] 四维埋伏评分完成: %s 条, 情绪=%s, 先锋组=%s(快照日<=%s, 剔除=%s)",
                trace_id,
                len(ambush_scored),
                (mood or {}).get("label", "无数据"),
                len(demon_factors),
                demon_factors_asof or "无",
                len(demon_factors_dropped),
            )
        except Exception as e:  # noqa: BLE001
            logger.warning("[%s] 四维埋伏评分失败: %s", trace_id, e)
            ambush_scored = []

        # 6.9 期货价格证据(批次C C5, 2026-09-06): 新浪公开接口, 失败降级事件文本版;
        #     nf_ 字段口径未实测 → 解析失败 available=False 绝不编造轮动信号
        futures_snapshot: dict = {}
        try:
            from src.core.commodity_quotes import fetch_snapshot

            futures_snapshot = await asyncio.to_thread(fetch_snapshot)
            logger.info(
                "[%s] 期货快照: available=%s items=%s",
                trace_id,
                futures_snapshot.get("available"),
                len(futures_snapshot.get("items") or []),
            )
        except Exception as e:  # noqa: BLE001
            logger.warning("[%s] 期货快照失败: %s", trace_id, e)
            futures_snapshot = {}

        # 4.5 通达信问小达投研查询(盘前: 主力净流入/题材资金流向/强势板块)
        tdx_wenda: dict = {}
        try:
            from src.collectors.tdx_collector import collect_wenda

            tdx_wenda = collect_wenda(
                [
                    "今日主力净流入前10的A股",
                    "今日涨幅前10的概念板块",
                    "近3日主力净流入前10的半导体",
                ]
            )
            logger.info(
                "[%s] TDX 问小达采集完成: %s/%s 成功",
                trace_id,
                sum(1 for v in tdx_wenda.values() if v),
                len(tdx_wenda),
            )
        except Exception as e:
            logger.warning("[%s] TDX 问小达采集失败: %s", trace_id, e)
            tdx_wenda = {}

        # 6.7 突发科技/大宗题材映射全市场标的(突破自选股沙盒限制)
        theme_candidates = []
        try:
            import asyncio

            from src.core.theme_candidate_mapper import build_fullmarket_theme_candidates

            theme_candidates = await asyncio.to_thread(build_fullmarket_theme_candidates, event_stream)
            logger.info("[%s] 突发题材全市场候选映射完成: %s 个题材", trace_id, len(theme_candidates))
        except Exception as e:
            logger.warning("[%s] 突发题材映射失败: %s", trace_id, e)
            theme_candidates = []

        return {
            "yesterday_analysis": yesterday_analysis.content
            if yesterday_analysis
            else None,
            "us_indices": us_indices,
            "global_indices": global_indices,
            "signal_packs": packs,
            "symbol_contexts": symbol_contexts,
            "quality_overview": quality_overview,
            "news": news_items,
            "market_sentiment": market_sentiment,
            "event_stream": event_stream,
            "theme_candidates": theme_candidates,
            "catalyst": catalyst,
            "catalyst_local": catalyst_local,
            "ambush_list": ambush_list,
            "ambush_scored": ambush_scored,
            "mood": mood,
            "demon_factors": demon_factors,
            "demon_factors_asof": demon_factors_asof,
            "demon_factors_dropped": demon_factors_dropped,
            # 生成时冻结凭证: 历史页只认这份快照 + 这个时点(见 demon_evidence_from_record)
            "demon_factors_frozen_at": demon_factors_frozen_at,
            "demon_factors_preopen": demon_factors_preopen,
            # 可核验来源与一致性指纹。注意 raw_data 里存的是**过滤后**的 kept, 所以这里的
            # 指纹按 kept 计算(与 raw_data 自洽); 追加式凭证里另存原始样本的指纹。
            # 指纹**不**证明来源/时点, 只检测存储内容是否一致。
            "demon_factors_source": demon_factors_evidence["source"]
            if demon_factors_evidence
            else None,
            "demon_factors_sha256": (
                factor_snapshot_fingerprint(demon_factors) if demon_factors else None
            ),
            # 追加式落库用的凭证(不参与覆盖); 无真实采样时为 None
            "_demon_evidence": demon_factors_evidence,
            "futures_snapshot": futures_snapshot,
            "catalyst_analysis": catalyst_analysis,
            "tdx_wenda": tdx_wenda,
            # 数据采集完成时刻(带时区)。注意: 它**不是**股性因子快照的采样时点,
            # 不能拿来兜底证明盘前可见(见 demon_evidence_verified)。
            "timestamp": beijing_now().isoformat(timespec="seconds"),
            "run_trace_id": trace_id,
        }

    # ─────────── 2026-10-20 Harness 优化：事实快报 / 上下文预算 ───────────

    _BUDGET_DROP_ORDER = ("突发重磅科技", "通达信问小达", "相关新闻资讯", "近48小时事件流", "埋伏榜")

    @staticmethod
    def _fmt_pct(v) -> str:
        try:
            f = float(v)
        except (TypeError, ValueError):
            return "—"
        return f"{f:+.2f}%"

    def _build_fact_brief(self, data: dict, context: AgentContext, reason: str) -> str:
        """LLM 不可用时，用已采集到的数据渲染一份纯事实快报（零推测、缺失即略）。"""
        lines: list[str] = [
            f"> AI 解读本轮不可用（{reason}）。以下为已采集到的客观数据，未做任何推断。",
            "",
            f"## 时间\n{(data.get('timestamp') or '')[:16].replace('T', ' ')}",
        ]

        def block(title: str, rows: list[str]) -> None:
            if rows:
                lines.extend([f"## {title}"] + rows + [""])

        # 隔夜/外围
        rows = []
        for it in (data.get("us_indices") or [])[:5]:
            if isinstance(it, dict):
                rows.append(f"- {it.get('name') or it.get('symbol')}: {it.get('current')} {self._fmt_pct(it.get('change_pct'))}")
        gi = data.get("global_indices") or {}
        if isinstance(gi, dict):
            for key, label in (("asia", "亚太"), ("futures", "美股期货")):
                for it in (gi.get(key) or [])[:6]:
                    if isinstance(it, dict) and it.get("name"):
                        rows.append(f"- {label}·{it.get('name')}: {it.get('current')} {self._fmt_pct(it.get('change_pct'))}")
        block("隔夜与外围", rows)

        # 情绪
        mood = data.get("mood") or {}
        if isinstance(mood, dict) and mood:
            bits = [f"{mood.get('stage') or mood.get('phase') or '—'}",
                    f"温度 {mood.get('temperature', '—')}",
                    f"涨停 {mood.get('limit_up', '—')} / 跌停 {mood.get('limit_down', '—')}"]
            block("市场情绪", ["- " + " · ".join(bits)])

        # 事件流
        rows = []
        for ev in (data.get("event_stream") or [])[:6]:
            title = getattr(ev, "title", None) or (ev.get("title") if isinstance(ev, dict) else None)
            if title:
                rows.append(f"- {title}")
        block("近 48 小时事件", rows)

        # 题材候选（全市场，不受自选股限制）
        rows = []
        for tc in (data.get("theme_candidates") or [])[:5]:
            if isinstance(tc, dict):
                names = "、".join([(x.get("name") or x.get("symbol") or "") for x in (tc.get("leaders") or [])[:3] if isinstance(x, dict)])
                if tc.get("theme"):
                    rows.append(f"- {tc.get('theme')}: {names or '未匹配到龙头'}")
        block("题材与龙头候选", rows)

        # 自选股
        rows = []
        packs = data.get("signal_packs") or {}
        for st in context.watchlist[:8]:
            pack = packs.get(st.symbol)
            q = getattr(pack, "quote", None) if pack else None
            price = getattr(q, "current_price", None) if q else None
            pct = getattr(q, "change_pct", None) if q else None
            rows.append(f"- {st.name}({st.symbol}): {price if price is not None else '—'} {self._fmt_pct(pct)}")
        block("自选股快照", rows)

        # 数据源质量（缺失即真相的一部分）
        qo = data.get("quality_overview") or {}
        if isinstance(qo, dict) and qo:
            failed = qo.get("failed") or qo.get("missing") or []
            if failed:
                block("本轮缺失的数据源", [f"- {x}" for x in list(failed)[:8]])

        return "\n".join(lines).strip()

    def _apply_context_budget(self, user_content: str, limit: int = 24000) -> tuple[str, list[str]]:
        """按预算裁剪上下文：超限时按优先级整段丢弃（不截半句，避免模型读到半截事实）。"""
        if len(user_content) <= limit:
            return user_content, []
        lines = user_content.split("\n")
        # 以 "## " 开头切块，保留前导块
        blocks: list[tuple[str, list[str]]] = []
        cur_head, cur_body = "", []
        for ln in lines:
            if ln.startswith("## "):
                blocks.append((cur_head, cur_body))
                cur_head, cur_body = ln, []
            else:
                cur_body.append(ln)
        blocks.append((cur_head, cur_body))

        dropped: list[str] = []
        for keyword in self._BUDGET_DROP_ORDER:
            if len("\n".join(sum(([h] + b for h, b in blocks), []))) <= limit:
                break
            for i, (head, body) in enumerate(blocks):
                if keyword in head and head:
                    dropped.append(head[3:].strip())
                    blocks[i] = ("", [])
                    break
        merged = "\n".join(sum(([h] + b if h else b for h, b in blocks), []))
        if dropped:
            merged = f"> 上下文已按预算省略：{'、'.join(dropped)}（当日该段过长）\n\n" + merged
        return merged, dropped

    def build_prompt(self, data: dict, context: AgentContext) -> tuple[str, str]:
        """构建盘前分析 Prompt"""
        system_prompt = PROMPT_PATH.read_text(encoding="utf-8")

        # 辅助函数(2026-08-23 M6 升级): None/NaN/Inf/字符串/异常 → 返回 default
        import math
        def safe_num(value, default=0):
            if value is None:
                return default
            try:
                f = float(value)
            except (TypeError, ValueError):
                return default
            if math.isnan(f) or math.isinf(f):
                return default
            return f

        def fmt_pct(value) -> str:
            if value is None:
                return "N/A"
            try:
                return f"{float(value):+.1f}%"
            except Exception:
                return "N/A"

        lines = []
        from src.core.premarket_ambush import _norm_day
        from src.core.premarket_factor_evidence import preopen_flag

        _collected_at = str(data.get("timestamp") or "")
        _report_day = _norm_day(_collected_at) or datetime.now().strftime("%Y-%m-%d")
        _gen_preopen = preopen_flag(data.get("demon_factors_frozen_at"), _report_day)
        if _gen_preopen is True:
            lines.append(f"## 日期：{_report_day} 盘前\n")
        else:
            # 盘后/开盘后重跑: 标题不能再自称「盘前」, 否则模型与读者都会把事后信息当盘前结论。
            _at = _collected_at[:19].replace("T", " ") or "时点未知"
            _label = "非盘前生成" if _gen_preopen is False else "生成时点不可证明为盘前"
            lines.append(f"## 日期：{_report_day} {_label}（实际采集 {_at}）\n")
            lines.append(
                "> 本次生成不在报告日盘前窗口(09:30 前): 不得把当日盘中/收盘信息当作盘前已知, "
                "本期输出不作为当日盘前候选。\n"
            )
        # PIT(2026-11-12): 写明数据采集时点与盘前口径 —— 模型不得把报告日当天收盘、
        # 或报告日重算的股性因子快照当成"盘前已知"的信息写进结论。
        _ts = _collected_at[:16].replace("T", " ")
        if _ts:
            lines.append(
                f"> 数据采集时点：{_ts}。盘前信号只用该时点**之前已收盘**的数据；"
                "报告日当天收盘不属于盘前可得信息，不要引用。股性因子是采集时冻结的快照"
                "（见下方快照日），快照日只说明上次计算日，不代表数据已截至报告日前一交易日。\n"
            )
        symbol_contexts = data.get("symbol_contexts", {}) or {}
        quality_overview = data.get("quality_overview", {}) or {}

        if quality_overview:
            lines.append("## 上下文质量概览")
            lines.append(
                f"- 平均质量分：{quality_overview.get('avg_score', 0)}（最低 {quality_overview.get('min_score', 0)} / 最高 {quality_overview.get('max_score', 0)}）"
            )
            global_topic = (quality_overview.get("global_news_topic") or {})
            if global_topic.get("summary"):
                lines.append(f"- 历史新闻主题：{global_topic.get('summary')}")
            lines.append("")

        # 昨日分析回顾
        if data.get("yesterday_analysis"):
            lines.append("## 昨日盘后分析回顾")
            # 截取前 500 字，避免过长
            content = data["yesterday_analysis"]
            if len(content) > 500:
                content = content[:500] + "..."
            lines.append(content)
            lines.append("")

        # 隔夜美股表现
        if data.get("us_indices"):
            lines.append("## 隔夜美股表现")
            for idx in data["us_indices"]:
                chg = safe_num(idx.get("change_pct"), 0)
                current = safe_num(idx.get("current"), 0)
                direction = (
                    "↑"
                    if chg > 0
                    else "↓"
                    if chg < 0
                    else "→"
                )
                lines.append(
                    f"- {idx.get('name')}: {current:.2f} {direction} {chg:+.2f}%"
                )
            lines.append("")

        # 亚太市场 + 美股期货(盘前情绪锚)
        gi = data.get("global_indices") or {}
        if gi:
            lines.append("## 亚太市场与隔夜衍生品")
            futures = ["纳指100期货", "道指期货", "标普期货"]
            apac = ["日经225", "韩国KOSPI", "台湾加权", "恒生指数"]
            for group, title in ((futures, "美股股指期货(实时,反映隔夜情绪延续)"), (apac, "亚太主要指数")):
                rows = [(n, gi[n]) for n in group if n in gi]
                if not rows:
                    continue
                lines.append(f"### {title}")
                for n, v in rows:
                    chg = v.get("change_pct")
                    price = safe_num(v.get("price"), 0)
                    if chg is None:
                        lines.append(f"- {n}: {price:.2f}(涨跌幅无数据)")
                    else:
                        d = "↑" if chg > 0 else ("↓" if chg < 0 else "→")
                        lines.append(f"- {n}: {price:.2f} {d} {chg:+.2f}%")
                lines.append("")
            lines.append(
                "> 参考口径: 美股三大指数为上一交易日收盘;期货与亚太指数为最新报价。"
                "日经/韩国/台湾开盘早于A股,其早盘表现是A股情绪的直接前导;"
                "美股期货为盘后/盘中定价,反映隔夜消息面。"
            )
            lines.append("")

        # 市场情绪(涨停池 + 连板梯队 + 指数)
        ms = data.get("market_sentiment", {}) or {}
        if ms.get("sentiment") and not (ms["sentiment"] or {}).get("error"):
            senti = ms["sentiment"]
            lines.append("## 市场情绪")
            lines.append(
                f"- 涨停家数：{senti.get('limit_up_count', '-')}，最高连板：{senti.get('max_streak', '-')} 板"
            )
            ladder = senti.get("ladder", {})
            if ladder:
                ladder_str = "，".join(
                    f"{k}板×{v}家" for k, v in list(ladder.items())[:5]
                )
                lines.append(f"- 连板梯队：{ladder_str}")
            top_stocks = senti.get("top_stocks", [])
            if top_stocks:
                lines.append(f"- 最高板：{'、'.join(top_stocks)}")
            lines.append("")
        if ms.get("indices"):
            lines.append("## 主要指数")
            for idx in ms["indices"]:
                direction = "↑" if idx.get("pct", 0) > 0 else "↓" if idx.get("pct", 0) < 0 else "→"
                lines.append(
                    f"- {idx.get('name')}: {idx.get('price', 0):.2f} {direction} {idx.get('pct', 0):+.2f}%"
                )
            lines.append("")

        # 涨停板块分布(主线题材反推,仅用于情绪判断,不用于选股推荐)
        sectors = ms.get("sectors", {}) or {}
        senti = (ms.get("sentiment") or {})
        top_sectors = senti.get("top_sectors", [])
        if top_sectors:
            lines.append("## 涨停板块分布")
            parts = [f"{s.get('name')}×{s.get('count')}" for s in top_sectors]
            lines.append(f"- {'，'.join(parts)}")
            lines.append("")

        # 事件驱动扫描(核心:提前发现题材,不追涨停)
        # 近48h全网事件(涨价/停产/灾害/战争/政策) → 受益题材推理的输入
        ev = data.get("event_stream", []) or []
        if ev:
            lines.append("## 近48小时事件流(事件驱动扫描)")
            for e in ev[:15]:
                level_tag = {"A": "🔴", "B": "🟠"}.get(e.get("level") or "", "")
                lines.append(f"- [{e.get('time')}] {level_tag}{e.get('content')}")
                subs = e.get("subjects") or []
                if subs:
                    lines.append(f"  - 主题: {'、'.join(str(s) for s in subs[:4])}")
            lines.append("")
            lines.append("> 以上事件是'提前发现题材'的核心输入: 每个事件 → 受益板块 → 潜伏标的(未涨停)。不要用涨停池选股(那是追高)。")
            lines.append("")

        # 个股事件催化预期差(DeepSeek 推理: 当日公告→催化信号+受益链+预期差)
        # 仅自选/持仓 A 股标的, 有当日公告才出现; 预期差高 = 潜伏价值大
        # 埋伏榜(LLM 已审+落代码, 规则漏斗 Top8, 观察池直接用, 勿重复论证)
        ca = data.get("catalyst_analysis", {}) or {}
        if ca:
            lines.append("## 个股事件催化与预期差(当日公告 AI 推理)")
            for sym, r in ca.items():
                if not isinstance(r, dict):
                    continue
                gap = r.get("expectation_gap") or {}
                pool = r.get("beneficiary_pool") or []
                lines.append(
                    f"- [{sym}] {r.get('catalyst')} | 方向:{r.get('direction')} | "
                    f"置信度:{r.get('confidence')} | 预期差:{gap.get('level')}"
                )
                if pool:
                    lines.append(f"  受益链: {' / '.join(pool)}")
                if gap.get("note"):
                    lines.append(f"  预期差说明: {gap.get('note')}")
                if r.get("reason"):
                    lines.append(f"  理由: {r['reason']}")
            lines.append("> 预期差高 = 利好/利空尚未充分反映在股价, 是提前潜伏/规避的核心信号; 预期差低 = 已兑现, 追高需谨慎。")
            lines.append("")

        # 情绪周期定位(批次C C1, market_phase 七阶段 → 容许度)
        mood = data.get("mood") or {}
        if mood:
            lines.append("## 今日情绪定位")
            if mood.get("available"):
                lines.append(f"- 阶段: {mood.get('label')} | 题材容许度: {mood.get('allowance')}/10")
                lines.append(f"- {mood.get('hint')}")
                if mood.get("veto"):
                    lines.append("- ⛔ 情绪硬否决: 高潮期埋伏候选全部禁推, 只考虑兑现/减仓")
            else:
                lines.append(f"- 无数据: {mood.get('reason')}")
            lines.append("")

        # 妖股先锋组(批次C×B 集成): 题材轮到时先锋名单, 情绪退潮/高潮禁推
        df_map = data.get("demon_factors") or {}
        if df_map:
            _df_asof = data.get("demon_factors_asof")
            lines.append(
                "## 妖股先锋组(股性因子 Top, 题材启动时的优先名单)"
                + (f"【因子快照日 ≤ {_df_asof}（数据截止未验证）】" if _df_asof else "【快照日未知】")
            )
            _df_dropped = data.get("demon_factors_dropped") or []
            if _df_dropped:
                lines.append(
                    f"- 已剔除 {len(_df_dropped)} 只: 快照日/生成时点无法证明盘前可见, 不展示。"
                )
            for sym, f in list(df_map.items())[:15]:
                _fd = f.get("factor_date") or "无快照日"
                lines.append(
                    f"- [{sym}] {f.get('name') or ''} 股性分{f.get('total')}({f.get('grade')}) "
                    f"快照日{_fd} | 近一年封板{f.get('n_sealed')}次 最高{f.get('max_streak')}连板 | "
                    f"{f.get('participation')}"
                )
            if mood.get("demon_veto"):
                lines.append("- ⛔ 当前退潮/高潮档位: 先锋组整体禁推(妖股退潮期跌最狠), 只提示不进观察池")
            else:
                lines.append("> 💡 核心选股规则: 当识别到上方事件驱动或主线题材爆发时，**优先在主线受益标的中挑选命中本先锋组（极妖/妖级）的个股**！此类标的兼具题材风口与股性记忆，极易走出超预期主升浪。")
            lines.append("")

        # 突发主线题材全市场标的推荐(突破自选股沙盒限制)
        tc_list = data.get("theme_candidates") or []
        if tc_list:
            lines.append("## 突发重磅科技/大宗事件全市场受益龙头映射（不受自选股限制）")
            lines.append("> ⚠️ 提示：以下标的由全市场题材库与妖股基因分自动匹配，重点在【第 0 节 事件驱动前瞻】中列入作战潜伏表格：")
            for tc in tc_list:
                theme = tc.get("theme")
                lines.append(f"### 主题：【{theme}】（触发事件：{tc.get('sample_event', '')[:60]}...）")
                cands = tc.get("candidates") or []
                for c in cands:
                    board_flag = "主板" if c.get("is_mainboard") else "创业板/科创板"
                    demon_tag = f"【妖股分:{c.get('demon_score')}({c.get('demon_level')})】" if c.get("demon_score", 0) > 0 else ""
                    lines.append(
                        f"- `{c.get('symbol')}` **{c.get('name')}** ({board_flag}) {demon_tag}: {c.get('reason')}"
                    )
            lines.append("")

        # 埋伏榜: 优先四维评分增强版(批次C C2/C3), 回落原始榜
        ab = data.get("ambush_scored") or data.get("ambush_list") or []
        if ab:
            scored = "ambush_total" in (ab[0] if ab else {})
            lines.append("## 埋伏榜(未来催化+预期差, 观察池优先从这里选)" + ("【四维评分: 事件×传导×情绪×信号】" if scored else ""))
            for a in ab[:8]:
                codes = ", ".join(f"{c.get('symbol')}({c.get('via')})" for c in (a.get("codes") or [])[:5])
                score_part = f" | 埋伏分:{a.get('ambush_total')}" if a.get("ambush_total") is not None else ""
                action_part = f" | {a.get('action')}" if a.get("action") else ""
                lines.append(
                    f"- [{a.get('symbol')}] {a.get('catalyst')} | "
                    f"催化日:{a.get('catalyst_date')}({a.get('catalyst_type')}) | 预期差:{a.get('gap')}{score_part}{action_part}"
                )
                if a.get("reason"):
                    lines.append(f"  理由: {a['reason']}")
                if codes:
                    lines.append(f"  落代码: {codes}")
                if a.get("flags"):
                    lines.append(f"  ⚠️ {'; '.join(a['flags'][:3])}")
                if a.get("invalidations"):
                    lines.append(f"  证伪条件: {'; '.join(a['invalidations'][:2])}")
            lines.append("> 观察池必须优先从埋伏榜选(预期差高+催化临近+未大涨); 每条候选带证伪条件; 情绪高潮期禁推候选不进观察池。")
            lines.append("")

        # 大宗商品轮动前瞻(批次C C5 升级: 期货价格证据+事件流合判, 降级=纯事件版)
        try:
            from src.core.commodity_rotation import detect_rotation_stage, format_rotation

            ev_texts = [e.get("content", "") for e in ev]
            rotation = detect_rotation_stage(ev_texts, data.get("futures_snapshot") or None)
            if "未检测" not in rotation.get("stage", ""):
                lines.append("## 大宗商品轮动(联动涨价题材)")
                lines.append(format_rotation(rotation))
                lines.append("> 轮动顺序: 能源冲锋→金属狂潮→农产压轴→黄金返场。按当前阶段提前埋伏下一幕题材,与上方事件流交叉验证。")
                lines.append("")
        except Exception as e:
            logger.debug(f"商品轮动判断失败: {e}")

        # 未来催化日历(未来 3 天)
        cat = data.get("catalyst", {}) or {}
        cat_items = (cat.get("rows") or cat.get("items") or []) if isinstance(cat, dict) else []
        if cat_items:
            lines.append("## 未来催化日历(未来3天)")
            for c in cat_items[:10]:
                if not isinstance(c, dict):
                    continue
                lines.append(
                    f"- {c.get('date') or c.get('time') or ''}: {c.get('title') or c.get('event') or c.get('name') or ''}"
                )
            lines.append("")

        # 本地未来催化日历(未来30天: 解禁/宏观窗口, catalyst_calendar, CKPT1)
        # 埋伏雷达核心输入: 有明确日期的未来催化 > 当日事件, 观察池优先从这里出
        cl = data.get("catalyst_local", []) or []
        if cl:
            lines.append("## 本地未来催化日历(未来30天, 埋伏用)")
            for c in cl[:20]:
                sym = f"[{c.get('symbol')}]" if c.get("symbol") else ""
                lines.append(f"- {c.get('date')}: {c.get('type')}{sym} {c.get('title')} | {c.get('detail')}")
            lines.append(
                "> 埋伏规则: 观察池优先选'未来7天内有催化、现价未大涨'的标的; "
                "解禁类只做'预期差高+位置低'的, 纯解禁无其他催化不进观察池。"
            )
            lines.append("")

        # 通达信问小达投研扫描(盘前: 主力净流入/题材资金流向/强势板块)
        tw = data.get("tdx_wenda", {}) or {}
        if tw:
            lines.append("## 通达信问小达投研扫描(盘前)")
            for q, res in tw.items():
                if not res or not isinstance(res, dict):
                    continue
                rows = res.get("data") or []
                if not rows:
                    continue
                lines.append(f"### {q}")
                for r in rows[:10]:
                    if isinstance(r, dict):
                        name = r.get("sec_name") or r.get("name") or ""
                        code = r.get("sec_code") or r.get("code") or ""
                        chg = r.get("chg") or r.get("change_pct") or ""
                        # 主力净额字段名带日期后缀, 模糊匹配
                        main_net = next(
                            (v for k, v in r.items() if "主力净额" in k or "主力净" in k),
                            "",
                        )
                        line = f"- {code} {name}"
                        if chg:
                            line += f" 涨{chg}%"
                        if main_net:
                            line += f" 主力净额{main_net}"
                        lines.append(line)
                lines.append("")
            lines.append("")

        # 相关新闻
        if data.get("news"):
            lines.append("## 相关新闻资讯")
            for news in data["news"]:
                source_label = {"sina": "新浪", "eastmoney": "东财"}.get(
                    news["source"], news["source"]
                )
                importance_star = (
                    "⭐" * news.get("importance", 0) if news.get("importance") else ""
                )
                symbols_tag = (
                    f"[{','.join(news['symbols'])}]" if news["symbols"] else ""
                )
                link = f"([原文]({news['url']}))" if news.get("url") else ""
                # 商品品种注释（静态映射，不碰 TQ）：纸浆类快讯直接标出「商品 → 行业」，
                # 免得模型只读到『纸浆涨超1』这类期货综述就无从落到 A 股行业；未命中为空串，
                # 不改变普通新闻行格式。
                commodity_tag = ""
                try:
                    from src.core.commodity_chain import news_commodity_tag

                    commodity_tag = news_commodity_tag(
                        news.get("title") or "", news.get("content") or ""
                    )
                except Exception as e:  # noqa: BLE001
                    logger.debug("新闻商品注释失败: %s", e)
                lines.append(
                    f"- [{news['time']}] {importance_star}{news['title']}{commodity_tag} "
                    f"{symbols_tag} {link}".strip()
                )
                if news.get("content"):
                    lines.append(f"  > {news['content'][:100]}...")
            lines.append("")

        # 自选股技术状态（来自 SignalPack）
        lines.append("## 自选股技术状态")
        packs = data.get("signal_packs", {}) or {}
        news_items = data.get("news", []) or []

        for stock in context.watchlist:
            pack = packs.get(stock.symbol)
            stock_ctx = symbol_contexts.get(stock.symbol, {}) or {}
            stock_quality = (stock_ctx.get("data_quality") or {})
            stock_coverage = stock_quality.get("coverage") or {}
            tech = (pack.technical if pack else None) or {}
            if tech.get("error"):
                lines.append(f"\n### {stock.name}（{stock.symbol}）")
                lines.append(f"- 数据获取失败：{tech.get('error')}")
                continue

            lines.append(f"\n### {stock.name}（{stock.symbol}）")
            if stock_quality:
                lines.append(
                    f"- 数据质量：{stock_quality.get('score', 0)}（实时新闻 {stock_quality.get('realtime_news_count', 0)} 条，扩展新闻 {stock_quality.get('extended_news_count', 0)} 条，历史新闻 {stock_quality.get('history_news_count', 0)} 条）"
                )
                if not stock_coverage.get("news_realtime"):
                    lines.append("- 备注：实时新闻缺失，已回退扩展/历史上下文")
            last_close = tech.get("last_close")
            if last_close is not None:
                lines.append(f"- 昨收价：{last_close:.2f}")
            if tech.get("trend"):
                lines.append(f"- 均线趋势：{tech['trend']}")
            if tech.get("macd_status"):
                lines.append(f"- MACD 状态：{tech['macd_status']}")
            # RSI / KDJ / 布林 / 量能 / 形态
            if tech.get("rsi6") is not None and tech.get("rsi_status"):
                lines.append(
                    f"- RSI：{tech.get('rsi6'):.1f}（{tech.get('rsi_status')}）"
                )
            if tech.get("kdj_status"):
                kdj_k = tech.get("kdj_k")
                kdj_d = tech.get("kdj_d")
                kdj_j = tech.get("kdj_j")
                if kdj_k is not None and kdj_d is not None and kdj_j is not None:
                    lines.append(
                        f"- KDJ：{tech.get('kdj_status')}（K={kdj_k:.1f} D={kdj_d:.1f} J={kdj_j:.1f}）"
                    )
                else:
                    lines.append(f"- KDJ：{tech.get('kdj_status')}")
            if tech.get("boll_status"):
                boll_upper = tech.get("boll_upper")
                boll_lower = tech.get("boll_lower")
                if boll_upper is not None and boll_lower is not None:
                    lines.append(
                        f"- 布林：{tech.get('boll_status')}（上轨{boll_upper:.2f} 下轨{boll_lower:.2f}）"
                    )
                else:
                    lines.append(f"- 布林：{tech.get('boll_status')}")
            if tech.get("volume_trend"):
                vol_ratio = tech.get("volume_ratio")
                ratio_str = f"（量比{vol_ratio:.2f}）" if vol_ratio is not None else ""
                lines.append(f"- 量能：{tech.get('volume_trend')}{ratio_str}")
            if tech.get("kline_pattern"):
                lines.append(f"- 形态：{tech.get('kline_pattern')}")

            # 资金流向（仅A股，若可用）
            flow = (pack.capital_flow if pack else None) or {}
            if (
                getattr(stock, "market", None) == MarketCode.CN
                and isinstance(flow, dict)
                and flow
                and not flow.get("error")
                and flow.get("status")
            ):
                try:
                    inflow = float(flow.get("main_net_inflow") or 0)
                    inflow_pct = float(flow.get("main_net_inflow_pct") or 0)
                    inflow_str = (
                        f"{inflow / 1e8:+.2f}亿"
                        if abs(inflow) >= 1e8
                        else f"{inflow / 1e4:+.0f}万"
                    )
                    lines.append(
                        f"- 资金：{flow.get('status')}，主力净流入{inflow_str}（{inflow_pct:+.1f}%）"
                    )
                    if flow.get("trend_5d") and flow.get("trend_5d") != "无数据":
                        lines.append(f"- 5日资金：{flow.get('trend_5d')}")
                except Exception:
                    pass

            # 个股相关新闻（分层：实时 > 扩展 > 历史）
            stock_news = (
                (stock_ctx.get("news") or {}).get("realtime")
                or (stock_ctx.get("news") or {}).get("extended")
                or []
            )
            if not stock_news:
                stock_news = [
                    n for n in news_items if stock.symbol in (n.get("symbols") or [])
                ]
            if stock_news:
                lines.append("- 相关新闻：")
                for n in stock_news[:3]:
                    source_label = {"sina": "新浪", "eastmoney": "东财"}.get(
                        n.get("source"), n.get("source")
                    )
                    importance_star = (
                        "⭐" * n.get("importance", 0) if n.get("importance") else ""
                    )
                    time_str = n.get("time") or ""
                    title = n.get("title") or ""
                    link = f"[原文]({n.get('url')})" if n.get("url") else ""
                    lines.append(
                        f"  - [{time_str}] {importance_star}{title}（{source_label}）{(' ' + link) if link else ''}"
                    )
            else:
                lines.append("- 相关新闻：暂无（已检查扩展窗口）")

            history_topic = ((stock_ctx.get("news") or {}).get("history_topic") or {})
            if history_topic.get("summary"):
                lines.append(f"- 历史新闻记忆(近30天)：{history_topic.get('summary')}")

            # 事件快照（近 N 天，来自公告结构化）
            events = pack.events.items if (pack and pack.events) else []
            important_events = [e for e in events if (e.get("importance") or 0) >= 2]
            if important_events:
                lines.append("- 事件：")
                for e in important_events[:2]:
                    time_str = e.get("time") or ""
                    et = e.get("event_type") or "notice"
                    title = e.get("title") or ""
                    link = f"[原文]({e.get('url')})" if e.get("url") else ""
                    lines.append(
                        f"  - [{time_str}] ({et}) {title}{(' ' + link) if link else ''}"
                    )

            # 多级支撑压力（优先中期）
            support_m = tech.get("support_m")
            resistance_m = tech.get("resistance_m")
            if support_m is not None and resistance_m is not None:
                lines.append(
                    f"- 支撑压力：中期支撑{support_m:.2f} / 中期压力{resistance_m:.2f}"
                )
            else:
                support = tech.get("support")
                resistance = tech.get("resistance")
                if support is not None and resistance is not None:
                    lines.append(f"- 支撑压力：{support:.2f} / {resistance:.2f}")
            change_5d = tech.get("change_5d")
            if change_5d is not None:
                lines.append(f"- 近期表现：5日{change_5d:+.1f}%")
            if tech.get("amplitude") is not None:
                amp = tech.get("amplitude")
                amp5 = tech.get("amplitude_avg5")
                if amp5 is not None:
                    lines.append(f"- 振幅：{amp:.1f}%（5日均{amp5:.1f}%）")
                else:
                    lines.append(f"- 振幅：{amp:.1f}%")

            kline_history = stock_ctx.get("kline_history") or {}
            if kline_history.get("available"):
                lines.append(
                    f"- 历史走势：5日{fmt_pct(kline_history.get('ret_5d'))} / 20日{fmt_pct(kline_history.get('ret_20d'))} / 60日{fmt_pct(kline_history.get('ret_60d'))}"
                )
                if kline_history.get("volatility_20d") is not None:
                    lines.append(
                        f"- 波动(20日标准差)：{float(kline_history.get('volatility_20d')):.2f}%"
                    )
                if kline_history.get("breakout_state") and kline_history.get("breakout_state") != "none":
                    lines.append(f"- 突破状态：{kline_history.get('breakout_state')}")

            # 持仓信息
            position = context.portfolio.get_aggregated_position(stock.symbol)
            if position:
                style_labels = {"short": "短线", "swing": "波段", "long": "长线"}
                style = style_labels.get(position.get("trading_style", "swing"), "波段")
                avg_cost = safe_num(position.get("avg_cost"), 1)
                lines.append(
                    f"- 持仓：{position['total_quantity']}股 成本{avg_cost:.2f}（{style}）"
                )

            constraints = stock_ctx.get("constraints") or {}
            if constraints:
                lines.append(
                    f"- 资金约束：总可用 {safe_num(constraints.get('total_available_funds'), 0):.0f}，单票仓位占比 {safe_num(constraints.get('single_position_ratio'), 0) * 100:.1f}%（{constraints.get('risk_budget_hint', 'normal')}）"
                )
            memory = stock_ctx.get("memory") or {}
            if memory:
                lines.append(
                    f"- 历史上下文记忆：近{memory.get('window_days', 30)}天质量均值{safe_num(memory.get('avg_quality_score'), 0):.1f}，趋势{memory.get('quality_trend', 'flat')}"
                )
                if memory.get("latest_history_topic"):
                    lines.append(f"- 历史记忆主题：{memory.get('latest_history_topic')}")

        lines.append("\n请根据以上信息，给出今日交易展望。")

        user_content = "\n".join(lines)
        return system_prompt, user_content

    def _parse_suggestions(self, content: str, watchlist: list) -> dict[str, dict]:
        """
        从 AI 响应中解析个股建议
        返回: {symbol: {action, action_label, reason, should_alert}}
        """
        suggestions: dict[str, dict] = {}
        if not content or not watchlist:
            return suggestions

        symbol_set = {s.symbol for s in watchlist}
        symbol_map: dict[str, str] = {}
        name_map: dict[str, str] = {}

        for s in watchlist:
            sym = (s.symbol or "").strip()
            if not sym:
                continue
            symbol_map[sym.upper()] = sym
            if getattr(s, "market", None) == MarketCode.HK and sym.isdigit():
                try:
                    symbol_map[str(int(sym))] = sym
                except ValueError:
                    pass
                symbol_map[f"HK{sym}"] = sym
                symbol_map[f"{sym}.HK"] = sym
            if (
                getattr(s, "market", None) == MarketCode.CN
                and sym.isdigit()
                and len(sym) == 6
            ):
                prefix = get_cn_prefix(sym, upper=True)
                symbol_map[f"{prefix}{sym}"] = sym
                symbol_map[f"{sym}.{prefix}"] = sym
            if getattr(s, "name", ""):
                name_map[s.name] = sym

        action_texts = list(PREMARKET_ACTION_MAP.keys())
        for raw_line in content.splitlines():
            line = raw_line.strip()
            if not line:
                continue
            action_text = next((t for t in action_texts if t in line), None)
            if not action_text:
                continue

            m = re.search(r"[「【\[]\s*(?P<sym>[A-Za-z]{1,5}|\d{3,6})\s*[」】\]]", line)
            sym_raw = m.group("sym") if m else ""

            if not sym_raw:
                m = re.search(r"\(\s*(?P<sym>[A-Za-z]{1,5}|\d{3,6})\s*\)", line)
                sym_raw = m.group("sym") if m else ""

            if not sym_raw:
                m = re.match(r"^(?P<sym>[A-Za-z]{1,5}|\d{3,6})\b", line)
                sym_raw = m.group("sym") if m else ""

            if not sym_raw:
                for k in sorted(symbol_map.keys(), key=len, reverse=True):
                    if k and k in line.upper():
                        sym_raw = k
                        break

            if not sym_raw:
                for name, sym in name_map.items():
                    if name and name in line:
                        sym_raw = sym
                        break

            if not sym_raw:
                continue

            sym_key = sym_raw.strip()
            canonical = symbol_map.get(sym_key.upper()) or symbol_map.get(sym_key)
            if not canonical and sym_key.isdigit():
                canonical = symbol_map.get(sym_key)

            if not canonical or canonical not in symbol_set:
                continue

            reason = ""
            m_reason = re.search(
                rf"{re.escape(action_text)}\s*[：:：\-—]?\s*(?P<r>.+)$", line
            )
            if m_reason:
                reason = m_reason.group("r").strip()

            action_info = PREMARKET_ACTION_MAP.get(
                action_text, {"action": "watch", "label": "观望"}
            )
            suggestions[canonical] = {
                "action": action_info["action"],
                "action_label": action_info["label"],
                "reason": reason[:100],
                "should_alert": action_info["action"] in ["buy", "add", "reduce"],
            }

        return suggestions

    def _parse_suggestions_json(self, obj: dict, watchlist: list) -> dict[str, dict]:
        suggestions: dict[str, dict] = {}
        items = obj.get("suggestions")
        if not isinstance(items, list) or not watchlist:
            return suggestions

        symbol_set = {s.symbol for s in watchlist}
        symbol_map: dict[str, str] = {}
        for s in watchlist:
            sym = (s.symbol or "").strip()
            if not sym:
                continue
            symbol_map[sym.upper()] = sym
            if getattr(s, "market", None) == MarketCode.HK and sym.isdigit():
                try:
                    symbol_map[str(int(sym))] = sym
                except ValueError:
                    pass
                symbol_map[f"HK{sym}"] = sym
                symbol_map[f"{sym}.HK"] = sym
            if (
                getattr(s, "market", None) == MarketCode.CN
                and sym.isdigit()
                and len(sym) == 6
            ):
                prefix = get_cn_prefix(sym, upper=True)
                symbol_map[f"{prefix}{sym}"] = sym
                symbol_map[f"{sym}.{prefix}"] = sym

        for it in items:
            if not isinstance(it, dict):
                continue
            sym_raw = (it.get("symbol") or "").strip()
            canonical = symbol_map.get(sym_raw.upper()) or symbol_map.get(sym_raw)
            if not canonical or canonical not in symbol_set:
                continue
            action = (it.get("action") or "watch").strip()
            action_label = (it.get("action_label") or "观望").strip()
            reason = (it.get("reason") or "").strip()
            signal = (it.get("signal") or "").strip()
            suggestions[canonical] = {
                "action": action,
                "action_label": action_label,
                "reason": reason[:160],
                "signal": signal[:60],
                "triggers": it.get("triggers")
                if isinstance(it.get("triggers"), list)
                else [],
                "invalidations": it.get("invalidations")
                if isinstance(it.get("invalidations"), list)
                else [],
                "risks": it.get("risks") if isinstance(it.get("risks"), list) else [],
                "should_alert": action in ["buy", "add", "reduce"],
            }
        return suggestions

    def _build_analysis_prompt(
        self, data: dict, context: AgentContext
    ) -> tuple[str, str]:
        """构建 system/user prompt + 场景模型绑定(P3 拆分, 行为与原 analyze 前段一致)。"""
        system_prompt, user_content = self.build_prompt(data, context)
        # 2026-10-20: 上下文预算。实测同一份报告 user_chars 在 7.8k~39.3k 之间剧烈波动，
        # 39k 那次直接把 flash 模型拖进 429/注意力稀释。超预算按优先级整段丢弃，不截半句。
        user_content, dropped = self._apply_context_budget(user_content)
        data["_ctx_dropped"] = dropped
        logger.info(
            "上下文预算: user_chars=%s dropped=%s",
            len(user_content or ""),
            ",".join(dropped) or "-",
        )
        # 统一 LLM 配置中心: reports 场景模型绑定 + 画像注入(无 db/绑定失败则原样)
        system_prompt = apply_scene_binding(context, "reports", system_prompt)
        return system_prompt, user_content

    async def _call_llm_analysis(
        self, context: AgentContext, system_prompt: str, user_content: str, trace_id: str
    ) -> str:
        """调用 LLM 并注入模型标签(P3 拆分)。降级异常向上抛由 analyze 处理。"""
        logger.info("[%s] AI请求开始", trace_id)
        content = ""
        for attempt in (0, 1):
            try:
                content = await context.ai_client.chat(system_prompt, user_content)
                break
            except LLMDegradedError as e:
                reason = str(getattr(e, "reason", "") or e)
                retryable = any(k in reason.lower() for k in ("429", "限流", "timeout", "超时"))
                if attempt == 0 and retryable:
                    # 429/超时重试一次(3s 退避)；别的降级(模型不存在/鉴权)重试无意义
                    logger.warning("[%s] AI 降级可重试(%s)，3s 后重试一次", trace_id, reason[:80])
                    await asyncio.sleep(3)
                    continue
                raise
        logger.info("[%s] AI请求完成: response_chars=%s", trace_id, len(content or ""))

        if context.model_label:
            idx = content.rfind(TAG_START)
            if idx >= 0:
                content = (
                    content[:idx].rstrip()
                    + f"\n\n---\nAI: {context.model_label}\n\n"
                    + content[idx:]
                )
            else:
                content = content.rstrip() + f"\n\n---\nAI: {context.model_label}"
        return content

    def _persist_report(
        self,
        *,
        result: AnalysisResult,
        data: dict,
        context: AgentContext,
        raw_extra: dict | None = None,
        status: str | None = None,
        error: str | None = None,
        report_completed_at: str | None = None,
    ):
        """报告唯一的落库入口（正文行 + 追加式盘前凭证）。

        抽出来是为了让测试能**穿越真实 save_analysis 路径**（而不是复制一份白名单
        再断言）: 盘后重跑、跨时区、缺凭证、冲突都在这里过同一道门。

        返回 `SaveResult`（不再是 bool）: 正文是否落库、证据是否写入、以及「盘前重跑
        未覆盖盘前正文」这种按规则保留的情形要分开告诉调用方 —— 三种状态不能压成一个
        False。`report_completed_at` 必须是**报告真正生成完成**的带时区时刻(调用方在
        生成结束后立刻取); 传 None = 时点不可证明(落 NULL, 门槛 unknown), 绝不拿保存
        时刻兜底。
        """
        from src.core.analysis_history import SaveResult

        evidence = data.get("_demon_evidence")
        if isinstance(evidence, dict):
            evidence = {**evidence, "agent_name": self.name}
        else:
            evidence = None
        saved = save_analysis(
            agent_name=self.name,
            stock_symbol="*",
            content=result.content,
            title=result.title,
            user_id=_resolve_user_id(context),
            raw_data=build_history_raw_data(data, extra=raw_extra),
            analysis_date=_report_date(data),
            status=status or getattr(result, "status", None) or "success",
            error=error if error is not None else getattr(result, "error", None),
            premarket_evidence=evidence,
            report_completed_at=report_completed_at,
        )
        # 兼容历史调用方/旧桩: 万一拿到的是 bool, 包成 SaveResult 再往下走
        if isinstance(saved, SaveResult):
            return saved
        return SaveResult(body_saved=bool(saved))

    @staticmethod
    def _log_persist_result(saved, *, trace_id: str, label: str) -> None:
        """把落库的三种真实状态分别告警（不再用一句「失败」吞掉）。

        - 正文没进库 → ERROR（这是真失败, 报告丢了）;
        - 正文按规则保留（当日已有盘前成功版）→ WARNING 说明「未覆盖」, 别让运维以为写进去了;
        - 证据没写进 → ERROR（正文在, 但账本只能回落到 raw_data 凭证, 不算完整）。
        """
        from src.core.analysis_history import SaveResult

        if not isinstance(saved, SaveResult):
            if not saved:
                logger.error("[%s] %s落库失败", trace_id, label)
            return
        if saved.content_skipped:
            logger.warning(
                "[%s] %s正文未覆盖当日盘前版本(按规则保留): %s",
                trace_id,
                label,
                saved.reason,
            )
        elif not saved.body_saved:
            logger.error("[%s] %s正文落库失败: %s", trace_id, label, saved.reason)
        if saved.evidence_saved is False:
            logger.error(
                "[%s] %s盘前因子凭证未写入(正文在, 账本回落 raw_data): %s",
                trace_id,
                label,
                saved.reason,
            )

    def _persist_suggestions(
        self,
        *,
        suggestions: Any,
        context: AgentContext,
        data: dict,
        analysis_date: str,
        user_content: str,
        result: AnalysisResult,
        trace_id: str,
        save_result,
    ) -> dict:
        """把建议池 + 预测后验写进库 —— **只在本次是成功盘前正文时**。

        2026-11-12 P0 审计: 这两张表原来在正文落库**之前**无条件写。
        一张盘后 16:00 (或生成时点不可证明) 的重跑即使正文被按规则保留,
        建议池也会多出一批「盘前建议」、`agent_prediction_outcomes` 再多一套待后验行 ——
        profile 的命中率 / 复盘统计直接被重复行灌水。现在:

        - `body_saved and not content_skipped` —— 正文确实是这一版;
        - `save_result.preopen is True` —— 这一版被证明是报告日 09:30 前生成的盘前报告;
        任一不满足就只记一条 WARNING 说明「没写 + 为什么」, **不写任何统计表**。

        预测后验(2026-11-12 P0 复审): 存储层改为「只插入, 绝不改写既有结果」——
        必须带 `user_id`(无归属拒写), 同用户同键的 pending/evaluated 行一律不覆盖,
        只有 `run_trace_id` 完全相同的重复写入算幂等。因此本函数**只统计真的插入成功的行**
        (`res.written`), `kept_evaluated` / `refused_*` / `concurrent_duplicate` 计入
        `outcome_not_written`, 不再像旧代码那样把「没写」当 saved 报出去。
        """
        counters = {
            "suggestion_saved": 0,
            "suggestion_failed": 0,
            "outcome_saved": 0,
            "outcome_version_appended": 0,
            "outcome_not_written": 0,
            "outcome_failed": 0,
            "skipped": False,
        }
        if not suggestions:
            return counters
        if save_result is None or not getattr(save_result, "body_saved", False):
            reason = getattr(save_result, "reason", None) or "正文未落库"
            counters["skipped"] = True
            logger.warning(
                "[%s] 不写建议池/预测后验(正文没落库, 写进去就是无正文的假建议): %s",
                trace_id,
                reason,
            )
            return counters
        if getattr(save_result, "content_skipped", False):
            counters["skipped"] = True
            logger.warning(
                "[%s] 不写建议池/预测后验(本次正文按规则未覆盖, 保留的是当日盘前成功版): %s",
                trace_id,
                getattr(save_result, "reason", None),
            )
            return counters
        preopen = getattr(save_result, "preopen", None)
        if preopen is not True:
            counters["skipped"] = True
            logger.warning(
                "[%s] 不写建议池/预测后验(非盘前/时点不可证明 preopen=%s, 完成时刻=%s): "
                "盘后或 unknown 重跑不能伪装盘前成绩, 也不能重复污染命中率",
                trace_id,
                preopen,
                getattr(save_result, "report_completed_at", None),
            )
            return counters

        stock_map = {s.symbol: s for s in context.watchlist}
        packs = data.get("signal_packs", {}) or {}
        symbol_contexts = data.get("symbol_contexts", {}) or {}
        analysis_date = analysis_date or (data.get("timestamp") or "")[:10]
        # 预测后验必须有可核验的归属: 有 context.user → 个人桶; 无会话/系统调度 →
        # **显式** system 桶(user_id 恒为空, 绝不猜测绑定真实用户)。
        owner_id = _resolve_user_id(context)
        owner_scope = "user" if owner_id else "system"
        trace_id_run = getattr(save_result, "run_trace_id", None)
        for symbol, sug in suggestions.items():
            stock = stock_map.get(symbol)
            if not stock:
                continue
            pack = packs.get(symbol)
            trigger_price = (
                getattr(pack.quote, "current_price", None) if pack and pack.quote else None
            )
            quality_score = (
                (symbol_contexts.get(symbol, {}) or {}).get("data_quality", {}).get("score")
            )
            meta = {
                "analysis_date": analysis_date,
                "run_trace_id": getattr(save_result, "run_trace_id", None),
                "source": "premarket_outlook",
                "context_quality_score": quality_score,
                "plan": {
                    "triggers": sug.get("triggers") if isinstance(sug.get("triggers"), list) else [],
                    "invalidations": sug.get("invalidations")
                    if isinstance(sug.get("invalidations"), list)
                    else [],
                    "risks": sug.get("risks") if isinstance(sug.get("risks"), list) else [],
                }
                if isinstance(sug, dict)
                else {},
            }
            ok = save_suggestion(
                stock_symbol=symbol,
                stock_name=stock.name,
                action=sug["action"],
                action_label=sug["action_label"],
                signal=(sug.get("signal") or "") if isinstance(sug, dict) else "",
                reason=sug.get("reason", ""),
                agent_name=self.name,
                agent_label=self.display_name,
                expires_hours=12,  # 盘前建议当日有效
                prompt_context=user_content,
                ai_response=result.content,
                stock_market=stock.market.value,
                user_id=_resolve_user_id(context),
                meta=meta,
                # 同一报告日的重跑是同一版建议的修订 → 原地改写, 不新增一行
                dedupe_same_day=True,
            )
            if ok:
                counters["suggestion_saved"] += 1
            else:
                counters["suggestion_failed"] += 1
            for horizon in (1, 5):
                res = save_agent_prediction_outcome(
                    agent_name=self.name,
                    stock_symbol=symbol,
                    stock_market=stock.market.value,
                    prediction_date=analysis_date,
                    horizon_days=horizon,
                    action=sug.get("action") or "watch",
                    action_label=sug.get("action_label") or "观望",
                    confidence=(float(quality_score) / 100.0)
                    if quality_score is not None
                    else None,
                    trigger_price=trigger_price,
                    meta={
                        "source": "premarket_outlook",
                        "run_trace_id": trace_id_run,
                        "reason": sug.get("reason", ""),
                        "signal": sug.get("signal", ""),
                    },
                    # P0: 归属用户 + 版本身份。个人桶必须有 owner; 无 owner 走显式 system 桶。
                    user_id=owner_id,
                    owner_scope=owner_scope,
                    run_trace_id=trace_id_run,
                )
                # 只有**真的写入了计分行**才算 saved; 追加的审计版本单列 version_appended;
                # 「被拒/幂等/并发」都不是成功, 不能像旧代码那样一律当 saved 报出去。
                if horizon == 1 and res.written and ok and trace_id_run and stock.market.value == "CN":
                    # 只绑定已保存正文和同运行的 T+1 版本，不把后续重跑覆盖为首次成绩。
                    try:
                        from src.core.decision_hypothesis import observe_premarket
                        from src.db.session import get_write_engine

                        observe_premarket(
                            get_write_engine(), symbol=symbol, day=analysis_date,
                            suggestion=sug, run_id=trace_id_run, user_id=owner_id,
                            completed_at=save_result.report_completed_at,
                            candidates=[f"{s.market.value}:{s.symbol}" for s in context.watchlist],
                        )
                    except Exception as exc:
                        logger.warning("盘前假设留痕失败: %s", type(exc).__name__)
                if res.scored:
                    counters["outcome_saved"] += 1
                elif res.written:
                    counters["outcome_version_appended"] += 1
                elif res.status in ("write_failed", "db_unavailable", "refused_unknown_user"):
                    counters["outcome_failed"] += 1
                else:
                    # refused_* / unchanged / concurrent: 明确"没写", 存储层已按级别记了细节日志。
                    counters["outcome_not_written"] += 1
                    logger.info(
                        "[%s] 预测后验未写入(%s): %s/%s h=%s %s",
                        trace_id,
                        res.status,
                        self.name,
                        symbol,
                        horizon,
                        res.reason,
                    )
        logger.info(
            "[%s] 建议落库完成: suggestion_saved=%s failed=%s outcome_saved=%s "
            "outcome_version_appended=%s outcome_not_written=%s outcome_failed=%s",
            trace_id,
            counters["suggestion_saved"],
            counters["suggestion_failed"],
            counters["outcome_saved"],
            counters["outcome_version_appended"],
            counters["outcome_not_written"],
            counters["outcome_failed"],
        )
        if counters["suggestion_failed"] or counters["outcome_failed"]:
            logger.error(
                "[%s] 建议/预测后验有写入失败: suggestion_failed=%s outcome_failed=%s",
                trace_id,
                counters["suggestion_failed"],
                counters["outcome_failed"],
            )
        return counters

    def _append_ambush_signal_details(self, text: str, data: dict) -> str:
        """把潜伏表的真实信号明细插到表格后面；解析不到表就原样返回。

        PIT(2026-11-12, 复审修正): 报告日是 `data["timestamp"]`（与 analysis_date 同源）；明细块
        只用 **report_day 之前** 的收盘。股性因子用 `collect()` 刚冻结进 data 的快照
        （`demon_factors` + `demon_factors_frozen_at`）—— 它就是这期报告写入 raw_data 的
        生成时凭证，历史页也只认这份；没有它的股票一律「盘前不可得」，不拿当前表补。
        """
        from src.core import premarket_ambush as pa

        rows = pa.parse_ambush_table(text)
        if not rows:
            return text
        codes = [r["code"] for r in rows]
        demon_raw = data.get("demon_factors") or {}
        demon_by_code: dict[str, dict] = {}
        if isinstance(demon_raw, dict):
            for sym, v in demon_raw.items():
                if isinstance(v, dict):
                    demon_by_code[str(sym).split(".")[0]] = v
        report_day = pa._norm_day(data.get("timestamp"))
        if report_day is None:
            # 报告日不可解析 ⇒ 无法确定「哪些收盘/快照在盘前」, 不写任何数字(不默认放行)
            return text
        # 防御: 传进来的快照只有在**带时区的采样时点**上确实落在 09:30 前才用;
        # 收盘后重生成/时点不可验证 → 按不可得处理, 与 collect() 同一门禁。
        # 不拿 data["timestamp"](整份报告采集结束时刻)兜底。
        _gen_at = data.get("demon_factors_frozen_at")
        _visible = pa.filter_demon_for_generation(
            demon_by_code, report_day, generated_at=_gen_at
        )
        _preopen_gen = bool(_visible.get("preopen"))
        demon_by_code = _visible["kept"]
        notes: dict[str, str] = dict(_visible["notes"])
        if not _preopen_gen:
            # 非盘前生成: 这份快照不能当「当日盘前信号」写进正文, 否则正文与账本各说一套。
            notes = {}
            demon_by_code = {}
        dropped = {str(c).split(".")[0] for c in (data.get("demon_factors_dropped") or [])}
        dropped.update(_visible["dropped"])
        for code in codes:
            if code in demon_by_code:
                notes.pop(code, None)
                continue
            if not _preopen_gen:
                notes[code] = "非盘前生成, 股性因子不作盘前证据, 不展示"
            else:
                notes[code] = (
                    "股性因子快照不在盘前可取范围, 不展示"
                    if code in dropped
                    else "该股不在本期盘前因子快照内, 盘前不可得"
                )
        start_day = (datetime.now() - timedelta(days=60)).strftime("%Y-%m-%d")
        try:
            from src.db.session import get_read_engine

            engine = get_read_engine()
        except Exception:  # noqa: BLE001
            engine = None
        signals = pa.collect_signals(
            codes,
            demon_by_code=demon_by_code,
            demon_notes=notes,
            verified_frozen=True,  # 这是生成时冻结、并随 raw_data 落库的同一份快照
            engine=engine,
            start_day=start_day,
            report_day=report_day,
        )
        block = pa.build_signal_block(rows, signals)
        return pa.insert_after_table(text, block)

    def _parse_analysis_result(
        self, content: str, context: AgentContext, data: dict
    ) -> tuple[AnalysisResult, dict, list]:
        """解析 LLM 输出 → AnalysisResult + structured JSON + suggestions(P3 拆分)。"""
        structured = try_extract_tagged_json(content) or {}
        display_content = strip_tagged_json(content)
        # 2026-11-11: 在「潜伏表」后面补一段**确定性**的信号明细(股性因子/位置/连板)。
        # 为什么要代码生成而不让模型写: 表里的数字必须能追溯到真实数据源; LLM 复述数字
        # 等于把事实交给概率。取不到就写「无数据」, 整段失败不影响正文。
        try:
            display_content = self._append_ambush_signal_details(display_content, data)
        except Exception as e:  # noqa: BLE001 — 明细是附加信息, 失败不阻断报告
            logger.warning("潜伏表信号明细附加失败(忽略): %s", e)

        stock_items = [
            f"{(s.name or s.symbol).strip()}({s.symbol})"
            for s in context.watchlist[:5]
        ]
        stock_names = "、".join(stock_items) if stock_items else "无股票"
        if len(context.watchlist) > 5:
            stock_names += f" 等{len(context.watchlist)}只"
        title = f"【{self.display_name}】{stock_names}"

        result = AnalysisResult(
            agent_name=self.name,
            title=title,
            content=display_content,
            raw_data={**data, "structured": structured} if structured else data,
        )

        # 解析个股建议
        suggestions = self._parse_suggestions_json(structured, context.watchlist)
        suggestion_source = "json"
        if not suggestions:
            suggestions = self._parse_suggestions(result.content, context.watchlist)
            suggestion_source = "text"
        result.raw_data["suggestions"] = suggestions
        action_dist = Counter((s.get("action") or "unknown") for s in suggestions.values())
        logger.info(
            "建议解析完成: source=%s count=%s action_dist=%s",
            suggestion_source,
            len(suggestions),
            dict(action_dist),
        )
        return result, structured, suggestions

    async def analyze(self, context: AgentContext, data: dict) -> AnalysisResult:
        """调用 AI 分析并保存到历史/建议池"""
        from src.core.premarket_factor_evidence import normalize_generated_at

        trace_id = str(data.get("run_trace_id") or datetime.now().strftime("%m%d%H%M%S%f")[-10:])
        start_ts = time.monotonic()
        logger.info(
            "[%s] 盘前分析开始: watchlist=%s model=%s",
            trace_id,
            len(context.watchlist),
            context.model_label or "default",
        )
        system_prompt, user_content = self._build_analysis_prompt(data, context)
        logger.info(
            "[%s] Prompt构建完成: system_chars=%s user_chars=%s lines=%s",
            trace_id,
            len(system_prompt or ""),
            len(user_content or ""),
            (user_content.count("\n") + 1) if user_content else 0,
        )
        try:
            content = await self._call_llm_analysis(
                context, system_prompt, user_content, trace_id
            )
        except LLMDegradedError as e:
            # 2026-10-20: 不再"降级即静默" —— 已采集到的客观数据整理成事实快报照推。
            # 判据仍是 degraded(status 不撒谎)，但 raw_data.fallback_brief=True 让基类放行推送。
            brief = self._build_fact_brief(data, context, getattr(e, "reason", "") or str(e))
            run_meta = {
                "prompt_stats": {
                    "prompt_chars": len(user_content or ""),
                    "system_chars": len(system_prompt or ""),
                    "watchlist_count": len(context.watchlist),
                },
                "ctx_dropped": data.get("_ctx_dropped") or [],
                "llm_ms": int((time.monotonic() - start_ts) * 1000),
                "degraded": True,
                "error": str(getattr(e, "reason", "") or e)[:200],
            }
            title = f"【盘前事实快报】{(data.get('timestamp') or '')[:10]}（AI 解读不可用）"
            result = AnalysisResult(
                agent_name=self.name,
                title=title,
                content=brief,
                raw_data={
                    "status": "degraded",
                    "error": str(getattr(e, "reason", "") or e),
                    "fallback_brief": True,
                    "run_meta": run_meta,
                    "timestamp": data.get("timestamp"),
                },
                status="degraded",
                error=str(getattr(e, "reason", "") or e),
            )
            save_analysis_result = self._persist_report(
                result=result,
                data=data,
                context=context,
                raw_extra={
                    "status": "degraded",
                    "error": str(getattr(e, "reason", "") or e),
                    "fallback_brief": True,
                    "run_meta": run_meta,
                },
                status="degraded",
                error=result.error,
                # 事实快报也是"生成完成"在此时; 但它本身是降级正文, 不写建议池/后验
                report_completed_at=normalize_generated_at(beijing_now()),
            )
            self._log_persist_result(save_analysis_result, trace_id=trace_id, label="降级快报")
            logger.warning(
                "[%s] LLM 降级改为事实快报: chars=%s reason=%s (降级正文不写建议池/预测后验)",
                trace_id, len(brief), result.error[:120],
            )
            return result

        result, _structured, suggestions = self._parse_analysis_result(
            content, context, data
        )

        # 2026-10-20: 输出契约兜底 —— 解析不出建议时补一次"只出 JSON"的结构化重试，
        # 避免脏文本被 _parse_suggestions 正则硬抠进建议池。
        if not suggestions and not _structured and (content or "").strip():
            try:
                strict_content = await self._call_llm_analysis(
                    context,
                    system_prompt,
                    user_content
                    + "\n\n【只输出 JSON】请仅输出一个 ```suggestions``` 代码块，"
                      "必须是 JSON 数组，每项含 symbol/action/reason/triggers/invalidations/risks；"
                      "没有把握的票不要输出。",
                    trace_id + "-fmt",
                )
                result2, structured2, suggestions2 = self._parse_analysis_result(
                    strict_content, context, data
                )
                if suggestions2:
                    logger.info("[%s] 结构化重试成功: suggestions=%s", trace_id, len(suggestions2))
                    result, _structured, suggestions = result2, structured2, suggestions2
            except LLMDegradedError as e:
                logger.warning("[%s] 结构化重试失败(忽略): %s", trace_id, str(e)[:100])

        # 保存各股票建议到建议池(写入动作在正文落库之后, 见 _persist_suggestions)
        symbol_contexts = data.get("symbol_contexts", {}) or {}
        analysis_date = (data.get("timestamp") or "")[:10] or date.today().strftime(
            "%Y-%m-%d"
        )
        # 建议池 / 预测后验的写入**移到正文落库之后**(见 _persist_suggestions):
        # 先落库才知道这一版是不是「成功盘前正文」; 盘后重跑/降级/时点不可证明一律不写,
        # 否则会往建议池和命中率里灌一批假装盘前给出的建议(重跑还会重复灌水)。
        # 报告生成到此真正完成(含结构化重试) → 现在取带时区完成时刻, 与保存时刻分开记。
        report_completed_at = normalize_generated_at(beijing_now())

        compact_context = {}
        context_payload = {}
        for sym, ctx in symbol_contexts.items():
            layered_news = ctx.get("news") or {}
            events = ctx.get("events") or []
            compact_context[sym] = {
                "data_quality": ctx.get("data_quality") or {},
                "history_news_topic": ((ctx.get("news") or {}).get("history_topic"))
                or {},
                "kline_history": ctx.get("kline_history") or {},
                "constraints": ctx.get("constraints") or {},
                "memory": ctx.get("memory") or {},
            }
            context_payload[sym] = {
                "data_quality": ctx.get("data_quality") or {},
                "kline_history": ctx.get("kline_history") or {},
                "constraints": ctx.get("constraints") or {},
                "memory": ctx.get("memory") or {},
                "news": {
                    "realtime": [
                        {
                            "time": n.get("time"),
                            "title": n.get("title"),
                            "source": n.get("source"),
                            "importance": n.get("importance"),
                        }
                        for n in (layered_news.get("realtime") or [])[:3]
                    ],
                    "extended": [
                        {
                            "time": n.get("time"),
                            "title": n.get("title"),
                            "source": n.get("source"),
                            "importance": n.get("importance"),
                        }
                        for n in (layered_news.get("extended") or [])[:3]
                    ],
                    "history": [
                        {
                            "time": n.get("time"),
                            "title": n.get("title"),
                            "source": n.get("source"),
                            "importance": n.get("importance"),
                        }
                        for n in (layered_news.get("history") or [])[:3]
                    ],
                    "history_topic": layered_news.get("history_topic") or {},
                },
                "events": [
                    {
                        "time": e.get("time"),
                        "title": e.get("title"),
                        "event_type": e.get("event_type"),
                        "importance": e.get("importance"),
                    }
                    for e in events[:3]
                ],
            }

        quality_overview = data.get("quality_overview") or {}
        news_debug = {}
        for sym, ctx in symbol_contexts.items():
            layered = ctx.get("news") or {}
            news_debug[sym] = {
                "realtime_count": len(layered.get("realtime") or []),
                "extended_count": len(layered.get("extended") or []),
                "history_count": len(layered.get("history") or []),
            }
        context_run_saved = save_agent_context_run(
            agent_name=self.name,
            stock_symbol="*",
            analysis_date=analysis_date,
            context_payload={
                "quality_overview": quality_overview,
                "symbols": compact_context,
            },
            quality={"score": quality_overview.get("avg_score", 0)},
        )
        logger.info(
            "[%s] context_run落库: saved=%s symbols=%s",
            trace_id,
            context_run_saved,
            len(compact_context),
        )

        # 保存到历史记录（白名单必须包含生成时冻结的股性因子凭证 —— 少了它, 正文里有
        # 「股性分 88」而账本一律 unknown, 两处自相矛盾）
        history_saved = self._persist_report(
            result=result,
            data=data,
            context=context,
            raw_extra={
                "quality_overview": quality_overview,
                "context_summary": compact_context,
                "context_payload": context_payload,
                "news": data.get("news"),
                "prompt_context": user_content[:12000],
                "prompt_stats": {
                    "prompt_chars": len(user_content or ""),
                    "system_chars": len(system_prompt or ""),
                    "watchlist_count": len(context.watchlist),
                    "ctx_dropped": data.get("_ctx_dropped") or [],
                    "llm_ms": int((time.monotonic() - start_ts) * 1000),
                },
                "news_debug": news_debug,
                "suggestions": suggestions,
            },
            # 真完成的时刻(报告生成结束时取的带时区时刻), 不是落库时刻
            report_completed_at=report_completed_at,
        )
        if history_saved.body_saved and not history_saved.content_skipped:
            logger.info(
                "[%s] 盘前分析已保存到历史记录: suggestions=%s prompt_chars=%s",
                trace_id,
                len(suggestions),
                len(user_content),
            )
        # 真失败/正文按规则保留/证据没写进 三种状态分别告警(不再压成一句「保存失败」)
        self._log_persist_result(history_saved, trace_id=trace_id, label="盘前报告")

        # 建议池 + 预测后验: 只有「本次正文真的落库且被证明是盘前报告」才写。
        # 盘后/unknown 重跑、正文被按规则保留、降级报告 → 一律跳过(不伪装盘前、不重复灌统计)。
        self._persist_suggestions(
            suggestions=suggestions,
            context=context,
            data=data,
            analysis_date=analysis_date,
            user_content=user_content,
            result=result,
            trace_id=trace_id,
            save_result=history_saved,
        )

        # C4(批次C, 2026-09-06): 盘前埋伏简报推送(站内+外发渠道), 失败静默不拖垮主流程。
        # M7(2026-09-10): ①只推本人(user_id, 不再 user_id=None 全局广播给所有人);
        #                 ②与主报告共用"安静时段 + 12h 去重"闸, 手动/定时重复触发不再重复推。
        try:
            from src.core.notify_center import push_notification
            from src.core.notify_dedupe import (
                build_notify_dedupe_key,
                check_and_mark_notify,
            )

            uid = _resolve_user_id(context)
            policy = getattr(context, "notify_policy", None)
            quiet = False
            if policy is not None:
                try:
                    quiet = bool(policy.is_quiet_now())
                except Exception:
                    quiet = False
            _brief_title = f"盘前埋伏简报 {analysis_date}"
            _dedupe_ttl = 12 * 60
            _scope = (
                f"__notify__:"
                f"{build_notify_dedupe_key(self.name, _brief_title, uid or '*')}"
            )
            allowed = check_and_mark_notify(
                agent_name=self.name, scope=_scope, ttl_minutes=_dedupe_ttl, mark=False
            )

            if quiet or not allowed:
                logger.info(
                    "[%s] 盘前埋伏简报跳过(quiet=%s deduped=%s) user=%s",
                    trace_id,
                    quiet,
                    not allowed,
                    (uid or "global")[:8],
                )
            else:
                _mood = data.get("mood") or {}
                _ab = data.get("ambush_scored") or data.get("ambush_list") or []
                _top = [
                    f"[{a.get('symbol')}] {a.get('catalyst')} 埋伏分{a.get('ambush_total')}({a.get('action', '')})"
                    for a in _ab[:3]
                    if isinstance(a, dict)
                ]
                _mood_line = (
                    f"{_mood.get('label')} 容许度{_mood.get('allowance')}/10"
                    if _mood.get("available")
                    else "无数据"
                )
                _body = (
                    f"情绪: {_mood_line}\n"
                    f"埋伏候选 Top{len(_top)}:\n"
                    + ("\n".join(_top) if _top else "今日无候选(漏斗过滤后为空)")
                    + f"\n催化日历(30天): {len(data.get('catalyst_local') or [])} 条"
                )
                await asyncio.to_thread(
                    push_notification,
                    _brief_title,
                    _body,
                    category="report",
                    level="info",
                    source="premarket_outlook",
                    trace_id=trace_id,
                    user_id=uid,
                )
                check_and_mark_notify(
                    agent_name=self.name, scope=_scope, ttl_minutes=_dedupe_ttl, mark=True
                )
                logger.info(
                    "[%s] 盘前埋伏简报已推送 user=%s", trace_id, (uid or "global")[:8]
                )
        except Exception as e:  # noqa: BLE001
            logger.warning("[%s] 盘前简报推送失败(不影响主流程): %s", trace_id, e)

        logger.info(
            "[%s] 盘前分析完成: elapsed_ms=%s",
            trace_id,
            int((time.monotonic() - start_ts) * 1000),
        )

        return result
