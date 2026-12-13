import math
import os

from fastapi import FastAPI, Depends, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from src.web.api import (
    stocks,
    agents,
    presets,
    settings,
    logs,
    providers,
    channels,
    datasources,
    subscriptions,
    accounts,
    history,
    news,
    market,
    reports,
    strategies,
    auth,
    suggestions,
    quotes,
    klines,
    templates,
    feedback,
    discovery,
    price_alerts,
    context,
    recommendations,
    dashboard,
    paper_trading,
    chat,
    forecast,
    calendar,
    market_data,
    cancel_profile,
    price_distribution,
    tdx,
    shadow,
    behavior_lab,
    time_machine,
    ths,
    darkflow,
    decision_pioneer,
    pioneer_indicators,
    war_report,
    decision,
    resonance,
    stock_pool,
    boards,
    main_flow,
    etf_watch,
    theme_mood,
    auction_pool,
    cb_radar,
    copilot,
    abnormal_moves,
    gap_study,
    market_phase,
    chat_upload,
    chat_admin,
    my_ai_services,
    users,
    llm_usage,
    profile,
    learning_reference,
    export as export_data,
    user_data,
    audit,
    market_mainline,
    sentiment_series,
    market_replay,
    index_fg,
    market_scan,
    seal_quality,
    demon_pool,
    fund_structure,
    signals_review,
    market_archive,
)
from src.web.api import copilot_jobs, copilot_workbench
from src.web.api import factors
from src.web.api import jobs as jobs_api
from src.web.api import notifications
from src.web.api import health as health_router
from src.web.api import service_config
from src.web.api import insights
from src.web.api import wechat_bind
from src.web.api import thsdk_snapshot, thsdk_alert as thsdk_alert_router
from src.web.api import thsdk_extended as thsdk_extended_router
from src.web.api import thsdk_ext as thsdk_ext_router
from src.web.api import catalyst as catalyst_router
from src.web.api.auth import get_current_user
from src.web.api.settings import get_app_version
from src.web.response import ResponseWrapperMiddleware

app = FastAPI(
    title="SIDA API",
    version="0.1.0",
    redirect_slashes=False,  # 避免重定向丢失 Authorization header
    # 安全: 生产关闭 API 文档(/docs /redoc /openapi.json), 防接口地图泄露(2026-08-15 公开 demo 后)
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
)


# ========== 非有限数入参的统一 422 出口(2026-10-29 复审) ==========
# Pydantic v2 的 `allow_inf_nan=False` 只保证"拒收", 但默认 422 处理器会把原始
# 入参值原样回显(`{"input": nan}`); Starlette 的 JSONResponse 用
# `json.dumps(allow_nan=False)` ⇒ 序列化当场 ValueError ⇒ 客户端拿到的是 **500**,
# 看起来像服务端故障, 实际是干净的参数错误。这里把回显里的非有限浮点压成字符串
# 常量("NaN"/"Infinity"/"-Infinity"), 其余结构保持与 FastAPI 默认完全一致。


def _json_safe(value):
    """递归把非有限浮点换成可序列化字符串; 其余值原样返回。"""
    if isinstance(value, float):
        if math.isnan(value):
            return "NaN"
        if math.isinf(value):
            return "Infinity" if value > 0 else "-Infinity"
        return value
    if isinstance(value, dict):
        return {str(k): _json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(v) for v in value]
    return value


@app.exception_handler(RequestValidationError)
async def _safe_request_validation_error_handler(request, exc: RequestValidationError):
    return JSONResponse(
        status_code=422,
        content={"detail": _json_safe(jsonable_encoder(exc.errors()))},
    )

# GZip 压缩(2026-08-10): 静态 JS 2.3MB 未压缩, 跨境弱网加载慢 → 压缩后 ~600KB
# ⚠️ 顺序关键: Starlette add_middleware 后加的在更外层(先执行)。
# 正确: ResponseWrapper 先 add(内层, 先拿到后端原始响应并包装),
#      GZip 后 add(外层, 最后压缩包装后的响应)。
# 之前顺序反了(GZip内层), wrapper 收到压缩字节流 → JSON 解析失败 → 返回裸数据(设置页"都没了")。
app.add_middleware(ResponseWrapperMiddleware)
from starlette.middleware.gzip import GZipMiddleware
app.add_middleware(GZipMiddleware, minimum_size=1000)
# P1-8 (2026-08-23 审计): 解析 CORS 来源(给下方 CORSMiddleware 用)。
# 必须在 CORSMiddleware add 之前解析 env, 但 add 顺序按 Starlette 语义: Audit 先 add
# (最内), CORS 最后 add (最外)。所以解析放在这里, 真正 add 放到下面业务中间件组里。
_cors_origins = [origin.strip() for origin in os.getenv("CORS_ORIGINS", "http://localhost:8000").split(",") if origin.strip()]
# (CORSMiddleware 已上移到业务中间件之后 add, 见下方)
# 2026-08-17 v0.2.65 (Phase 1): 统一网关中间件
# - JWTDecodeMiddleware: 解析 JWT 放 request.state.user(给限流/日志用)
# - RateLimitMiddleware: 基于 IP/user_id 限流(Redis 优先, 内存降级)
# - RequestLoggerMiddleware: 结构化 JSON 日志(给 Loki 聚合)
# - AuditMiddleware (2026-08-18): 写操作自动审计(自己解 JWT, 不依赖中间件顺序)
#
# P1-8 (2026-08-23 审计): 修正 add_middleware 顺序, 真正匹配原注释意图。
# Starlette `add_middleware` 后加的先执行(越后越外层)。
# 目标实际执行顺序(从最外到最内): CORS → 日志 → 限流 → JWT → 审计 → 路由
# → add 顺序必须反着来: Audit(先add=最内) → JWT → 限流 → 日志 → CORS(后add=最外)
# 收益: CORS 最外 → 即使被限流/鉴权拒也会带 CORS 头; 限流先于 JWT → 匿名爆破
#      不付 JWT 解码 CPU; 日志在内, 限流外 → 能看到被限流的请求; 审计最内 →
#      拿到 request.state.user 并对 2xx 写操作落 audit_logs。
from src.web.middleware import (
    JWTDecodeMiddleware,
    RateLimitMiddleware,
    RequestLoggerMiddleware,
    AuditMiddleware,
    SecurityHeadersMiddleware,
    CSRFProtectionMiddleware,
)
app.add_middleware(AuditMiddleware)        # innermost: add first
app.add_middleware(JWTDecodeMiddleware)    # user state for downstream
app.add_middleware(RateLimitMiddleware)    # rejects before JWT decode cost on attacks
app.add_middleware(RequestLoggerMiddleware)  # sees rate-limited requests too
app.add_middleware(CSRFProtectionMiddleware)  # 写操作双提交 Cookie 校验(Bearer 跳过)
app.add_middleware(CORSMiddleware,         # outermost: CORS headers even on 429/401
    allow_origins=_cors_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)
# 安全头最外: 4xx/5xx/CSRF 拒绝响应也带 CSP
app.add_middleware(SecurityHeadersMiddleware)

# 轻量错误追踪(2026-08-21): 捕获未处理异常 → JSONL 落盘 + 高频聚合告警
# 尽量内层(最后 add)以贴近路由, 捕获路由/处理器抛出的未处理异常, 原样 re-raise 不吞。
from src.core.error_tracker import install_error_tracker

install_error_tracker(app)

# API 版本化别名(2026-08-21): /api/v1/* → /api/* 透明改写
# 现有前端零改动; 将来破坏性 v2 只需新增路由表 + 调整别名, 老路径平滑保留。
from src.web.api_version import ApiVersionAliasMiddleware

app.add_middleware(ApiVersionAliasMiddleware, prefix="/api/v1")


# ════════════════════════════════════════════════════════════════════
# 账号权限控制(2026-08-15 RBAC): 角色权限驱动, 替代 username==demo 硬编码
# 1) guest(demo) 隔离: 只读浏览 + 管理页 403 + GET 限流 + 自选增删例外(行为保持现状)
# 2) 管理区 RBAC: 管理区路径 → 对应 manage_* 权限点; owner 全过,
#    member 默认无 manage_* → 403(owner 可在 users.permissions 数组给 member
#    加白名单权限点, 向后兼容通道); /api/settings /api/providers 的 GET
#    允许浏览(敏感 key 已掩码)。
# 判定: JWT payload.username + payload.role → ROLE_PERMISSIONS。
# 登录/刷新在认证前(无 token), 不受影响。
# ════════════════════════════════════════════════════════════════════
_DEMO_ADMIN_PREFIXES = (
    "/api/datasources",
    "/api/settings",
    "/api/ai-services",
    "/api/agents",
    "/api/strategies",
    "/api/users",
    "/api/shadow",
    "/api/behavior-lab",
    "/api/paper-trading",
    "/api/forecast/predict",
    "/api/upload",
    "/api/reports/generate",
    "/api/wechat",
)

# 管理区路径 → 所需权限点(2026-08-15 RBAC; /api/providers 原不在隔离列表,
# 现纳入管理区, GET 仍可浏览)
# 2026-08-16 调整: /api/agents GET 放行(member 个股 AI 分析页需要拉 Agent
# 列表/能力, 只读无风险); /api/reports/generate、/api/strategies 移出管理区 ——
# 前者无对应路由(死配置); 后者 v0.2.47 已把策略库并入机会页(member 可见),
# 且该前缀下 list/get/scan/apply 全部为只读或纯计算端点(无写操作,
# 策略写入在 /api/recommendations), member 机会页的策略筛选/扫描需要它们。
_ADMIN_PREFIX_PERMISSIONS = {
    "/api/datasources": "manage_datasources",
    "/api/settings": "manage_settings",
    "/api/ai-services": "manage_ai_services",
    "/api/providers": "manage_ai_services",
    "/api/agents": "manage_agents",
    "/api/users": "manage_users",
    "/api/shadow": "manage_shadow",
    "/api/behavior-lab": "manage_shadow",
    "/api/paper-trading": "manage_paper_trading",
    "/api/forecast/predict": "run_prediction",
    "/api/upload": "upload_files",
    # P0(2026-09-18): 密钥轮换仅 owner(端点内还有 require_owner 双保险)
    "/api/admin": "manage_settings",
}
# 管理区中允许 GET 浏览的路径(敏感 key 已掩码, 只读无风险)
_READABLE_ADMIN_PREFIXES = ("/api/settings", "/api/providers", "/api/agents")

# 用户侧功能、却因路径落在管理区前缀下而被误拦的端点（2026-10-27 线上事故）。
# 「盘中扫描」POST /api/agents/intraday/scan 是首页与个股页的用户功能
# （扫的是当前用户自己的持仓与监测股），但它在 /api/agents 前缀下，
# 于是被 manage_agents 拦住 —— pro / member 点「盘中扫描」必定 403
# 「无权限访问该管理功能」，只有 owner 能用。放行**精确路径**，
# 不放行整段前缀：写配置（PUT / DELETE / trigger）仍然要 manage_agents。
_USER_FACING_ADMIN_EXCEPTIONS = frozenset({
    ("POST", "/api/agents/intraday/scan"),
})

#: 版本别名前缀(与 ApiVersionAliasMiddleware 同规则: /api/v1/<rest> → /api/<rest>)
_API_VERSION_PREFIX = "/api/v1"


def _authz_path(path: str) -> str:
    """权限判定用的**规范路径**: 把 `/api/v1/*` 还原成 `/api/*`。

    为什么必须还原: 中间件栈里 `ApiVersionAliasMiddleware` 是**内层**(后 add 的
    demo 隔离中间件在外层), 于是这里看到的还是原始 `/api/v1/datasources/1`,
    前缀表 `_ADMIN_PREFIX_PERMISSIONS` 里的 `/api/datasources` 匹配不上 →
    `admin_prefix_denied` 返回 False → member 走 `/api/v1/...` 就能写管理区。

    实测(2026-11-07 复审):
        PUT /api/settings/http_proxy     → 403
        PUT /api/v1/settings/http_proxy  → 200(member 改全站出网代理)
    同一手法对 `/api/datasources`(数据源凭证)、`/api/providers`(AI 服务 key)、
    `/api/agents` 全部成立。判定按最终路由路径来, 才不会随别名/改写漏。
    """
    if path == _API_VERSION_PREFIX or path.startswith(_API_VERSION_PREFIX + "/"):
        return "/api" + path[len(_API_VERSION_PREFIX):]
    return path


def admin_prefix_denied(method: str, path: str, perms: set) -> bool:
    """管理区前缀鉴权判定（中间件用）。True = 应当 403。

    抽成纯函数是为了能单测：这条 403 影响所有 pro/member 用户，
    而开发环境通常只有 owner 账号，端到端根本复现不出来（本次就是这样漏到线上的）。
    """
    # 防御性去掉 query/fragment：中间件拿的是 request.url.path（本无 query），
    # 但这个纯函数要能被直接调用/单测，别让调用方多传一个参数就判错。
    normalized = path.split("?", 1)[0].split("#", 1)[0].rstrip("/") or "/"
    # 版本别名归一(2026-11-07): /api/v1/x 最终路由到 /api/x, 判权必须按后者算,
    # 否则 member 只要在 URL 里插一层 /v1 就绕过全部管理区前缀鉴权(实测 200 写穿)。
    normalized = _authz_path(normalized)
    if (method.upper(), normalized) in _USER_FACING_ADMIN_EXCEPTIONS:
        return False
    for prefix, required in _ADMIN_PREFIX_PERMISSIONS.items():
        if not normalized.startswith(prefix):
            continue
        if required in perms:
            return False
        # 只读浏览例外: settings/providers/agents 的 GET（敏感 key 已掩码）
        if method.upper() in ("GET", "HEAD") and prefix in _READABLE_ADMIN_PREFIXES:
            return False
        return True
    return False



def _resolve_user_auth(username: str) -> tuple[str | None, set[str]]:
    """查 DB 取用户 role + users.permissions 白名单权限点(失败返回 (None, 空集))。

    users.permissions 兼容两种形态:
      - list: ["manage_datasources", ...] 权限点字符串数组(预留格式, 白名单)
      - dict: {"permissions": [...], "model_access": {...}} 新版扩展格式
    """
    try:
        from src.web.database import SessionLocal
        from src.web.models import User

        db = SessionLocal()
        try:
            u = db.query(User).filter(User.username == username).first()
            if not u:
                return None, set()
            extra: set[str] = set()
            perms = u.permissions
            if isinstance(perms, list):
                extra = {p for p in perms if isinstance(p, str)}
            elif isinstance(perms, dict):
                extra = {p for p in perms.get("permissions", []) if isinstance(p, str)}
            role_val = u.role
            return (str(role_val) if role_val is not None else None), extra
        finally:
            db.close()
    except Exception:
        return None, set()


@app.middleware("http")
async def demo_isolation_middleware(request: Request, call_next):
    path = request.url.path
    method = request.method
    # 非 API 路径(静态资源)直接放行
    if not path.startswith("/api/"):
        return await call_next(request)
    # 2026-11-07: 之后的判定一律用**规范化路径**(/api/v1/x → /api/x) —— 端点最终
    # 就是按后者执行的, 判权跟路由必须同一把尺子, 否则 /v1 别名就是一道后门。
    path = _authz_path(path)

    username = None
    payload = None
    # 2026-09-18: 与 HTTP 依赖同源裁决(Bearer 优先 → Cookie) —— 审计归属与真实执行身份一致
    try:
        from src.web.api.auth import decode_token, token_from_request
        raw = token_from_request(request) or ""
        if raw:
            payload = decode_token(raw)
            if payload:
                username = payload.get("username")
    except Exception:
        pass

    # 未认证 / CORS 预检: 放行(各路由自行鉴权)
    if not username or method == "OPTIONS":
        return await call_next(request)

    from src.core.permissions import get_role_permissions

    # role 优先级(P2-2 2026-09-05 28号审计): DB users.role → JWT payload → "member"。
    # 降权后旧 token 不再保持高权限(老 token 无 DB 行时才回落 payload)。
    db_role, extra_perms = _resolve_user_auth(username)
    role = db_role or (payload.get("role") if payload else None) or "member"

    # ── guest(demo) 隔离: 行为保持现状 ──────────────────────────────
    if username == "demo" or role == "guest":
        msg = "演示账号为只读浏览模式,不可修改数据或访问管理页面。请自行部署体验完整功能: https://github.com/xiaoze-hub/Stock-Intelligent-Data-Analytics"
        # 0) GET 限流: 每小时 N 次 API 请求(防爬虫刷数据源配额); N 可在「免费档」面板调
        if method in ("GET", "HEAD"):
            from src.core.demo_limit import allow_api_get, get_hourly_limit

            # 注意: 这里只传用户名(1 参) —— 既有单测用 `lambda uid: True` 打桩本函数,
            # 改签名会连带改测试; 限额配置由 demo_limit 自己读(无 db 时自建只读 session)。
            if not allow_api_get(str((payload or {}).get("sub", ""))):
                _hourly = get_hourly_limit()
                return JSONResponse(status_code=429, content={"code": 429, "success": False, "message": f"演示账号请求过于频繁(每小时限 {_hourly} 次)。请稍后再试,或自行部署体验完整功能: https://github.com/xiaoze-hub/Stock-Intelligent-Data-Analytics"})
        # demo 专属例外: 自选增删(自己的数据, user_id 隔离; 数量上限在接口层)
        is_own_watchlist_write = (
            (method == "POST" and path.rstrip("/") == "/api/stocks")
            or (method == "DELETE" and path.startswith("/api/stocks/"))
        )
        # 1) 写操作: 除自选增删外一律拒绝
        if method not in ("GET", "HEAD", "OPTIONS") and not is_own_watchlist_write:
            return JSONResponse(status_code=403, content={"code": 403, "success": False, "message": msg})
        # 2) 管理区页面隔离: 设置/服务商列表允许浏览(敏感 key 已掩码), 其余管理页仍不可见
        _DEMO_READABLE_PREFIXES = ("/api/settings", "/api/providers")
        if path.startswith(_DEMO_ADMIN_PREFIXES) and not path.startswith(_DEMO_READABLE_PREFIXES):
            return JSONResponse(status_code=403, content={"code": 403, "success": False, "message": msg})
        return await call_next(request)

    # ── 非 guest: 角色权限驱动 ──────────────────────────────────────
    perms = set(get_role_permissions(role))
    perms |= extra_perms  # owner 给 member 开的白名单权限点

    # 自查询例外(2026-08-16): /api/users/me/permissions 是登录用户查自己的
    # 模块权限(前端导航过滤用), 只读且不暴露他人数据 → 任何登录用户放行,
    # 不受 /api/users → manage_users 管理区限制。
    if path.startswith("/api/users/me/permissions") and method in ("GET", "HEAD"):
        return await call_next(request)

    # 管理区鉴权统一走纯函数（可单测）: 见 admin_prefix_denied 的注释
    if admin_prefix_denied(method, path, perms):
        return JSONResponse(
            status_code=403,
            content={"code": 403, "success": False, "message": "无权限访问该管理功能, 请联系管理员"},
        )
    return await call_next(request)

# 认证路由（无需登录）
app.include_router(auth.router, prefix="/api/auth", tags=["auth"])
# 登录验证码(2026-10-31): 一次性图片，免登录、不缓存
from src.web.api import captcha as captcha_router
app.include_router(captcha_router.router, prefix="/api/auth", tags=["auth"])
# 邮箱验证码(2026-09-16): send-code / login-by-email, 免登录
from src.web.api import email_verify as email_verify_router

app.include_router(email_verify_router.router, prefix="/api/auth", tags=["email-verify"])
# 回测只读端点(B2.4): 需登录, 入参有界, 无写操作
from src.web.api import backtest as backtest_api

app.include_router(backtest_api.router, prefix="/api/backtest", tags=["backtest"])
# 行情 WebSocket(2026-08-12): 独立 router, 无路由级 auth(WS 握手与 HTTPBearer 冲突)
from src.web.api.ws_quotes import router as ws_quotes_router

app.include_router(ws_quotes_router, prefix="/api", tags=["quotes-ws"])
# 通知 WebSocket (v0.4.36 P0 派活 1): 实时推送 + 未读小红点
from src.web.api.ws_notifications import router as ws_notif_router

app.include_router(ws_notif_router, prefix="/api", tags=["notif-ws"])
# 市场指数（公共数据，无需登录）
app.include_router(market.router, prefix="/api/market", tags=["market"])

# 盘面指数总览（2026-11-03）：八宽基指数的涨跌幅/成交额/四档资金/涨跌家数
from src.web.api import indexes as indexes_api  # noqa: E402

app.include_router(indexes_api.router, prefix="/api/indexes", tags=["indexes"])
# TradingView Alert Webhook(2026-08-12): 免登录, secret 鉴权
from src.web.api import tradingview_webhook

app.include_router(tradingview_webhook.router, prefix="/api/webhooks", tags=["webhooks"])

# 需要登录的路由
protected = [Depends(get_current_user)]
# 权限点依赖(2026-09-18): 把 pro 专属功能的收口做成路由级依赖, 三条入口(HTTP API /
# 外部 skill / 聊天工具)同一套判定。免费档可运行时调整, 见 src/core/free_tier.py。
from src.core.permissions import (  # noqa: E402
    PERM_VIEW_AUCTION,
    PERM_VIEW_FORECAST,
    PERM_VIEW_QUOTE,
)
from src.web.api._authz import require_capability, require_perm  # noqa: E402
from src.web.api import admin_free_tier  # noqa: E402
from src.web.api import capabilities as capabilities_api  # noqa: E402
from src.web.api import caliber_compare  # noqa: E402
from src.web.api import decisions  # noqa: E402
# 纯读行情口(2026-09-07 P1): 用户 JWT 或服务 token 双轨, 供监控/回填/Hub回调。
# 写链路一律保持 protected; 服务 token 进 require_owner 永远 403。
from src.web.api.auth import get_user_or_service  # noqa: E402

data_read = [Depends(get_user_or_service)]
# 行情事实快照质量契约(2026-12-12 P0b): 六类数据集质量回执 + 三层健康; 登录只读,
# 不改 /api/health 的存活探针语义。
from src.web.api import market_facts as market_facts_api  # noqa: E402

app.include_router(
    market_facts_api.router,
    prefix="/api/market-facts",
    tags=["market-facts"],
)
# 市场主线识别(2026-08-24, v0.3.0): Top20 主线 + 成分股; 60s 进程内缓存; 需登录
app.include_router(
    market_mainline.router,
    prefix="/api/market",
    tags=["market-mainline"],
    dependencies=protected,
)
# 市场情绪日序列(2026-09-23): TQ SCJYVALUE 历史序列 → 情绪周期基线; 需登录
app.include_router(
    sentiment_series.router,
    prefix="/api/market/sentiment",
    tags=["market-sentiment"],
    dependencies=protected,
)
# 盘后复盘三池序列 + 连板晋级树(创新 1, 2026-10-24): market_replay_daily 只读快照。
# 行情类纯读数据(不含用户数据) → data_read 双轨(用户 JWT / 服务 token), 同 /api/quotes。
app.include_router(
    market_replay.router,
    prefix="/api/market/replay",
    tags=["market-replay"],
    dependencies=data_read,
)
# 分指数恐贪(2026-12-04): index_daily 日K → 5维250日分位合成; 纯行情只读 → data_read 双轨。
app.include_router(
    index_fg.router,
    prefix="/api/market/fear-greed",
    tags=["market-fear-greed"],
    dependencies=data_read,
)
app.include_router(
    stocks.router, prefix="/api/stocks", tags=["stocks"], dependencies=protected
)
app.include_router(
    quotes.router, prefix="/api/quotes", tags=["quotes"], dependencies=data_read
)
app.include_router(
    klines.router, prefix="/api/klines", tags=["klines"], dependencies=data_read
)
# T7(2026-09-08): forecast 容器配置下发通道(服务 token / 用户 JWT), 替代直读主库 sqlite
app.include_router(
    service_config.router, prefix="/api/service", tags=["service-config"], dependencies=data_read
)
app.include_router(
    insights.router, prefix="/api/insights", tags=["insights"], dependencies=protected
)
# v0.3.0 thsdk L2 综合能力落地:个股快照 + 三大算法输出
app.include_router(
    thsdk_snapshot.router, prefix="/api/thsdk/snapshot", tags=["thsdk-snapshot"], dependencies=protected
)
app.include_router(
    thsdk_alert_router.router, prefix="/api/thsdk/alert", tags=["thsdk-alert"], dependencies=protected
)
# v0.5.6 埋伏雷达: 未来催化日历 + 埋伏榜(手动触发); 需登录
app.include_router(
    catalyst_router.router,
    prefix="/api/catalyst",
    tags=["catalyst"],
    dependencies=protected,
)
# 盘前分析 Agent (2026-10-23): 底稿读取 + 手动触发 + 结构化证据层; 需登录
from src.web.api import premarket as premarket_api

app.include_router(
    premarket_api.router,
    prefix="/api/premarket",
    tags=["premarket"],
    dependencies=protected,
)
app.include_router(
    thsdk_ext_router.router,
    prefix="/api/thsdk/ext",
    tags=["thsdk-ext"],
    dependencies=protected,
)
# v0.3.1 thsdk 高价值待接能力落地: news/corporate_action/dde/hs300/跨市场/wencai-增强
app.include_router(
    thsdk_extended_router.router,
    prefix="/api/thsdk",
    tags=["thsdk-extended"],
    dependencies=protected,
)
app.include_router(
    accounts.router, prefix="/api", tags=["accounts"], dependencies=protected
)
app.include_router(
    agents.router, prefix="/api/agents", tags=["agents"], dependencies=protected
)
app.include_router(
    presets.router, prefix="/api/agents/presets", tags=["presets"], dependencies=protected
)
app.include_router(
    providers.router,
    prefix="/api/providers",
    tags=["providers"],
    dependencies=protected,
)
app.include_router(
    channels.router, prefix="/api/channels", tags=["channels"], dependencies=protected
)
app.include_router(
    subscriptions.router, prefix="/api/subscriptions", tags=["subscriptions"], dependencies=protected
)
app.include_router(
    notifications.router,
    prefix="/api/notifications",
    tags=["notifications"],
    dependencies=protected,
)
app.include_router(
    wechat_bind.router,
    tags=["wechat-bind"],
    dependencies=protected,
)
app.include_router(
    datasources.router,
    prefix="/api/datasources",
    tags=["datasources"],
    dependencies=protected,
)
app.include_router(
    settings.router, prefix="/api/settings", tags=["settings"], dependencies=protected
)
app.include_router(
    jobs_api.router, prefix="/api/jobs", tags=["jobs"], dependencies=protected
)
app.include_router(
    logs.router, prefix="/api/logs", tags=["logs"], dependencies=protected
)
app.include_router(
    history.router, prefix="/api", tags=["history"], dependencies=protected
)
app.include_router(
    context.router, prefix="/api", tags=["context"], dependencies=protected
)
# 权限体系(2026-08-15): BYOK 用户自定义服务商 + 用户模型授权管理
app.include_router(
    my_ai_services.router,
    prefix="/api/my-ai-services",
    tags=["my-ai-services"],
    dependencies=protected,
)
app.include_router(
    users.router,
    prefix="/api/users",
    tags=["users"],
    dependencies=protected,
)
app.include_router(
    llm_usage.router,
    prefix="/api",
    tags=["llm-usage"],
    dependencies=protected,
)
app.include_router(
    profile.router,
    prefix="/api/profile",
    tags=["profile"],
    dependencies=protected,
)
# 历史无归属全局经验参考 / system 桶独立对账(2026-11-13)。三路隔离:
# 本路由没有任何个人口径, 也不接受 user_id/symbol 参数。
app.include_router(
    learning_reference.router,
    prefix="/api/learning/reference",
    tags=["learning-reference"],
    dependencies=protected,
)
app.include_router(
    export_data.router,
    prefix="/api",
    tags=["export"],
    dependencies=protected,
)
# GDPR 用户数据导出/删除(P3, 2026-09-18): /api/user/data/*
app.include_router(
    user_data.router,
    prefix="/api/user",
    tags=["user-data"],
    dependencies=protected,
)
app.include_router(
    audit.router,
    prefix="/api/audit",
    tags=["audit"],
    dependencies=protected,
)
app.include_router(
    news.router, prefix="/api/news", tags=["news"], dependencies=protected
)
app.include_router(
    suggestions.router,
    prefix="/api/suggestions",
    tags=["suggestions"],
    dependencies=protected,
)
app.include_router(
    templates.router,
    prefix="/api/templates",
    tags=["templates"],
    dependencies=protected,
)
app.include_router(
    feedback.router,
    prefix="/api/feedback",
    tags=["feedback"],
    dependencies=protected,
)

app.include_router(
    discovery.router,
    prefix="/api/discovery",
    tags=["discovery"],
    dependencies=protected,
)
app.include_router(
    price_alerts.router,
    prefix="/api/price-alerts",
    tags=["price-alerts"],
    dependencies=protected,
)
app.include_router(
    recommendations.router,
    prefix="/api/recommendations",
    tags=["recommendations"],
    dependencies=protected,
)
app.include_router(
    dashboard.router,
    prefix="/api/dashboard",
    tags=["dashboard"],
    dependencies=protected,
)
app.include_router(
    factors.router,
    prefix="/api/factors",
    tags=["factors"],
    dependencies=protected,
)
app.include_router(
    forecast.router,
    prefix="/api",
    tags=["forecast"],
    dependencies=protected,
)
app.include_router(
    paper_trading.router,
    prefix="/api/paper-trading",
    tags=["paper-trading"],
    dependencies=protected,
)
# 会话管理端点(2026-10-22: 重命名/置顶/搜索/删单条消息/会话轨迹)。
# 会话管理（改名/置顶/删单条消息/会话轨迹/搜索）。搜索走独立路径
# `/conversations/search`，不与 chat.py 的 GET /conversations 同路径 —— 同路径靠注册顺序
# 决定 winner，实测 openapi 与实际路由会对不上，坑太深。
app.include_router(
    chat_admin.router,
    prefix="/api/chat",
    tags=["chat-admin"],
    dependencies=protected,
)
app.include_router(
    chat.router,
    prefix="/api/chat",
    tags=["chat"],
    dependencies=protected,
)
# 对话助手附件上传/解析(2026-08-14): 图片 OCR / Excel / PDF / txt,md
app.include_router(
    chat_upload.router,
    prefix="/api/chat",
    tags=["chat-upload"],
    dependencies=protected,
)
app.include_router(
    reports.router,
    prefix="/api/reports",
    tags=["reports"],
    dependencies=protected,
)
app.include_router(
    strategies.router,
    prefix="/api/strategies",
    tags=["strategies"],
    dependencies=protected,
)
app.include_router(
    calendar.router,
    prefix="/api/calendar",
    tags=["calendar"],
    dependencies=protected,
)
app.include_router(
    market_data.router,
    prefix="/api/market-data",
    tags=["market-data"],
    dependencies=protected,
)
app.include_router(
    tdx.router,
    prefix="/api/tdx",
    tags=["tdx"],
    dependencies=protected,
)
app.include_router(
    shadow.router,
    prefix="/api/shadow",
    tags=["shadow"],
    dependencies=protected,
)
# P3a 个人行为实验室（交割单授权 → 行为画像 → 反事实 → 证据化提醒）。
# 权限档跟影子账户一致（manage_shadow），并单独出现在管理区前缀表里，
# 所以来自 /api/shadow 的旧路径与新路径判定口径相同，不存在「新入口漏判」。
# P4b(2026-12-13): 个人复盘纳入能力分层。`review.behavior_lab` 目录口径为 Pro，
# 但当前**兼容存量**（legacy_free，所有登录账号可用）；只有 owner 在
# PUT /api/admin/capabilities 显式收紧后才对 member 403。
app.include_router(
    behavior_lab.router,
    prefix="/api/behavior-lab",
    tags=["behavior-lab"],
    dependencies=protected + [Depends(require_capability("review.behavior_lab"))],
)
# P3b 决策时光机（历史逐日回放：行情/资金/事件/信号/计划/AI/持仓同帧，严格隐藏未来）。
# 纯读；个人层（计划/持仓/观察池/交割单/个人假设）按 JWT 主体隔离。
app.include_router(
    time_machine.router,
    prefix="/api/time-machine",
    tags=["time-machine"],
    dependencies=protected,
)
app.include_router(
    ths.router,
    prefix="/api/ths",
    tags=["ths"],
    dependencies=protected,
)
# 内盘外盘口诀 + 主力意图(分时卡片轻接口, 2026-08-13)
app.include_router(
    darkflow.router,
    prefix="/api/dark-flow",
    tags=["dark-flow"],
    dependencies=protected,
)
# 数智决策三指标(GS策略+暗盘资金+AI机构活跃度) + L2主力净流入(盘中实时, 2026-08-30)
app.include_router(
    decision_pioneer.router,
    prefix="/api/decision-pioneer",
    tags=["decision-pioneer"],
    # 数智决策三指标(机构活跃度 + GS + L2主力净流入 TQ 口径): pro 专属
    dependencies=protected + [Depends(require_perm(PERM_VIEW_FORECAST))],
)
# 决策先锋辅助指标(P3 补差, 2026-10-10): 趋势操盘线 / 牛熊线 / 分时突破。
# 同属数智决策档(pro, view_forecast)。信号是证据不是建议; 缺数据显式降级, 不编造。
app.include_router(
    pioneer_indicators.router,
    prefix="/api/indicators",
    tags=["pioneer-indicators"],
    dependencies=protected + [Depends(require_perm(PERM_VIEW_FORECAST))],
)
# 主力资金战报(规格 §4.4, 2026-10-10): 当日主力动向汇总(TOP/BOTTOM + 行业分布 + 净额变化 +
# 拆单/对倒计数)。同属数智决策档(pro, view_forecast); 缺源显式降级, 不编造。
app.include_router(
    war_report.router,
    prefix="/api/war-report",
    tags=["war-report"],
    dependencies=protected + [Depends(require_perm(PERM_VIEW_FORECAST))],
)
# 口径对照(2026-09-18): 明盘 L2 / 暗盘逐笔 / 东财四档 三口径并排, 消歧不合并。
# 三个源都属于 pro 档数据 → 同样按 view_forecast 收口。
app.include_router(
    caliber_compare.router,
    prefix="/api/caliber-compare",
    tags=["caliber-compare"],
    dependencies=protected + [Depends(require_perm(PERM_VIEW_FORECAST))],
)
# 决策日志(B6, 2026-09-18): "信号→结果"的账。**只读**;
# 命中率在样本不足时如实返回 insufficient, 由页面显示"样本不足" —— 不拿小样本算百分比。
app.include_router(
    decisions.router,
    prefix="/api/decisions",
    tags=["decisions"],
    dependencies=protected,
)
# 免费档管理(2026-09-18): owner 运行时调整 member 能试用什么/日限/skill 档位,
# 30s 热生效, 不用发版。判定口径与 API/skill/聊天工具同源。
app.include_router(
    admin_free_tier.router,
    prefix="/api",
    tags=["admin-free-tier"],
    dependencies=protected,
)
# 商业漏斗与成本(P4a, 2026-12-13):
# ① /api/telemetry/* 匿名遥测 —— 落地页首访也要能归因, 故不加 protected;
#    只接受受控事件词表, 登录态由服务端解析, 不信任客户端自称账号。
# ② /api/admin/commercial/* owner-only —— 端点内 require_owner + 中间件
#    /api/admin → manage_settings 双保险。
from src.web.api import commercial as commercial_api

app.include_router(commercial_api.router, prefix="/api", tags=["commercial-telemetry"])
app.include_router(
    commercial_api.admin_router,
    prefix="/api",
    tags=["commercial-admin"],
    dependencies=protected,
)
# 能力分层(P4b, 2026-12-13): /api/capabilities 登录可读；/api/admin/capabilities
# owner 读写（中间件 /api/admin → manage_settings + 端点 require_owner 双保险）。
app.include_router(
    capabilities_api.router,
    prefix="/api",
    tags=["capabilities"],
    dependencies=protected,
)
# 决策合成(2026-09-08 方向2): 三信号 → 动手/看看/别碰 + 一行理由
app.include_router(
    decision.router,
    prefix="/api/decision",
    tags=["decision"],
    dependencies=protected,
)
# 数智决策选股池(三指标共振扫描, 盘中实时, 2026-08-30)
app.include_router(
    stock_pool.router,
    prefix="/api/stock-pool",
    tags=["stock-pool"],
    dependencies=protected,
)
# 可转债-正股联动套利雷达(I-4, 2026-10-18): 折溢价/双低/强赎距离 + 四类场景
app.include_router(
    cb_radar.router,
    prefix="/api/cb-radar",
    tags=["cb-radar"],
    dependencies=protected,
)

# AI 数智参谋(Copilot, 2026-10-18): 确定性判定引擎 + 证据聚合 + 一级页指令池
app.include_router(
    copilot.router,
    prefix="/api",
    tags=["copilot"],
    dependencies=protected,
)

# 工作台写入型接口(2026-10-25): 模型选择等按用户落库的能力。与只读 copilot 分开。
app.include_router(
    copilot_workbench.router,
    prefix="/api",
    tags=["copilot-workbench"],
    dependencies=protected,
)
# 参谋任务异步化(P0-0.2, 2026-10-25): 提交即返 run_id + SSE 事件 + 取消。
# 与上面的 copilot 分开成独立模块: 那边是只读视图, 这里是写入型运行时。
app.include_router(
    copilot_jobs.router,
    prefix="/api",
    tags=["copilot-jobs"],
    dependencies=protected,
)
# 三指标共振(2026-09-11 数智决策升级): 全市场盘后扫描结果 + 活跃度序列
app.include_router(
    resonance.router,
    prefix="/api/resonance",
    tags=["resonance"],
    # 数智决策三指标(机构活跃度/GS/主力净流入)扫描与明细: pro 专属(默认不在免费档)
    dependencies=protected + [Depends(require_perm(PERM_VIEW_FORECAST))],
)
# 国家队 ETF 看板(2026-11-05): 20 只重点宽基 ETF 分钟成交额 + 市场级净申购(SC8)
app.include_router(
    etf_watch.router,
    prefix="/api/etf-watch",
    tags=["etf-watch"],
    dependencies=protected,
)
# 题材情绪分(2026-09-12, 老板口径): 榜单/20日矩阵/详情, 收盘确认口径
app.include_router(
    theme_mood.router,
    prefix="/api/theme-mood",
    tags=["theme-mood"],
    dependencies=protected,
)
# 板块数据(阶段2.1/2.2, 2026-08-20): 板块/概念列表 + 详情 + 成分股 + 轮动
app.include_router(
    boards.router,
    prefix="/api/boards",
    tags=["boards"],
    dependencies=protected,
)
# 主力意图双源对比(阶段1.1, 2026-08-20): 腾讯逐笔 vs thsdk L2
app.include_router(
    main_flow.router,
    prefix="/api/main-flow",
    tags=["main-flow"],
    dependencies=protected,
)
# 封单成色检测(批次A, 2026-09-06): 涨停封单撤单率/成色指标, 采样任务盘中 60s
app.include_router(
    seal_quality.router,
    prefix="/api/seal-quality",
    tags=["seal-quality"],
    dependencies=protected,
)
# 首封时间×封成比 强度因子(2026-10-11 胜率创新 P0-1, 影子运行): 只读标签 + 手动打标
from src.web.api import limit_strength as limit_strength_router  # noqa: E402

app.include_router(
    limit_strength_router.router,
    prefix="/api/limit-strength",
    tags=["limit-strength"],
    dependencies=protected,
)
# AI 看图形态 影子证据层(2026-10-14 胜率创新 · 主线一并行, 影子运行): 只读对照 + 手动识别
from src.web.api import ai_pattern as ai_pattern_router  # noqa: E402

app.include_router(
    ai_pattern_router.router,
    prefix="/api/ai-pattern",
    tags=["ai-pattern"],
    dependencies=protected,
)
# 妖股池/股性雷达(批次B, 2026-09-06): 六维妖股评分, 题材轮动先锋名单
app.include_router(
    demon_pool.router,
    prefix="/api/demon-pool",
    tags=["demon-pool"],
    dependencies=protected,
)
# 数据落库面查询(批次3 查询侧收口, 2026-09-10): 四表只读 + 新鲜度/缓存命中率面板
app.include_router(
    market_archive.router,
    prefix="/api/archive",
    tags=["market-archive"],
    dependencies=protected,
)
# 信号→复盘闭环(批次D, 2026-09-06): 命中率统计+对账触发
app.include_router(
    signals_review.router,
    prefix="/api/signals",
    tags=["signals-review"],
    dependencies=protected,
)
# 竞价异动池(阶段1.2, 2026-08-20): 异动池 + 历史 + 同步
# (模块名用 auction_pool, 规避 src/web/api/auction.py 竞价快照占用)
app.include_router(
    auction_pool.router,
    prefix="/api/auction",
    tags=["auction-pool"],
    # 集合竞价池(9:25 竞价数据/异动池): pro 专属
    dependencies=protected + [Depends(require_perm(PERM_VIEW_AUCTION))],
)
# 异动接近度监控(任务 C, 2026-08-24): 交易所异常波动规则 60s 扫描
app.include_router(
    abnormal_moves.router,
    prefix="/api/abnormal-moves",
    tags=["abnormal-moves"],
    dependencies=protected,
)
# 高开分档实证(v0.5.80 A7): 开盘买入→当日/次日收益按高开档位统计, 给盘前榜单贴徽标用
app.include_router(
    gap_study.router,
    prefix="/api/gap-study",
    tags=["gap-study"],
    dependencies=protected,
)
# 情绪周期 6 阶段(2026-08-24, 任务 A): 当前阶段 + 30 天序列 + 分布
# prefix /api/market 与现有 market.router(indices)共存, market_phase 用 /phase 子路径
app.include_router(
    market_phase.router,
    prefix="/api/market",
    tags=["market-phase"],
    dependencies=protected,
)
# I-3 委托行为画像(2026-10-18): 撤单率 60 日基线 + 动态 z 坐标系。
# prefix 复用 /api/market, 端点 /cancel-profile/{symbol}(与 market_phase 的 /phase 共存)
app.include_router(
    cancel_profile.router,
    prefix="/api/market",
    tags=["market-cancel-profile"],
    dependencies=protected,
)
# I-8 分价博弈矩阵(2026-10-18): 逐档多空力量 + 托举/抛压/拆单三形态, 读库优先。
# prefix 复用 /api/market, 端点 /price-distribution/{symbol}(含 /history、/archive 子路径)
app.include_router(
    price_distribution.router,
    prefix="/api/market",
    tags=["market-price-distribution"],
    dependencies=protected,
)
# 四档资金结构日序列(2026-10-24): exday_daily 消费 MVP。口径 tdx_exday4(按单笔成交金额
# 分档, 与逐笔/东财四档不可换算); 表 2026-10-23 起累积, 缺日期不补 0, 单日不画趋势。
app.include_router(
    fund_structure.router,
    prefix="/api/market",
    tags=["market-fund-structure"],
    dependencies=protected,
)
# 国家队动向(2026-11-18): 汇金/证金/外汇局三平台的十大股东持仓 + 环比变动。
# 季报口径, 只含进入前十大的持仓, 不含宽基 ETF(见 src/core/national_team.py docstring)。
from src.web.api import national_team as national_team_router  # noqa: E402

app.include_router(
    national_team_router.router,
    prefix="/api/national-team",
    tags=["national-team"],
    dependencies=protected + [Depends(require_perm(PERM_VIEW_QUOTE))],
)
# 全市场三榜扫描(2026-09-01, §6.1): 读快照 + 手动触发
app.include_router(
    market_scan.router,
    prefix="/api/market-scan",
    tags=["market-scan"],
    dependencies=protected,
)
# TQ 条件选股信号(2026-09-25): 每交易日全市场扫 108 个条件选股公式的"当日触发家数"。
# 数据源=通达信客户端 TQ 网关(免费/无限频), 免费源没有"某技术条件当日多少只触发"的口径。
# 诚实性: complete=False 表示分片失败, hit_count 不是全市场家数, 前端必须标注。
from src.web.api import formula_signals as formula_signals_router  # noqa: E402

app.include_router(
    formula_signals_router.router,
    prefix="/api/formula-signals",
    tags=["formula-signals"],
    dependencies=protected,
)

# ---- L2 轻接口(2026-08-20): OB 失衡条/竞价快照/问小达 容错注册 ----
# 三个模块由并行子任务创建; 模块未就绪(尚未创建)或依赖缺失时 import 抛 ImportError,
# 被 try/except 吸收后跳过注册 → 启动/import 永不因这三个路由而崩。
try:
    from src.web.api import orderbook

    app.include_router(
        orderbook.router,
        prefix="/api/orderbook-ob",
        tags=["orderbook-ob"],
        dependencies=protected,
    )
except ImportError:
    pass

try:
    from src.web.api import auction

    app.include_router(
        auction.router,
        prefix="/api/auction-snapshot",
        tags=["auction-snapshot"],
        # 竞价快照(9:25 撮合价/撤单率): pro 专属
        dependencies=protected + [Depends(require_perm(PERM_VIEW_AUCTION))],
    )
except ImportError:
    pass

try:
    from src.web.api import wencai

    app.include_router(
        wencai.router,
        prefix="/api/wencai",
        tags=["wencai"],
        dependencies=protected,
    )
except ImportError:
    pass

# Skill Gateway(2026-09-15): 对外开放 skill 的 Key 鉴权 + 限流 + 计量
# **不挂 protected** —— 外部开发者用 X-API-Key, 无系统 JWT
try:
    from src.web.api import skills_gateway

    app.include_router(
        skills_gateway.router,
        prefix="/api",
        tags=["skill-gateway"],
    )
except ImportError:
    pass

# 智能体一键安装(2026-09-16): install.sh 脚本 + 用户 skill 配置 JSON
# install.sh 公开可访问(key 由 bash 参数传入); /skills/config 内部走 JWT
try:
    from src.web.api import skill_install

    app.include_router(
        skill_install.router,
        prefix="/api",
        tags=["skill-install"],
    )
except ImportError:
    pass

# API Key 管理控制台(2026-09-16): 登录用户自助 list/create/reset/delete/usage
# **必须挂在 skills_gateway 之后** —— 同路径 POST /api/keys 仍由
# skills_gateway.register_key 优先匹配(guest 领取 + JWT 绑定, 向后兼容);
# 本模块提供 GET 列表 / reset / 软删 / 用量等管理端点。
try:
    from src.web.api import api_keys

    app.include_router(
        api_keys.router,
        prefix="/api/keys",
        tags=["api-keys"],
    )
except ImportError:
    pass

# Pro 付费(2026-09-16 任务3.1/3.3): 申请审核 + 到期降级查询
# admin 接口内部用 require_owner; 用户侧用 get_current_user
try:
    from src.web.api import pro_billing

    app.include_router(
        pro_billing.router,
        prefix="/api",
        tags=["pro-billing"],
    )
except ImportError:
    pass

# P0(2026-09-18): 密钥轮换管理(owner only)
try:
    from src.web.api import admin_secrets

    app.include_router(
        admin_secrets.router,
        prefix="/api/admin",
        tags=["admin-secrets"],
    )
except ImportError:
    pass


# 邀请码注册(2026-09-19 内部使用模式): 准入控制台, owner only
try:
    from src.web.api import invite_codes as invite_codes_api

    app.include_router(
        invite_codes_api.router,
        prefix="/api/admin",
        tags=["admin-invite-codes"],
    )
except ImportError:
    pass


@app.get("/api/version")
async def version():
    """获取应用版本号（公开接口）"""
    return {"version": get_app_version()}

# 2026-08-17 v0.2.65: 深度健康检查 + Prometheus 指标(挂 /api 前缀, 跟其他路由一致)
app.include_router(health_router.router, prefix="/api")
from src.web.api import system_status as system_status_router
app.include_router(system_status_router.router, prefix="/api/health", tags=["system-status"])
