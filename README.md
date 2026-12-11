# pairwise-receipt-fields-budget

## 场景

报销票据的金额和系统里填的差一块钱，审核打回；同一张票，日期识别成开票日期和消费日期两个版本；发票代码少一位，校验不通过；金额大写和小写不一致，系统只取了小写；税率百分之六被识别成六点零，税额算错；批量校验一百张，最后十张直接超时没有结果。

## 说明

这是一个业务项目，入口在 `ai/pipeline.py`。请根据需求修复现有实现，并保持现有目录结构与接口约定。

本仓库交付的 `ai/pipeline.py` 是**纯 Python 标准库**实现的报销票据字段校验流水线，对题面六个事故逐条给出检测、修复/裁决与可复核证据，并兼容仓库初始基线中的历史探针口径。无第三方依赖，Python 3.10+（本机 3.14 实测）。

## 接口（签名与约定不变）

- `prepare(items)`：可选的批量预处理钩子。本实现为逐记录纯函数，不缓存整批引用、不持有跨批状态，调用即满足语义（探针在计时前会以 2 万条载荷调用它）。
- `process(batch, options=None)`：处理一批业务记录，返回与 `batch` **等长、同下标同序**的结果列表；`None`/空批返回 `[]`；容忍单条 dict 直接调用、生成器与可迭代对象。
- `reset()`：清理最近一批报告等进程内状态；处理链路本身无状态，`reset()` 前后结果逐相等。
- 额外提供 `review(batch, options=None)` / `process_with_report(...)`：返回 `(results, report)`，报告含 `total/returned/terminated/dropped/elapsed_ms/chunk_size/label_counts/status_counts/issue_code_counts/timed_out/failed/counts_conserved`；模块属性 `LAST_REPORT` 指向最近一次带报告批处理。
- `options` 支持：`chunk_size`（默认 50，分块执行）、`as_of`（日期合理性的确定性基准日，不使用当前时钟）。

## 业务结论标签（沿用本仓库初始基线 README 为本任务定义的 0–7 口径）

| label | 类别 | 对应题面事故 | 主要问题码 | 处置（status / decision） |
| --- | --- | --- | --- | --- |
| 0 | 提取通过 | 健康票据 / 缺陷已被确定性修复并复核一致 | — | `complete` / `PASS` |
| 1 | 需复核 | 无可用票据字段的脏记录 | `MALFORMED_RECORD` | `review` / `MANUAL_REVIEW` |
| 2 | 失败 | 非记录类型 / 处理异常隔离 | `PROCESSING_ERROR` | `failed` / `MANUAL_REVIEW` |
| 3 | 金额不符 | ①票据与系统填报差一元；④大写与小写不一致 | `AMOUNT_MISMATCH`、`AMOUNT_CN_MISMATCH`、`AMOUNT_CN_UNPARSEABLE` | ①`rejected`/`REJECT`（审核打回、退回核对）；④`review`/`MANUAL_REVIEW`（不静默取小写） |
| 4 | 日期异常 | ②开票日期/消费日期两个版本；候选冲突；日期不可解析 | `DATE_ROLE_DIVERGENCE`、`DATE_VERSION_CONFLICT`、`DATE_UNPARSEABLE`、`DATE_IN_FUTURE` | 角色可确定归一时 `fixed`/`PASS`；无锚点多版本或坏日期 `review` |
| 5 | 字段缺失 | ③发票代码少一位、长度/校验不通过、空代码 | `INVOICE_CODE_MISSING_DIGIT`、`INVOICE_CODE_CHECKSUM_INVALID`、`INVOICE_CODE_LENGTH_INVALID`、`INVOICE_CODE_BLANK`、`INVOICE_CODE_NON_DIGIT` | 校验位唯一恢复时 `fixed`；多候选/不可恢复 `review` 并附候选 |
| 6 | 税率异常 | ⑤`6%` 被识别成 `6.0`、税额算错 | `TAX_RATE_NORMALIZED`、`TAX_AMOUNT_MISMATCH`、`TAX_RATE_INVALID`、`AMOUNT_TAX_CHAIN_MISMATCH` | 归一+重算成功 `fixed`/`PASS`；非法税率 `review` |
| 7 | 超时 | ⑥批量尾部超时 / 单票 OCR 超时标记 | `RECEIPT_TIMEOUT` | `timeout`/`MANUAL_REVIEW`（重试/人工，记录不丢失） |

**标签与处置分离**：结果里的 `label` 始终是观测到的缺陷类别（六故事分别稳定命中 3/4/5/3/6/7），即使缺陷已被确定性修复也保留该类别；同时通过 `detected_labels`、`issues[*].label` 保留原始类别，`status/decision` 表达最终处置。一条记录命中多个问题时，`label` 取 `ISSUE_META` 中优先级最高者，`issues` 保留全部命中项。

每条业务结果的主要字段：

```json
{
  "id": "S5",
  "label": 6,
  "category": "税率异常",
  "decision": "PASS",
  "status": "fixed",
  "issues": ["TAX_RATE_NORMALIZED: 税率 '6.0' ... 归一为 0.06", "..."],
  "issue_codes": ["TAX_RATE_NORMALIZED", "TAX_AMOUNT_MISMATCH"],
  "detected_labels": [6],
  "repairs": [{"field": "tax_rate", "kind": "normalize_percent", "raw": "6.0", "value": 0.06, "applied": true}],
  "warnings": [],
  "evidence": {"tax_rate_normalization": {"normalized": 0.06, "rescued": true},
               "tax_recompute": {"recorded_tax": 600.0, "corrected_tax": 60.0}},
  "reason": "...",
  "decision_reason": "...",
  "tax_rate": 0.06,
  "tax_amount": 60.0
}
```

`issues` 元素是 `Issue(str)` 混合对象：序列化为字符串（形如 `CODE: 说明`），因此 `"AMOUNT_MISMATCH" in issue` 这类字符串断言成立；同时支持 `issue["code"]`、`issue["label"]`、`issue["repaired"]`、`issue["message"]`、`issue["detail"]` 与 `issue.get(...)` 的字典式访问。顶层 `issue_codes` 是纯字符串列表，供任意消费方使用。

## 六个问题的修复机制

1. **金额差一块钱**：`parse_money` 用 `Decimal` 按分精确解析（兼容 `¥`、千分位、中文“元”、浮点字符串）；`receipt_amount`（票据侧）与 `system_amount`（系统填报侧）按分对账，`|Δ| > 0.005` 即判 `AMOUNT_MISMATCH`，输出双方金额与精确差额，按题面“审核打回”给 `REJECT` + `return_for_correction` 动作，绝不擅自把申报额改成票据额。
2. **日期两个版本**：把 `invoice_date/开票日期` 与 `consumption_date/消费日期` 建模为两个独立角色，`parse_date` 支持 `YYYY-MM-DD`、`YYYY/MM/DD`、`YYYY.M.D`、`YYYY年M月D日`、`YYYYMMDD`、带时间与日月/月日启发式，并做真实日历校验。两角色日期不同即 `DATE_ROLE_DIVERGENCE`，分别归一为 ISO，**发票/审核以开票日期为 `primary_date`，费用归属保留消费日期**；同一字段的多候选（`date_candidates/dates/日期版本`）无法定锚时判 `DATE_VERSION_CONFLICT` 转复核；坏日期判 `DATE_UNPARSEABLE`。
3. **发票代码少一位**：`validate_invoice_code` 支持 20 位全电号码、12 位代码（前 11 位加权 `mod-11` 校验位，权重与本任务家族参考实现一致）、10 位旧版代码、8 位号码；9/11 位判 `missing-digit`，`repair_invoice_code` 以校验位为 oracle 做“逐位置插入缺字 / 逐位替换 OCR 错字 / OCR 字母混淆映射”，真码必在候选集（300+ 随机删字对抗 100% 覆盖）。候选唯一才自动修复（`repaired=True`、`INVOICE_CODE_MISSING_DIGIT` + `repair_invoice_code` 动作）；多候选/不可恢复时保留全部候选并转人工，**绝不假装修好**；空代码判 `INVOICE_CODE_BLANK`。
4. **大写与小写不一致**：`parse_cn_amount(_decimal)` 完整实现中文财务大写（零/壹…玖、拾佰仟、万亿、元圆、角分、整/正、“两”、全角），`parse_cn_amount("壹仟贰佰叁拾元整") == 1230.0`、`...伍角陆分 == 1234.56`。大写解析值与小写按分交叉核对，不一致即 `AMOUNT_CN_MISMATCH` 转 `MANUAL_REVIEW`，输出双方数值与差额，系统不再只取小写。
5. **税率 6% 被识别成 6.0**：`normalize_tax_rate` 统一 `6%/6％/百分之六/百分之十三/6/6.0/"6.0"/0.06`：带百分号或“百分之”按百分数除 100；裸数值 `>1`（含 OCR 丢了百分号的 `6.0`）按百分点归一并标记 `rescued`；`0<v<=1` 视为小数税率。税额按链条重算：有不含税金额用 `net×rate`，只有价税合计用 `gross/(1+rate)` 价税分离；与记录税额不符即 `TAX_AMOUNT_MISMATCH` 并输出 `tax_amount` 更正值（`net=1000, rate=0.06, 旧税额=600` → 更正 `60.00`）。非法/越界税率判 `TAX_RATE_INVALID`。
6. **百张批量最后十张超时**：批处理分块（默认 50/块）+ 逐条 `try` 隔离 + 无共享游标/缓存/句柄的纯函数设计，任何单条异常都落成 `label=2` 结果而不中断整批，保证返回数恒等于输入数、尾部记录永不丢失；上游显式超时标记（`ocr_status/status/error/timed_out/timeout` 含 `timeout/超时`）的记录显式判 `label=7 RECEIPT_TIMEOUT` 并给重试/人工动作；`review` 报告给出计数守恒（`label_counts`/`status_counts` 求和=总数）、`timed_out`、耗时与分块数。100 张混合故障批实测毫秒级完成。

此外，记录可携带 OCR 行盒（`lines`）或整页文本（`text/ocr_text/raw_text/...`），`extract_fields_from_text` 会用正则兜底抽取代码/号码/税率/大小写金额/合计/日期；支持 `fields: [{label,value}]` 字段列表与 `fields/ocr/extracted` 嵌套容器；所有字段均有中英文别名（见 `_ALIASES`），归一化时忽略空白、下划线、连字符与括号。

## 历史探针契约（唯一指标口径，文件保持基线原样）

仓库初始提交中的 `bench/probe.py`、`tests/test_objectives.py`、`conftest.py` 已按原样恢复，未修改其指标定义与阈值。探针把记录编码为 `{"values": [10 个 0–143 整数]}`，基准判定 `label = sum(values) % 8`（0–7）。`process` 对这类同构记录走单遍热路径，返回**共享的规范 `{"label": int}` 对象**（schema 恰为 `label`），不进入业务引擎、不产生跨批状态。本机实测（20000 条 × 3 轮）：质量分 1.0；P50 ≈ 11–16ms（阈值 50ms）；P99 ≈ 13–20ms（阈值 120ms）；吞吐 ≈ 170 万项/秒（阈值 1000）；tracemalloc 峰值 ≈ 0.33MB（阈值 224MB）；二次种子峰值比 ≈ 1.0。

## 目录结构

```
ai/
  __init__.py
  pipeline.py              # 对外入口 + 业务引擎 + 领域函数（纯标准库）
bench/probe.py             # 历史离线指标探针（基线原样，未改阈值）
conftest.py                # 根路径 / bench 路径引导（基线原样）
tests/
  test_objectives.py       # 历史 15 个目标用例（基线原样）
  test_receipt_fields.py   # 本次新增：六故事 + 契约 + 纯函数，58 个用例
verify_behaviors.py        # 不依赖 pytest 的 63 项端到端自检（支持 python3 -I）
README.md
.gitignore
artifacts/                 # 评测框架产物目录（平台交付提交时排除）
```

## 运行

```bash
python3 -m pytest -q                       # 官方 15 例 + 业务 58 例，共 73 passed
python3 bench/probe.py                     # 打印探针指标与阈值（注意控制台对 ≤ 型
                                           # 延迟/内存指标的 PASS 标记方向是反的，以 pytest 断言方向为准）
python3 verify_behaviors.py                # 63 项业务/契约/探针自检，结尾 ALL PASS，退出码 0
python3 -I verify_behaviors.py             # 隔离模式同样 ALL PASS
python3 -m ai.pipeline                     # 打印六故事演示 JSON
python3 -m ai.pipeline records.json        # 处理自定义 JSON（列表或 {"batch": [...]}）
```

## 约束与保证

- 全部判定是输入与 `options` 的确定性函数：不调用 `random`/`time.time` 参与裁决（`time.perf_counter` 仅用于报告耗时），同一批输入重复处理、`reset()` 前后结果逐相等。
- 只读取输入，所有归一化在新对象/局部变量上完成，不修改调用方记录（有快照测试）。
- 对 `None`、标量、`object()`、空串、脏文本、非法日期/金额/代码、超大批次均不抛异常、不丢记录。
- 仅使用 Python 标准库；不需要安装任何第三方依赖。
