#!/usr/bin/env bash
# ============================================================
# 预测引擎(8010) 部署脚本 —— **裸 venv 进程 + systemd**(非容器)
#
# 形态定稿(2026-10-10): 预测引擎历来**不是容器化部署** ——
#   docker-compose.yml 里的 `forecast:8010` 服务只是早期规划描述, ACR/ghcr 上
#   从未发布过 `*-forecast` 镜像(生产实测 `docker manifest inspect` 不存在该仓库)。
#   生产真实形态 = 主机 venv 里 `python3 forecast_server.py`, 由 systemd 单元
#   `sida-forecast.service` 常驻 + 开机自启; 历史库 `~/.sida_forecast.db`。
#   详见 deploy/FORECAST_ENGINE_DEPLOY.md。
#
# 为什么要绑 0.0.0.0: 主服务(sida)在容器里, 它经 `_detect_engine_url()` 从
#   容器默认网关推出引擎地址(如 http://172.19.0.1:8010, 即宿主机在 compose 网络上的
#   IP)。裸进程若只听 127.0.0.1, 容器侧连接必然被拒。故 FORECAST_HOST 默认 0.0.0.0
#   (与 `-p 8000:8000` 同口径; 生产主机 ufw inactive, 与主服务暴露面一致)。
#
# 幂等: 重复执行 = 同步代码 → 复用/建 venv → 装依赖 → 装 unit → 拉起 → 健康检查。
#
# 用法(在目标主机上以 root 运行):
#   sudo bash deploy/deploy_forecast_engine.sh
# 主要可覆盖变量:
#   FORECAST_SOURCE_DIR    仓库根(含 forecast_server.py / forecast_lib/), 默认本脚本上级
#   FORECAST_INSTALL_DIR   安装目录, 默认 /opt/sida-forecast
#   FORECAST_VENV_DIR      venv 目录, 默认 $FORECAST_INSTALL_DIR/venv
#   FORECAST_MAIN_API_URL  主服务地址, 默认 http://127.0.0.1:8000(容器 8000 已发布到宿主机)
#   FORECAST_HOST          引擎绑定地址, 默认 0.0.0.0(容器可达所必需, 见上)
#   FORECAST_DB_PATH       历史库路径, 默认 $HOME/.sida_forecast.db
#   FORECAST_SKIP_DEPS=1   跳过依赖安装
#   FORECAST_DEPLOY_STUB=1 干跑(不建 venv/不装 unit/不拉起, 供 stub 测试)
# ============================================================
set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SOURCE_DIR="${FORECAST_SOURCE_DIR:-$(cd "$SCRIPT_DIR/.." && pwd)}"
INSTALL_DIR="${FORECAST_INSTALL_DIR:-/opt/sida-forecast}"
VENV_DIR="${FORECAST_VENV_DIR:-$INSTALL_DIR/venv}"
ENV_FILE="${FORECAST_ENV_FILE:-$INSTALL_DIR/forecast.env}"
UNIT_DIR="${FORECAST_SYSTEMD_DIR:-/etc/systemd/system}"
UNIT_NAME="${FORECAST_UNIT_NAME:-sida-forecast.service}"
SERVICE="${UNIT_NAME%.service}"
PYTHON="${FORECAST_PYTHON:-python3}"
MAIN_API_URL="${FORECAST_MAIN_API_URL:-http://127.0.0.1:8000}"
BIND_HOST="${FORECAST_HOST:-0.0.0.0}"
DB_PATH="${FORECAST_DB_PATH:-$HOME/.sida_forecast.db}"
PIP_MIRROR="${FORECAST_PIP_MIRROR:-https://pypi.tuna.tsinghua.edu.cn/simple}"
LOG_FILE="${FORECAST_LOG_FILE:-/var/log/sida-forecast.log}"
SYSTEMCTL="${SYSTEMCTL:-systemctl}"
PORT="${FORECAST_PORT:-8010}"
STUB="${FORECAST_DEPLOY_STUB:-0}"
SKIP_DEPS="${FORECAST_SKIP_DEPS:-0}"
# Kronos 主模型(2026-10-21 补): 源码随仓库 vendored 在 kronos_src/, 权重走 HF Hub。
#   引擎以 `~/Kronos` 为源码根(forecast_lib/forecast_models.py: KRONOS_ROOT), import 名 `model`。
#   旧脚本完全不装 Kronos → 生产 kronos_ready=false, 预测主模型静默缺席。这里做成幂等安装。
KRONOS_SRC_DIR="${FORECAST_KRONOS_SRC:-$SOURCE_DIR/kronos_src}"
KRONOS_HOME="${FORECAST_KRONOS_HOME:-/root/Kronos}"
KRONOS_HF_REPOS="${FORECAST_KRONOS_HF_REPOS:-NeoQuasar/Kronos-small NeoQuasar/Kronos-Tokenizer-base}"
SKIP_KRONOS="${FORECAST_SKIP_KRONOS:-0}"

log() { echo "[forecast-deploy] $*"; }

# ── ① 源码就位(幂等 + 变更检测) ──────────────────────────────
if [ ! -f "$SOURCE_DIR/forecast_server.py" ] || [ ! -d "$SOURCE_DIR/forecast_lib" ]; then
  echo "[forecast-deploy] ❌ 源码缺失: $SOURCE_DIR 需含 forecast_server.py + forecast_lib/" >&2
  exit 1
fi

# 变更指纹 = 决定引擎行为的文件内容(服务端代码 + Kronos 源码 + 依赖清单)。
# 未变更的发布**不重启引擎**: 重启要重载 Kronos(实测 1-2 分钟), 期间预测接口不可用。
FINGERPRINT_FILE="$INSTALL_DIR/.forecast_src_sha256"
BACKUP_DIR="$INSTALL_DIR/.forecast_prev"
SOURCE_SHA="$(
  {
    sha256sum "$SOURCE_DIR/forecast_server.py"
    find "$SOURCE_DIR/forecast_lib" -maxdepth 1 -name '*.py' -print0 | sort -z | xargs -0 sha256sum
    [ -f "$SOURCE_DIR/forecast_requirements.txt" ] && sha256sum "$SOURCE_DIR/forecast_requirements.txt"
    if [ -d "$KRONOS_SRC_DIR/model" ]; then
      find "$KRONOS_SRC_DIR/model" -maxdepth 1 -name '*.py' -print0 | sort -z | xargs -0 sha256sum
    fi
  } 2>/dev/null | sed "s#$SOURCE_DIR/##" | sha256sum | awk '{print $1}'
)"
INSTALLED_SHA="$(cat "$FINGERPRINT_FILE" 2>/dev/null || true)"
CODE_SAME=0
if [ -n "$INSTALLED_SHA" ] && [ "$INSTALLED_SHA" = "$SOURCE_SHA" ] && [ -f "$INSTALL_DIR/forecast_server.py" ] && [ -d "$INSTALL_DIR/forecast_lib" ]; then
  CODE_SAME=1
fi
[ "${FORECAST_FORCE_DEPLOY:-0}" = "1" ] && CODE_SAME=0

mkdir -p "$INSTALL_DIR"
if [ "$CODE_SAME" = "1" ]; then
  log "源码指纹未变($SOURCE_SHA) → 跳过代码同步/依赖安装"
else
  if [ -f "$INSTALL_DIR/forecast_server.py" ] && [ -d "$INSTALL_DIR/forecast_lib" ]; then
    rm -rf "$BACKUP_DIR"
    mkdir -p "$BACKUP_DIR"
    cp -f "$INSTALL_DIR/forecast_server.py" "$BACKUP_DIR/" 2>/dev/null || true
    cp -r "$INSTALL_DIR/forecast_lib" "$BACKUP_DIR/" 2>/dev/null || true
    log "已备份上一版代码 → $BACKUP_DIR(本次就绪失败时自动回滚)"
  fi
  cp -f "$SOURCE_DIR/forecast_server.py" "$INSTALL_DIR/forecast_server.py"
  rm -rf "$INSTALL_DIR/forecast_lib"
  mkdir -p "$INSTALL_DIR/forecast_lib"
  cp -f "$SOURCE_DIR"/forecast_lib/*.py "$INSTALL_DIR/forecast_lib/"
  log "代码已同步 → $INSTALL_DIR (forecast_server.py + forecast_lib/)"
fi

if [ "$STUB" != "1" ]; then
  # ── ② venv(没有就建; 建完仍无 pip 则 ensurepip 兜底) ──────
  if [ ! -x "$VENV_DIR/bin/python3" ]; then
    log "创建 venv: $VENV_DIR"
    $PYTHON -m venv "$VENV_DIR" 2>&1 | tail -2
  fi
  if [ ! -x "$VENV_DIR/bin/pip" ]; then
    log "venv 缺 pip, 尝试 ensurepip"
    "$VENV_DIR/bin/python3" -m ensurepip --upgrade 2>&1 | tail -2 || true
  fi
  if [ ! -x "$VENV_DIR/bin/pip" ]; then
    echo "[forecast-deploy] ❌ venv 无 pip(缺 python3-venv?); 请先 apt-get install -y python3-venv" >&2
    exit 1
  fi

  # ── ③ 依赖(懒加载: torch 等缺失时引擎降级, 核心端点仍可用) ──
  if [ "$SKIP_DEPS" != "1" ] && [ "$CODE_SAME" != "1" ]; then
    "$VENV_DIR/bin/python3" -m pip install -q --upgrade pip -i "$PIP_MIRROR" 2>&1 | tail -1
    REQ="$SOURCE_DIR/forecast_requirements.txt"
    if [ -f "$REQ" ]; then
      log "安装预测引擎依赖(来源 $REQ)"
      "$VENV_DIR/bin/python3" -m pip install -q -i "$PIP_MIRROR" -r "$REQ" 2>&1 | tail -3 \
        || log "⚠️ 依赖安装存在失败项(引擎按懒加载降级, /health 与 /referee/stats 仍可用)"
    else
      log "⚠️ 未找到 forecast_requirements.txt, 跳过依赖安装"
    fi
  fi
fi

# ── ③b Kronos 主模型源码 + 权重(幂等) ──────────────────────
# 为什么必须在这装: forecast_lib/forecast_models.py 用 `~/Kronos` 作源码根、`import model`
#   拿 KronosPredictor。目录不在 → ModuleNotFoundError → kronos_ready=false, 5 票模型里
#   主模型静默缺席(2026-10-21 生产实锤)。源码全量 vendored 在 kronos_src/(只有 ~60KB py),
#   所以源码随脚本走; 权重走 HF Hub(snapshot_download, 幂等命中缓存)。
if [ "$SKIP_KRONOS" = "1" ]; then
  log "FORECAST_SKIP_KRONOS=1, 跳过 Kronos 安装"
elif [ ! -d "$KRONOS_SRC_DIR/model" ]; then
  # 源码目录缺失有两种事实，必须分开说：目标已就绪(沿用现有) ≠ 模型会缺席。
  if [ -d "$KRONOS_HOME/model" ]; then
    log "ℹ️ 无可安装的 Kronos 源码 $KRONOS_SRC_DIR/model, 但目标 $KRONOS_HOME/model 已存在, 跳过安装(沿用现有源码)"
  else
    log "⚠️ Kronos 源码缺失($KRONOS_SRC_DIR/model 与 $KRONOS_HOME/model 都不存在): 引擎将以 kronos_ready=false 运行(5 票模型缺主模型), 需先放置源码再重跑"
  fi
else
  if [ "$STUB" = "1" ]; then
    log "[stub] 安装 Kronos 源码 $KRONOS_SRC_DIR/model → $KRONOS_HOME/model"
    log "[stub] 预下载权重: $KRONOS_HF_REPOS"
    log "[stub] 校验 $VENV_DIR/bin/python3 -c 'import model'"
  else
    mkdir -p "$KRONOS_HOME"
    rm -rf "$KRONOS_HOME/model"
    cp -r "$KRONOS_SRC_DIR/model" "$KRONOS_HOME/model"
    for _f in __init__.py kronos.py module.py; do
      [ -s "$KRONOS_HOME/model/$_f" ] || { echo "[forecast-deploy] ❌ Kronos 源码不完整: 缺 model/$_f" >&2; exit 1; }
    done
    for _f in README.md LICENSE requirements.txt; do
      [ -f "$KRONOS_SRC_DIR/$_f" ] && cp -f "$KRONOS_SRC_DIR/$_f" "$KRONOS_HOME/$_f"
    done
    log "Kronos 源码已就位 → $KRONOS_HOME/model"

    # 权重预下载: 用 venv python 进程内调用, 避开 `huggingface-cli download` 在部分版本的
    #   交互式 prompt(会把 systemd/CI 语境卡死)。失败不阻断部署, 首次推理仍可在线下载。
    HF_HUB_DISABLE_PROGRESS_BARS=1 "$VENV_DIR/bin/python3" - "$KRONOS_HF_REPOS" <<'PYEOF' 2>&1 | tail -4 \
      || log "⚠️ Kronos 权重预下载失败(首次 /predict 会在线上自动下载, /health 仍会如实报 kronos_error)"
import sys
from huggingface_hub import snapshot_download
for repo in sys.argv[1].split():
    print("cached", repo, "->", snapshot_download(repo_id=repo))
PYEOF

    if KRONOS_CHECK_PATH="$KRONOS_HOME" "$VENV_DIR/bin/python3" -c \
        "import sys,os; sys.path.insert(0, os.environ.get('KRONOS_CHECK_PATH','/root/Kronos')); import model; print('[forecast-deploy] import model OK ->', os.path.dirname(model.__file__))"; then
      log "Kronos import 校验通过(运行时 KRONOS_ROOT=~/Kronos 由其自身 sys.path 注入, 见 forecast_models.py)"
    else
      echo "[forecast-deploy] ❌ Kronos 装完仍 import 失败; /health 会显示 kronos_ready=false, 请查上方报错" >&2
    fi
  fi
fi

# ── ④ env 文件(幂等覆盖; 单一来源) ──────────────────────────
# 服务令牌(2026-10-31): 登录接口默认要求验证码, 引擎**没有屏幕** ⇒ 必须走 X-Service-Token。
# 从主服务容器里读同一个值(与 auth.get_service_token 同源), 读不到就大声告警, 不静默留空。
SERVICE_TOKEN="${SIDA_SERVICE_TOKEN:-}"
if [ -z "$SERVICE_TOKEN" ] && [ "$STUB" != "1" ]; then
  SERVICE_TOKEN="$(docker exec sida python -c 'from src.web.api.auth import get_service_token; print(get_service_token())' 2>/dev/null | tr -d '\r\n')"
fi
# 瞬态失败（主服务正在重建/容器名不同/DB 未就绪）不许把已有令牌写成空：下面的 cat > 是无条件覆盖，
# 一写成空就等于把本来能用的部署打成不可用。沿用上一版 env 里的值。
if [ -z "$SERVICE_TOKEN" ] && [ -f "$ENV_FILE" ]; then
  SERVICE_TOKEN="$(sed -n 's/^SIDA_SERVICE_TOKEN=//p' "$ENV_FILE" | head -1)"
  [ -n "$SERVICE_TOKEN" ] && log "本次未取到服务令牌, 沿用 env 里已有值(长度 ${#SERVICE_TOKEN})"
fi
if [ -n "$SERVICE_TOKEN" ]; then
  log "服务令牌已注入 env(长度 ${#SERVICE_TOKEN})"
else
  log "⚠️ 未能取得服务令牌: 登录接口要求验证码时, 引擎的主服务调用会失败(需手工设 SIDA_SERVICE_TOKEN)"
  log "   注意边界: 服务令牌只对 get_user_or_service 挂载的端点有效; 仍走 get_current_user 的端点(如 /api/shadow/profile)需要用户凭据"
fi

mkdir -p "$(dirname "$ENV_FILE")"
ENV_NEW="# 由 deploy/deploy_forecast_engine.sh 生成 —— 重跑脚本会覆盖, 勿手改。
# 引擎经主服务(8000)拿资金流/裁判配置; 历史库落 FORECAST_DB_PATH。
SIDA_MAIN_API_URL=$MAIN_API_URL
FORECAST_HOST=$BIND_HOST
FORECAST_DB_PATH=$DB_PATH
TZ=Asia/Shanghai
PYTHONUNBUFFERED=1
SIDA_SERVICE_TOKEN=$SERVICE_TOKEN"
ENV_SAME=0
[ -f "$ENV_FILE" ] && [ "$(cat "$ENV_FILE")" = "$ENV_NEW" ] && ENV_SAME=1
printf '%s\n' "$ENV_NEW" > "$ENV_FILE"
chmod 600 "$ENV_FILE"
log "env 已写: $ENV_FILE (HOST=$BIND_HOST DB=$DB_PATH; $([ "$ENV_SAME" = 1 ] && echo 内容未变 || echo 已更新))"

# ── ⑤ systemd unit ─────────────────────────────────────────
mkdir -p "$UNIT_DIR"
UNIT_NEW="[Unit]
Description=SIDA A-Share Forecast Engine (Kronos + XGBoost + Chronos-Bolt + TimesFM + LinearReg)
Documentation=file:$INSTALL_DIR/forecast_server.py
After=network-online.target docker.service
Wants=network-online.target

[Service]
Type=simple
User=root
WorkingDirectory=$INSTALL_DIR
EnvironmentFile=$ENV_FILE
ExecStart=$VENV_DIR/bin/python3 $INSTALL_DIR/forecast_server.py
Restart=always
RestartSec=5
# 预测引擎内存占用大(Kronos ~1GB), 给足上限与慢启动时间
MemoryMax=4G
TimeoutStartSec=300
StandardOutput=append:$LOG_FILE
StandardError=append:$LOG_FILE

[Install]
WantedBy=multi-user.target"
UNIT_SAME=0
[ -f "$UNIT_DIR/$UNIT_NAME" ] && [ "$(cat "$UNIT_DIR/$UNIT_NAME")" = "$UNIT_NEW" ] && UNIT_SAME=1
printf '%s\n' "$UNIT_NEW" > "$UNIT_DIR/$UNIT_NAME"
log "unit 已写: $UNIT_DIR/$UNIT_NAME ($([ "$UNIT_SAME" = 1 ] && echo 内容未变 || echo 已更新))"

# ── ⑥ 拉起(未变更且已就绪则不重启) ────────────────────────
probe_health() {
  "$VENV_DIR/bin/python3" -c "import urllib.request;print(urllib.request.urlopen('http://127.0.0.1:$PORT/health', timeout=5).read().decode())" 2>/dev/null || true
}

rollback_previous() {
  if [ -f "$BACKUP_DIR/forecast_server.py" ] && [ -d "$BACKUP_DIR/forecast_lib" ]; then
    log "↩️ 新代码未就绪 → 回滚到上一版($BACKUP_DIR)"
    cp -f "$BACKUP_DIR/forecast_server.py" "$INSTALL_DIR/forecast_server.py"
    rm -rf "$INSTALL_DIR/forecast_lib"
    cp -r "$BACKUP_DIR/forecast_lib" "$INSTALL_DIR/forecast_lib"
    [ -n "$INSTALLED_SHA" ] && printf '%s\n' "$INSTALLED_SHA" > "$FINGERPRINT_FILE"
    $SYSTEMCTL restart "$SERVICE" 2>/dev/null || true
    for _i in $(seq 1 60); do
      if [ -n "$(probe_health)" ]; then
        echo "FORECAST_ROLLBACK=restored(旧版已重新就绪)"
        return 0
      fi
      sleep 5
    done
    echo "FORECAST_ROLLBACK=restore_unhealthy(旧版也未就绪, 需人工)" >&2
    return 1
  fi
  echo "FORECAST_ROLLBACK=none(首次部署, 无上一版代码可回滚)" >&2
  return 1
}

finish_ok() {
  printf '%s\n' "$SOURCE_SHA" > "$FINGERPRINT_FILE"
  echo "$1"
  exit 0
}

if [ "$STUB" = "1" ]; then
  if [ "$CODE_SAME" = "1" ] && [ "$ENV_SAME" = "1" ] && [ "$UNIT_SAME" = "1" ] && [ "${FORECAST_FORCE_DEPLOY:-0}" != "1" ]; then
    log "[stub] 源码/env/unit 均未变更 → 跳过重启"
    finish_ok "FORECAST_DEPLOY_SKIP_UNCHANGED (stub)"
  fi
  log "[stub] $SYSTEMCTL daemon-reload"
  log "[stub] $SYSTEMCTL enable --now $SERVICE"
  log "[stub] $SYSTEMCTL restart $SERVICE"
  log "[stub] 健康检查跳过"
  finish_ok "FORECAST_DEPLOY_OK (stub)"
fi

if ! command -v "$SYSTEMCTL" >/dev/null 2>&1; then
  echo "[forecast-deploy] ❌ 找不到 $SYSTEMCTL(WSL 未开 systemd? 见 deploy/FORECAST_ENGINE_DEPLOY.md 的 nohup 兜底)" >&2
  exit 1
fi
$SYSTEMCTL daemon-reload
$SYSTEMCTL enable --now "$SERVICE" || { echo "[forecast-deploy] ❌ enable/start $SERVICE 失败" >&2; rollback_previous; exit 1; }

# 未变更 + 当前已就绪 ⇒ 不重启(重启会重载 Kronos, 预测接口中断 1-2 分钟)。
if [ "$CODE_SAME" = "1" ] && [ "$ENV_SAME" = "1" ] && [ "$UNIT_SAME" = "1" ] && [ "${FORECAST_FORCE_DEPLOY:-0}" != "1" ]; then
  _cur="$(probe_health)"
  case "$_cur" in
    *'"kronos_ready": true'*|*'"kronos_ready":true'*)
      log "源码/env/unit 均未变更且引擎已就绪 → 跳过重启(不中断预测)"
      finish_ok "FORECAST_DEPLOY_SKIP_UNCHANGED" ;;
  esac
  log "⚠️ 配置未变更但引擎当前不就绪(健康探测为空或 kronos_ready=false) → 仍执行重启修复"
fi

$SYSTEMCTL restart "$SERVICE"

# ── ⑦ 就绪检查(引擎慢启动: Kronos 加载实测 1-2 分钟, 默认窗口 600s) ──
READY_WAIT="${FORECAST_READY_WAIT_S:-600}"
case "$READY_WAIT" in *[!0-9]*|'') READY_WAIT=600 ;; esac
[ "$READY_WAIT" -lt 30 ] && READY_WAIT=600
deadline=$((SECONDS + READY_WAIT))
started=$SECONDS
ok=0
kronos_ready=0
i=0
while [ "$SECONDS" -lt "$deadline" ]; do
  i=$((i + 1))
  _body="$(probe_health)"
  if [ -n "$_body" ]; then
    ok=1
    log "✅ 引擎健康(第 ${i} 次探测, 已等 $((SECONDS - started))s): http://127.0.0.1:$PORT/health → $_body"
    # /health 永不 500(模型缺失只在 body 里报 kronos_ready=false), 所以 HTTP 通 ≠ 主模型在。
    # 主模型缺失必须显式失败, 否则就是 2026-10-21 那种"部署全绿但 Kronos 缺席"的静默降级。
    case "$_body" in
      *'"kronos_ready": true'*|*'"kronos_ready":true'*) kronos_ready=1; break ;;
    esac
    [ $((i % 6)) -eq 0 ] && log "⏳ 引擎已起但 Kronos 未就绪(已等 $((SECONDS - started))s/上限 ${READY_WAIT}s), 继续等模型加载..."
  fi
  sleep 5
done
if [ "$ok" = "1" ] && [ "$kronos_ready" = "1" ]; then
  finish_ok "FORECAST_DEPLOY_OK"
fi
if [ "$ok" = "1" ]; then
  echo "[forecast-deploy] ❌ 引擎 HTTP 通了但 kronos_ready=false(主模型缺席 = 静默降级, 不算部署成功)。" >&2
  echo "    修复: 确认 $KRONOS_HOME/model 存在、权重已下载、依赖 einops/safetensors/huggingface_hub 在 venv 内。" >&2
  echo "    仅想先上其它模型可显式 FORECAST_SKIP_KRONOS=1 重跑(此时 /health 会如实报 kronos_error)。" >&2
  rollback_previous
  exit 1
fi
echo "[forecast-deploy] ❌ 引擎在 ${READY_WAIT}s 内未通过健康探测; 日志尾:" >&2
tail -20 "$LOG_FILE" 2>/dev/null || true
rollback_previous
exit 1
