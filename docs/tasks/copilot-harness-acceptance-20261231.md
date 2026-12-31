# 数智参谋第二阶段可靠性验收

基线为 `xiaoze-hub/sida-pro@28051b1e07c1b02a6d90edec9052b2f5fc4c4dd3`，版本为 `0.11.88`。以下路径均从该仓库根目录起算。

- 取数与核验覆盖 `src/harness/pipeline.py`、`src/harness/pipeline_market.py`、`src/harness/answer_checks.py`、`src/core/number_audit.py`、`src/web/api/chat.py` 和 `src/web/api/copilot_message_save.py`。
- 并行诊断覆盖 `src/web/api/copilot_workbench.py`、`src/web/api/copilot_jobs.py`、`src/core/delegate.py`、`src/core/fact_pack.py`、`src/core/copilot_runtime.py`、`src/web/migrations.py`、`frontend/src/pages/AiCopilot.tsx` 和 `frontend/src/pages/copilot/ParallelDiagnosis.tsx`。
- 已在临时 SQLite 数据库上验证应用逻辑，行情和模型使用离线替身。浏览器使用本地接口样本。未覆盖真实 PostgreSQL 多进程竞争、生产重启、真实模型流和实时行情。

## 离线复测

在已安装依赖的开发环境中，从仓库根目录执行。

```sh
python -m pytest -q -m "not network" tests/test_harness_reliability.py tests/test_market_pipeline.py tests/test_number_audit_scope.py tests/test_chat_stream.py tests/test_copilot_parallel_recovery.py tests/test_fact_pack.py
python scripts/check_migrations.py
pnpm --dir frontend exec vitest run tests/pages/parallel-diagnosis.test.tsx tests/components/copilot-stream-incomplete.test.tsx src/components/copilot/__tests__/answer-card-evidence.test.tsx
```

双股诊断样本使用“全景诊断 600111 和 002050”，再调换代码顺序。两次都应先取得同样的核心维度，每只股票获 7 次调用额度。未调度的维度保留原因。让某项核心工具无数据时，应说明无法横向比较。将甲股的负涨跌幅写成正数，或用乙股收盘价替换甲股的收盘价，均应显示未核实。重新载入历史会话后核对取数摘要、直接匹配的数字和未核实提示。

## 在隔离预发布环境补验

1. 从迁移 281 的 PostgreSQL 测试库按既有流程升级，确认迁移 282 为 `copilot_runs` 增加可空的 `parallel_state` 和 `parallel_revision`。重复执行检查幂等。旧记录能查看，缺失原始快照的旧轮次不可原地重试。
2. 用同一测试账号向两个服务进程并发提交同一个 `POST /api/copilot/parallel` 请求，复用提交标识和相同问题。应只有一个父任务和一组子任务，不能重复计费。再用另一账号核对隔离。
3. 令一项成功、一项超时，确认父状态为 `partial`。短暂阻断进度读取，点击恢复查看仅应查询原任务。并发发送两次相同版本的 `POST /api/copilot/parallel/{run_id}/retry`，确认成功项的会话和轨迹不变，失败项只新增一次尝试。全部失败时父状态应为 `failed`。
4. 记录各子任务的快照标识与行情取数时间。在一个子项完成后中断执行进程，待心跳回收后手动重试未完成项。重试沿用已持久化的行情快照。缺失、过期或损坏的行情须新建诊断。冻结时间只表示共享行情包的建立时间，其他工具仍按各自的数据源取数，各维度的数据日期应独立核对。
5. 用已配置的模型验证完成标志与工具调用。首段返回后断开上游，页面应保留片段、标注中断、恢复未被继续编辑的输入和附件，不应出现完成事件或完整助手消息。草稿仅保存在当前页面。正常结束后，核对会话中只有一条对应的助手回复。

验收记录只保留脱敏状态、计数、时间与版本，避免把账号、密钥、完整问题或原始行情写入仓库。
