"""P3a 个人行为实验室（交割单 → 行为画像 → 反事实 → 证据化提醒）。

模块分工：
- :mod:`consent`      自愿授权台账（无授权不导入任何真实交割单）
- :mod:`journal`      导入批次 / 逐笔授权 / 撤销（物理删除）
- :mod:`plans`        事前计划（反事实与「计划外交易」的唯一依据）
- :mod:`environment`  环境分档（前一交易日收盘定档，开盘前可知）
- :mod:`features`     FIFO 配对 + 追高 / 离场 / 防守位 / 计划外 + 环境汇总
- :mod:`counterfactual` 事前规则 / 成本 / 成交限制 / 资金占用
- :mod:`reminders`    证据门禁（样本量 + Wilson 下界）与提醒
- :mod:`lab`          编排与落库
"""

from src.core.behavior_lab.consent import (  # noqa: F401
    CONSENT_TEXT,
    CONSENT_VERSION,
    ConsentRequired,
    LabNotFound,
    active_consent,
    grant_consent,
    require_consent,
    revoke_consent,
    status as consent_status,
)
from src.core.behavior_lab.lab import (  # noqa: F401
    acknowledge_reminder,
    compute,
    latest,
    run,
)

__all__ = [
    "CONSENT_TEXT",
    "CONSENT_VERSION",
    "ConsentRequired",
    "LabNotFound",
    "acknowledge_reminder",
    "active_consent",
    "compute",
    "consent_status",
    "grant_consent",
    "latest",
    "require_consent",
    "revoke_consent",
    "run",
]
