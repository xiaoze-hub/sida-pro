# 能力分层（P4b）：免费查询 / Pro 持续跟踪·个人复盘·API

> 基线标识：`913af4cd`（v0.11.80 发布提交；P4b 分支 = `feat/sida1212-p4b`，从该提交切出）
> 审计/盘点对象：`/home/ubuntu/sida-fg`（SIDA-Pro）
> 覆盖范围：`src/core/capability_tiers.py`、`src/web/api/capabilities.py`、
> `src/web/api/_authz.py`、`src/web/app.py`（behavior-lab 门禁 / 路由挂载）、
> `src/web/api/pro_billing.py`（`/api/tiers` 能力清单）、`frontend/src/pages/Tiers.tsx`、
> `frontend/src/components/settings/CapabilityTierSection.tsx`、`frontend/packages/api/src/{tiers,capabilities}.ts`、
> `tests/test_capability_tiers.py`。
> **没审**：生产真实支付渠道的合同文本、交易所行情商用授权文件、各模型供应商服务条款正文；
> 这些只列为人工审核项，本文不代替法务结论。

## 1. 结论（一句话）

站内「哪些是免费查询、哪些是 Pro」现在有**唯一一份可执行目录**，判定不复制、全部指回既有
`permissions`（权限点/试用）与 `free_tier`（额度）与 `skills_gateway.OPEN_SKILLS`（API 档位）；
公开页、我的能力、owner 面板都从这份目录取数，**默认不回收任何已有访问、不改价格与开通方式**。

## 2. 分层矩阵

| 分组 | 能力 | 目标档位 | 判定方式 | 免费账号现状 |
|---|---|---|---|---|
| 查询 | 行情与 K 线 / 板块热力图 / 持仓与自选 / 报告中心 / 决策回放 | 免费 | `perm`：`view_quotes`、`view_heatmap`、`edit_portfolio`、`view_reports` | 可用 |
| 持续跟踪 | 价格预警 | Pro | `quota`：`permissions.check_alert_quota` | 可用，条数上限 = `free_tier.member_alert_max`（实时值，**兼容存量**） |
| 个人复盘 | 个人行为实验室 | Pro（目标） | `legacy_free`：当前所有登录账号可用 | 可用（**兼容存量，未收紧**） |
| 决策与资金 | 机会池 / 数智决策三指标 / 暗盘资金 / L2 资金 / 集合竞价池 | Pro | `perm`：既有 `PRO_ONLY_PERMS` | 机会/L2/暗盘走免费档试用（默认 3 次/天）；三指标与竞价池不在免费档 |
| API 接口 | 只读查询接口 / Pro 研究接口 | 免费 / Pro | `api_tier`：`OPEN_SKILLS` 最低档位（free/pro）+ `tier_configs` 日限 | 免费 Key 只能用 `tier_min=free` 的技能 |

补充口径：

- **试用与额度不在这里重算**：`source=trial` 时剩余次数由 `permissions.trial_used / trial_incr`
  给出，与 `enforce_perm` 同一份内存计数（多 worker 各一份，日限 3 的口径未变）。
- **API 与终端分开**：目录只声明「能力档位」，不改变 `surface=api|terminal` 的统计口径（P4a）。
- **Key 不等于人**：未绑定账号的 Key 调用不计入人数（P4a 已定），本模块不涉及。

## 3. 判定来源（`source`）与可排障性

`GET /api/capabilities` 返回每项的 `allowed / source / trial_remaining / legacy_compat`：

| source | 含义 |
|---|---|
| `role` | 当前角色权限点直接命中（pro/owner，或 member 的基础查询权） |
| `trial` / `trial_exhausted` | 免费档试用通道，今日剩余次数；用完即拒绝 |
| `legacy_quota` | 免费账号的既有额度（价格预警条数） |
| `legacy_compat` | 声明 Pro、当前仍长期开放（个人复盘）；页面必须显示「兼容存量」 |
| `override_free` / `override_pro` | owner 显式运行时改档 |
| `api_tier` | 外部 API：Key 档位 ≥ 该技能最低档位 |
| `denied` | 无权限（guest 或商业 Pro 未开通） |

## 4. 运行时改档（owner，显式且留痕）

- `GET /api/admin/capabilities`：全量矩阵 + `gaps`（声明 vs 生效差异）+ 当前覆盖。
- `PUT /api/admin/capabilities`：`{"overrides": {"review.behavior_lab": "pro"}}`。
  - 只允许 `overridable=true` 的能力（`tracking.*` / `review.*`）；
  - 商业权限点（`decision.*`）写进来直接 **400**，不允许把收费能力偷偷下放；
  - 非法能力码、非法档位同样 400，不静默丢弃；
  - 落 `app_settings.capability_tier_config`，30s 内全节点生效，写操作进 `audit_logs`。
- 清空覆盖（`{"overrides": {}}`）= 回到目录声明口径，即**当前线上行为**。

## 5. 真实入口接线

- `review.behavior_lab` 已挂到路由级依赖：`app.include_router(behavior_lab.router, dependencies=protected + [Depends(require_capability("review.behavior_lab"))])`。
  默认 `legacy_free` → member 仍是 200；owner 收紧为 `pro` 后 member 调
  `/api/behavior-lab/consent` 得 403 + `pro_guide`；清空覆盖后恢复 200（`tests/test_capability_tiers.py::test_behavior_lab_gate_follows_override`）。
- `GET /api/tiers` 增加 `capabilities / capability_groups / capabilities_note`，**无任何金额字段**
  （`billing_enabled=false` 口径不变；测试断言 `price_cny/amount_cny/¥/元月/元年` 均不出现）。
- 前端：`/tiers` 新增「能力分层」区（免费/Pro/兼容存量 + 登录后「当前可用 / 试用剩余 / 未开通」）；
  系统设置 → 平台管理 → 「能力分层」owner 面板可看差异、改档、保存。
- 未登录 guest：`/api/capabilities` 401；公开档位页仍可读目录（只列声明档位，不泄露个人状态）。

## 6. 兼容存量权益（验收线）

1. 默认配置下，P4b 上线前后**同一账号的可用能力集合不变**（`override` 默认为空）。
2. `review.behavior_lab` / `tracking.price_alert` 在 `gaps` 里显式标 `legacy_open`，
   页面标「兼容存量」，不假装已收紧。
3. 收费与开通链路零改动：`plan_catalog`、兑换码、人工开通、`PRO_CONTACT_WECHAT` 均未触碰；
   `/api/tiers` 仍无价格字段。
4. 商业权限点不可通过本模块下放为免费；要调整只能改代码目录并走评审。

## 7. 未验项 / 待长期观察

- 生产真实流量下 owner 改档的 30s 生效窗口未做多 worker 实测（沿用 `free_tier` 的同一缓存机制）；
- 个人复盘是否会真正收紧为 Pro，属产品/商业决策，需用户明确批准后再改默认；
- 外部 Skill API 的档位与日限仍以 `tier_configs` 表为准，本模块只读不写；
- 数据再分发与模型授权见 `docs/compliance/data-and-model-licensing.md` 的人工审核清单。
