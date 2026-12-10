"""股指期货 IH/IC/IM：前20会员净持仓 + 年化贴水率（2026-12-10）。

## 为什么不用 TQ 的 SC5/SC6/SC7

`sentiment_daily.ih/ic/im_net_position` 来自 TQ `SC5/SC6/SC7`，实测停在 **2026-10-19**
（与两融 `SC1` 同一批客户端序列停更）。中金所每日盘后公布前20会员成交/持仓排名，
免费、权威、可按日期回补，比 TQ 序列更可靠。

## 三个口径

1. **净持仓** = Σ前20`持买单量` − Σ前20`持卖单量`（当月合约，单位手）。
   中金所 CSV 一行一个席位、同一文件里成交量/买/卖三张榜共用 `排名` 列。
2. **贴水** `basis_pct = (spot − fut) / spot × 100` —— **正数=期货贴水**（期货比现货便宜），
   与「年化贴水率」同号。指数期货长年贴水，贴水扩大=对冲/看空力量增强。
3. **年化** = `basis_pct × 365 / days_to_expiry`，到期日 = 交割月**第三个周五**。

## 不补数原则

- 期货价或现货价任一缺失 → `futures_close/spot_close` 照实写 NULL，`basis_pct`/`annualized_pct`
  一并不写（绝不拿单边价硬算）；
- 中金所当日文件未发布（节假日/尚未公布）→ 返回 `ok=False, reason=...`，不写空行；
- 只更新 `sentiment_daily` 里**已存在**的两融/情绪行，不新建全 NULL 行。
"""
from __future__ import annotations

import csv
import io
import logging
import re
import urllib.request
from datetime import date, datetime, timezone
from typing import Any, Callable, Iterable, Sequence

logger = logging.getLogger(__name__)

JOB_KIND = "index_futures_daily"
JOB_LABEL = "股指期货净持仓+贴水"

CFFEX_URL = "http://www.cffex.com.cn/sj/ccpm/{yyyymm}/{dd}/{product}_1.csv"
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
REFERER = "http://www.cffex.com.cn/"

#: 品种 → (现货指数代码, 现货名)
PRODUCTS: dict[str, tuple[str, str]] = {
    "IH": ("000016", "上证50"),
    "IC": ("000905", "中证500"),
    "IM": ("000852", "中证1000"),
}

CONTRACT_RE = re.compile(r"^(IH|IC|IM)(\d{4})$")

CALIBER = (
    "净持仓=中金所前20会员(Σ持买单量−Σ持卖单量, 当月合约, 手)；"
    "贴水 basis_pct=(现货−期货)/现货×100，正=贴水；"
    "年化=贴水×365/到期天数(交割月第三个周五)；期货价取新浪 nf_合约，现货取库内指数日K。"
)


def third_friday(year: int, month: int) -> date:
    """交割月第三个周五（中金所股指期货最后交易日）。"""
    first = date(year, month, 1)
    # weekday(): Mon=0 … Fri=4
    offset = (4 - first.weekday()) % 7
    return date(year, month, 1 + offset + 14)


def parse_contract(contract: str) -> tuple[str, int, int] | None:
    m = CONTRACT_RE.match(str(contract or "").strip().upper())
    if not m:
        return None
    yy = int(m.group(2)[:2])
    mm = int(m.group(2)[2:])
    if not 1 <= mm <= 12:
        return None
    return m.group(1), 2000 + yy, mm


def days_to_expiry(contract: str, today: date) -> int | None:
    parsed = parse_contract(contract)
    if not parsed:
        return None
    _product, year, month = parsed
    expiry = third_friday(year, month)
    delta = (expiry - today).days
    return delta if delta >= 0 else None


def parse_cffex_positions(csv_text: str) -> dict[str, dict[str, Any]]:
    """解析 `<P>_1.csv` → {contract: {long, short, net, volume, trade_date}}。

    文件结构（GBK, 两行表头）::

        交易日,合约,排名,成交量排名,,,持买单量排名,,,持卖单量排名,,
        ,,,会员简称,成交量,比上一交易日增减,会员简称,持买单量,比上一交易日增减,会员简称,持卖单量,比上一交易日增减
        20261210,IM2612,1,中信期货(代客),102721,12480,中信期货(代客),44786,4933,中信期货(代客),56594,4572

    同一 `排名` 行里三张榜并列，所以按行累加即可（前20 = 文件里的全部行，通常正好 20 行）。
    """
    out: dict[str, dict[str, Any]] = {}
    reader = csv.reader(io.StringIO(csv_text))
    for row in reader:
        if len(row) < 12:
            continue
        trade_date = str(row[0]).strip()
        contract = str(row[1]).strip().upper()
        if not trade_date.isdigit() or not CONTRACT_RE.match(contract):
            continue

        def _int(idx: int) -> int:
            raw = str(row[idx]).replace(",", "").strip()
            try:
                return int(float(raw))
            except (TypeError, ValueError):
                return 0

        bucket = out.setdefault(
            contract,
            {"trade_date": trade_date, "long": 0, "short": 0, "volume": 0},
        )
        bucket["volume"] += _int(4)      # 成交量
        bucket["long"] += _int(7)        # 持买单量
        bucket["short"] += _int(10)      # 持卖单量
    for bucket in out.values():
        bucket["net"] = bucket["long"] - bucket["short"]
    return out


def main_contract(contracts: dict[str, dict[str, Any]], today: date) -> str | None:
    """当月合约优先（未到期且成交量最大）；都到期则取成交量最大者。"""
    live = [(c, v) for c, v in contracts.items() if days_to_expiry(c, today) is not None]
    pool = live or list(contracts.items())
    if not pool:
        return None
    return max(pool, key=lambda kv: kv[1].get("volume") or 0)[0]


def compute_basis(spot: float | None, fut: float | None, days: int | None) -> tuple[float | None, float | None]:
    """→ (basis_pct, annualized_pct)；任一价缺失或 days 无意义 → (None, None)。"""
    if not spot or not fut or spot <= 0:
        return None, None
    basis = (spot - fut) / spot * 100.0
    if not days or days <= 0:
        return basis, None
    return basis, basis * 365.0 / days


def fetch_cffex_csv(product: str, day: date, *, timeout: int = 20) -> str:
    url = CFFEX_URL.format(yyyymm=f"{day:%Y%m}", dd=f"{day:%d}", product=product)
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Referer": REFERER})
    body = urllib.request.urlopen(req, timeout=timeout).read()
    text = body.decode("gbk", "replace")
    if "<html" in text[:200].lower():
        raise ValueError(f"中金所未发布 {product} @ {day}（返回 HTML 壳）")
    return text


def fetch_futures_close(contract: str, *, timeout: int = 15) -> float | None:
    """新浪期货实时行情 → 最新价。`nf_IM2612` 优先，失败退回主力连续 `nf_IM0`。"""
    code = contract.upper()
    fallback = f"{code[:2]}0"
    for sym in (code, fallback):
        url = f"https://hq.sinajs.cn/list=nf_{sym}"
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA, "Referer": "https://finance.sina.com.cn/"})
            text = urllib.request.urlopen(req, timeout=timeout).read().decode("gbk", "replace")
        except Exception:  # noqa: BLE001
            continue
        m = re.search(r'="([^"]*)"', text)
        if not m or not m.group(1).strip():
            continue
        parts = m.group(1).split(",")
        if len(parts) < 4:
            continue
        try:
            return float(parts[3]) or None  # 0=开 1=高 2=低 3=最新
        except (TypeError, ValueError):
            continue
    return None


EM_KLINE_API = (
    "https://push2his.eastmoney.com/api/qt/stock/kline/get"
    "?secid=220.{contract}&fields1=f1,f2,f3&fields2=f51,f53&klt=101&fqt=0&end=20500101&lmt={lmt}"
)
EM_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"


def eastmoney_futures_history(contract: str, *, lmt: int = 400, timeout: int = 20) -> dict[str, float]:
    """东财 `220.<合约>` 日K → {date: close}。实测 `8.IM2612` 为 null、`220.IM2612` 有数。"""
    import json
    import urllib.request as _url

    url = EM_KLINE_API.format(contract=contract.upper(), lmt=int(lmt))
    req = _url.Request(url, headers={"User-Agent": EM_UA, "Referer": "https://quote.eastmoney.com/"})
    payload = json.loads(_url.urlopen(req, timeout=timeout).read())
    data = payload.get("data") or {}
    out: dict[str, float] = {}
    for line in data.get("klines") or []:
        parts = str(line).split(",")
        if len(parts) < 2:
            continue
        try:
            out[parts[0][:10]] = float(parts[1])
        except (TypeError, ValueError):
            continue
    return out



SINA_HIST_API = (
    "https://stock2.finance.sina.com.cn/futures/api/jsonp.php/var%20_t=/"
    "InnerFuturesNewService.getDailyKLine?symbol={contract}"
)


def sina_futures_history(contract: str, *, timeout: int = 20) -> dict[str, float]:
    """新浪合约日K → {date: close}。

    实测（2026-12-10 生产）：`
    InnerFuturesNewService.getDailyKLine?symbol=IM2612` 返回上市以来全部日K（d/o/h/l/c/v/p），
    而 `IndexService.getInnerFuturesDailyKLine?symbol=IM2612` 返回 null；东财 `220.<合约>`
    同日 `RemoteDisconnected`（限流）。所以历史价主源=新浪合约日K，东财仅保留作兜底。
    """
    import json
    import urllib.request as _url

    url = SINA_HIST_API.format(contract=str(contract).upper())
    req = _url.Request(url, headers={"User-Agent": UA, "Referer": "https://finance.sina.com.cn/"})
    raw = _url.urlopen(req, timeout=timeout).read().decode("gbk", "replace")
    left = raw.find("([")
    right = raw.rfind("])")
    if left < 0 or right < 0:
        return {}
    try:
        rows = json.loads(raw[left + 1 : right + 1])
    except Exception:  # noqa: BLE001
        return {}
    out: dict[str, float] = {}
    for row in rows or []:
        d = str(row.get("d") or "")[:10]
        try:
            out[d] = float(row.get("c"))
        except (TypeError, ValueError):
            continue
    return out


def spot_closes(symbols: Sequence[str], day: date, session_factory=None) -> dict[str, float]:
    """当日指数现货收盘 → {symbol: close}。

    2026-12-11 修正：原先走库内 `klines` 裸代码（`000905` 会命中深市个股，spot 变成 8.9），
    现在统一委托 `_spot_close_map`（TQ 指数、带 .SH 后缀），只认**当日**那根，不沿用前值。
    """
    iso = day.isoformat()
    pairs = _spot_close_map(symbols, day, day, session_factory=session_factory)
    return {sym: close for (sym, d), close in pairs.items() if d == iso}


def sync_index_futures(
    day: date | None = None,
    *,
    csv_fetcher: Callable[[str, date], str] | None = None,
    quote_fetcher: Callable[[str], float | None] | None = None,
    session_factory=None,
) -> dict:
    """采集当日 IH/IC/IM：前20净持仓 + 期货价 + 现货价 → 贴水/年化。"""
    from sqlalchemy import text

    day = day or date.today()
    csv_fetcher = csv_fetcher or fetch_cffex_csv
    quote_fetcher = quote_fetcher or fetch_futures_close
    if session_factory is None:
        from src.db.session import SessionLocal as session_factory  # type: ignore[assignment]

    rows: list[dict[str, Any]] = []
    errors: dict[str, str] = {}
    for product, (spot_symbol, spot_name) in PRODUCTS.items():
        try:
            text_csv = csv_fetcher(product, day)
        except Exception as e:  # noqa: BLE001
            errors[product] = f"{type(e).__name__}: {e}"
            continue
        contracts = parse_cffex_positions(text_csv)
        main = main_contract(contracts, day)
        if not main:
            errors[product] = "无有效合约"
            continue
        info = contracts[main]
        rows.append(
            {
                "product": product,
                "contract": main,
                "net": int(info["net"]),
                "long": int(info["long"]),
                "short": int(info["short"]),
                "volume": int(info["volume"]),
                "spot_symbol": spot_symbol,
                "spot_name": spot_name,
            }
        )

    if not rows:
        return {"ok": False, "reason": "中金所无数据", "errors": errors, "trade_date": day.isoformat()}

    spots = spot_closes([r["spot_symbol"] for r in rows], day, session_factory=session_factory)

    today = date.today()
    hist_cache: dict[str, dict[str, float]] = {}
    for r in rows:
        if day != today:
            # 历史日不能用实时价（那里是**今天**的最新价）→ 取该合约当日收盘
            if r["contract"] not in hist_cache:
                try:
                    hist_cache[r["contract"]] = sina_futures_history(r["contract"])
                except Exception:  # noqa: BLE001
                    hist_cache[r["contract"]] = {}
            r["futures_close"] = hist_cache[r["contract"]].get(day.isoformat())
        else:
            r["futures_close"] = quote_fetcher(r["contract"])
        r["spot_close"] = spots.get(r["spot_symbol"])
        days = days_to_expiry(r["contract"], day)
        r["days_to_expiry"] = days
        r["basis_pct"], r["annualized_pct"] = compute_basis(r["spot_close"], r["futures_close"], days)

    payload = [
        {
            "trade_date": day,
            "product": r["product"],
            "contract": r["contract"],
            "long": r["long"],
            "short": r["short"],
            "net": r["net"],
            "volume": r["volume"],
            "futures_close": r["futures_close"],
            "spot_close": r["spot_close"],
            "spot_symbol": f"{r['spot_symbol']}.SH",
            "days_to_expiry": r["days_to_expiry"],
            "basis_pct": r["basis_pct"],
            "annualized_pct": r["annualized_pct"],
            "source": "cffex+sina+klines",
        }
        for r in rows
    ]
    _upsert_rows(payload, session_factory=session_factory)

    return {
        "ok": True,
        "trade_date": day.isoformat(),
        "rows": [
            {
                "product": r["product"],
                "contract": r["contract"],
                "net_position": r["net"],
                "futures_close": r["futures_close"],
                "spot_close": r["spot_close"],
                "days_to_expiry": r["days_to_expiry"],
                "basis_pct": None if r["basis_pct"] is None else round(r["basis_pct"], 2),
                "annualized_pct": None if r["annualized_pct"] is None else round(r["annualized_pct"], 2),
            }
            for r in rows
        ],
        "errors": errors,
        "caliber": CALIBER,
    }


def _spot_close_map(symbols: Sequence[str], start: date, end: date, session_factory=None) -> dict[tuple[str, str], float]:
    """指数现货收盘 → {(symbol, iso_date): close}。

    ⚠️ 不能用库内 `klines`：那里存的是**裸代码**，`000905` 既是中证500 也是深市个股，
    前缀匹配会拿到个股价（2026-12-10 实测 IC 贴水全错、spot 出现 8.9 这种数）。
    改走 TQ 指数日K（`000905.SH` 带后缀，无歧义），一次批量取回再按区间过滤。
    """
    from marketdata.vendors.tq import tq_rpc

    out: dict[tuple[str, str], float] = {}
    codes = [f"{str(sym).split('.')[0]}.SH" for sym in symbols]
    if not codes:
        return out
    span = max(60, (end - start).days + 30)
    try:
        payload = tq_rpc(
            "get_market_data",
            {"stock_list": codes, "period": "1d", "count": int(span)},
            timeout=40,
        )
    except Exception as e:  # noqa: BLE001 - 现货拿不到就不算贴水（不猜）
        logger.warning("[cffex] 指数现货获取失败: %s", e)
        return out
    for code in codes:
        node = payload.get(code) if isinstance(payload, dict) else None
        if not isinstance(node, dict):
            continue
        dates = node.get("Date") or []
        closes = node.get("Close") or []
        base = code.split(".")[0]
        for i, raw_date in enumerate(dates):
            s_ = str(raw_date).replace("-", "")[:8]
            if len(s_) < 8 or not s_.isdigit():
                continue
            iso = f"{s_[:4]}-{s_[4:6]}-{s_[6:8]}"
            try:
                close = float(closes[i])
            except (TypeError, ValueError, IndexError):
                continue
            out[(base, iso)] = close
    return out


LEGACY_SENTIMENT_TABLE = "market_sentiment_daily"


def _legacy_sentiment_available(engine) -> bool:
    """兼容旧列写回前先探表（真名 `market_sentiment_daily`）。

    在**独立连接**上探测并在失败后回滚，避免把写事务打进 aborted 状态
    （2026-12-10 生产实测：UPDATE 不存在的表会让整笔 upsert 一起回滚）。
    """
    from sqlalchemy import text

    try:
        with engine.connect() as conn:
            try:
                return conn.execute(
                    text("SELECT to_regclass(:t)"), {"t": LEGACY_SENTIMENT_TABLE}
                ).scalar() is not None
            except Exception:  # noqa: BLE001 - sqlite 无 to_regclass
                conn.rollback()
                conn.execute(text(f"SELECT 1 FROM {LEGACY_SENTIMENT_TABLE} LIMIT 1"))
                return True
    except Exception:  # noqa: BLE001
        return False


def _upsert_rows(rows: list[dict[str, Any]], session_factory=None) -> int:
    """落库（幂等 upsert + 兼容旧列 UPDATE）。返回写入行数。"""
    from sqlalchemy import text

    if session_factory is None:
        from src.db.session import SessionLocal as session_factory  # type: ignore[assignment]
    sess = session_factory()
    written = 0
    legacy_ok = _legacy_sentiment_available(sess.get_bind())
    try:
        for r in rows:
            sess.execute(
                text(
                    "INSERT INTO index_futures_daily "
                    "(trade_date, product, contract, long_position, short_position, net_position, total_volume, "
                    " futures_close, spot_close, spot_symbol, days_to_expiry, basis_pct, annualized_pct, source, updated_at) "
                    "VALUES (:td, :p, :c, :l, :s, :n, :v, :fut, :spot, :ss, :dte, :basis, :ann, :src, :now) "
                    "ON CONFLICT (trade_date, product) DO UPDATE SET "
                    "contract=EXCLUDED.contract, long_position=EXCLUDED.long_position, short_position=EXCLUDED.short_position, "
                    "net_position=EXCLUDED.net_position, total_volume=EXCLUDED.total_volume, futures_close=EXCLUDED.futures_close, "
                    "spot_close=EXCLUDED.spot_close, spot_symbol=EXCLUDED.spot_symbol, days_to_expiry=EXCLUDED.days_to_expiry, "
                    "basis_pct=EXCLUDED.basis_pct, annualized_pct=EXCLUDED.annualized_pct, source=EXCLUDED.source, "
                    "updated_at=EXCLUDED.updated_at"
                ),
                {
                    "td": r["trade_date"],
                    "p": r["product"],
                    "c": r["contract"],
                    "l": r["long"],
                    "s": r["short"],
                    "n": r["net"],
                    "v": r["volume"],
                    "fut": r.get("futures_close"),
                    "spot": r.get("spot_close"),
                    "ss": r.get("spot_symbol"),
                    "dte": r.get("days_to_expiry"),
                    "basis": r.get("basis_pct"),
                    "ann": r.get("annualized_pct"),
                    "src": r.get("source", "cffex+sina+klines"),
                    "now": datetime.now(timezone.utc),
                },
            )
            if legacy_ok:
                col = f"{r['product'].lower()}_net_position"
                # `market_sentiment_daily.trade_date` 是 **TEXT**，传 date 会报
                # `operator does not exist: text = date`（2026-12-10 生产实测），统一转字符串。
                sess.execute(
                    text(f"UPDATE {LEGACY_SENTIMENT_TABLE} SET {col} = :n WHERE trade_date = :td"),
                    # 该表键是 **'YYYYMMDD' 紧凑字符串**（实测末行 `20261209`），不是 ISO。
                    {"n": r["net"], "td": str(r["trade_date"]).replace("-", "")[:8]},
                )
            written += 1
        sess.commit()
    finally:
        sess.close()
    return written


def backfill(start: date, end: date, *, session_factory=None, progress=None) -> dict:
    """按工作日回补：中金所排名（净持仓）+ 东财 `220.<合约>` 历史收盘（期货）+ 库内指数日K（现货）。

    贴水计算需要的三个输入全部按**同一交易日**对齐；任一缺失该行 basis/annualized 为 NULL。
    """
    days: list[date] = []
    cur = start
    while cur <= end:
        if cur.weekday() < 5:
            days.append(cur)
        cur = date.fromordinal(cur.toordinal() + 1)

    # 1) 每个交易日的中金所排名 → 合约与净持仓
    per_day: list[dict[str, Any]] = []
    skipped: list[str] = []
    for d in days:
        day_rows: list[dict[str, Any]] = []
        for product, (spot_symbol, _name) in PRODUCTS.items():
            try:
                text_csv = fetch_cffex_csv(product, d)
            except Exception:  # noqa: BLE001 - 节假日/未发布 → 跳过该日
                continue
            contracts = parse_cffex_positions(text_csv)
            main = main_contract(contracts, d)
            if not main:
                continue
            info = contracts[main]
            day_rows.append(
                {
                    "trade_date": d,
                    "product": product,
                    "contract": main,
                    "long": int(info["long"]),
                    "short": int(info["short"]),
                    "net": int(info["net"]),
                    "volume": int(info["volume"]),
                    "spot_symbol": f"{spot_symbol}.SH",
                }
            )
        if day_rows:
            per_day.append({"date": d, "rows": day_rows})
        else:
            skipped.append(d.isoformat())
        if progress:
            progress(len(per_day), len(skipped))

    if not per_day:
        return {"ok": False, "reason": "区间内中金所无任何数据", "days": len(days)}

    # 2) 期指历史收盘（每个用到的合约只拉一次）
    contracts_needed = {r["contract"] for d in per_day for r in d["rows"]}
    fut_hist: dict[str, dict[str, float]] = {}
    hist_fail: list[str] = []
    for contract in sorted(contracts_needed):
        try:
            fut_hist[contract] = sina_futures_history(contract)
        except Exception:  # noqa: BLE001
            hist_fail.append(contract)
            fut_hist[contract] = {}

    # 3) 现货收盘（一次区间查询）
    spots = _spot_close_map(sorted({r["spot_symbol"] for d in per_day for r in d["rows"]}), start, end, session_factory)
    rows: list[dict[str, Any]] = []
    for d in per_day:
        iso = d["date"].isoformat()
        for r in d["rows"]:
            fut = fut_hist.get(r["contract"], {}).get(iso)
            spot = spots.get((r["spot_symbol"].split(".")[0], iso))
            dte = days_to_expiry(r["contract"], d["date"])
            basis, ann = compute_basis(spot, fut, dte)
            rows.append(
                {
                    **r,
                    "futures_close": fut,
                    "spot_close": spot,
                    "days_to_expiry": dte,
                    "basis_pct": basis,
                    "annualized_pct": ann,
                    "source": "cffex+eastmoney+klines",
                }
            )

    written = _upsert_rows(rows, session_factory=session_factory)
    with_basis = sum(1 for r in rows if r["basis_pct"] is not None)
    return {
        "ok": written > 0,
        "days": len(days),
        "days_with_positions": len(per_day),
        "skipped_days": skipped[:10],
        "skipped_count": len(skipped),
        "rows": written,
        "rows_with_basis": with_basis,
        "quote_missing_contracts": hist_fail,
    }


def run_job(*, day: date | None = None) -> dict:
    """cron 入口（交易日 17:10，中金所盘后排名已发布）。"""
    from src.core.jobs import jobs
    from src.core.trade_phase import cn_now
    from src.core.trading_calendar import is_trading_day

    today = day or cn_now().date()
    if not is_trading_day(today):
        return {"ok": True, "skipped": "non_trading_day"}
    job_id, is_new = jobs.create(JOB_KIND, JOB_LABEL)
    if not is_new:
        return {"ok": True, "skipped": "in_flight", "job_id": job_id}
    try:
        jobs.start(job_id, "fetching")
        out = sync_index_futures(today)
    except Exception as e:  # noqa: BLE001
        jobs.fail(job_id, str(e))
        logger.exception("股指期货采集异常: %s", e)
        return {"ok": False, "error": str(e), "job_id": job_id}
    jobs.finish(job_id, out, context="股指期货: ")
    return {**out, "job_id": job_id}
