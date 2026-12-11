#!/usr/bin/env python3
"""pairwise-receipt-fields-budget 六类业务修复的独立行为自检（不依赖 pytest）。

运行：
    python3 verify_behaviors.py
    python3 -I /home/zhangfeng/feedback/uidreczz28k9jidXcvZ/verify_behaviors.py

覆盖：
- 题面六个故事的标签/问题码/处置/更正字段；
- 领域纯函数（大写金额、税率归一、日期、发票代码校验位修复 oracle）；
- 百张批量（末十条超时标记）等长同序、计数守恒、有界完成；
- 接口契约（空批/None、确定性、reset 隔离、输入不变、JSON 可序列化、脏数据隔离）；
- 仓库历史 bench/probe.py 的 sum(values)%8 探针口径与五项预算阈值。

结尾打印 ALL PASS 并以退出码 0 表示全部通过。
"""
from __future__ import annotations

import json
import random
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "bench"))

from ai import pipeline as P  # noqa: E402

failures: list[str] = []
checks = 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global checks
    checks += 1
    status = "PASS" if cond else "FAIL"
    print(f"[{status}] {name}" + (f" -- {detail}" if detail and not cond else ""))
    if not cond:
        failures.append(name)


def codes(o: dict) -> list[str]:
    return list(o.get("issue_codes", []))


def main() -> int:
    P.reset()
    CODE = P.make_invoice_code12("01100200011") or "011002000117"

    # ---- 领域纯函数 -------------------------------------------------------
    check("大写金额 壹仟贰佰叁拾元整=1230.0",
          P.parse_cn_amount("壹仟贰佰叁拾元整") == 1230.0)
    check("大写金额 带角分=1234.56",
          P.parse_cn_amount("壹仟贰佰叁拾肆元伍角陆分") == 1234.56)
    check("大写金额 人民币壹佰万元整=1000000",
          P.parse_cn_amount("人民币壹佰万元整") == 1000000.0)
    for raw, want in [("6%", 0.06), ("6.0", 0.06), (6.0, 0.06), ("百分之六", 0.06),
                      ("百分之十三", 0.13), (0.06, 0.06)]:
        got = float(P.normalize_tax_rate(raw)["rate"])
        check(f"税率归一 {raw!r}->{want}", abs(got - want) < 1e-9, f"got {got}")
    check("日期 中文", P.parse_date("2026年3月1日") == "2026-03-01")
    check("日期 紧凑", P.parse_date("20260301") == "2026-03-01")
    check("日期 非法返回 None", P.parse_date("2026-13-40") is None)
    check("合法 12 位发票代码校验通过", P.validate_invoice_code(CODE)["valid"] is True)

    # 缺字修复 oracle：任意删一位，真码必在候选集
    rnd = random.Random(20261212)
    oracle_ok = True
    for _ in range(120):
        prefix = "".join(str(rnd.randrange(10)) for _ in range(11))
        full = P.make_invoice_code12(prefix)
        if not full:
            continue
        pos = rnd.randrange(12)
        short = full[:pos] + full[pos + 1:]
        if full not in P.repair_invoice_code(short)["candidates"]:
            oracle_ok = False
            break
    check("发票代码缺字修复 oracle（真码必在候选）", oracle_ok)

    # ---- 故事 1：差一块钱 -> 金额不符 / 打回 ------------------------------
    o1 = P.process([{
        "id": "S1", "receipt_amount": 1000.0, "system_amount": 1001.0,
        "amount_cn": "壹仟元整", "invoice_date": "2026-03-01"}])[0]
    check("S1 label=3 金额不符", o1["label"] == 3, str(o1["label"]))
    check("S1 问题码 AMOUNT_MISMATCH", "AMOUNT_MISMATCH" in codes(o1))
    check("S1 处置 REJECT/打回", o1["decision"] == "REJECT" and o1["status"] == "rejected")
    check("S1 差额=1.00", o1["evidence"]["amount_reconcile"]["difference"] == 1.0)
    check("S1 Issue 字符串/字典双兼容",
          "AMOUNT_MISMATCH" in o1["issues"][0] and o1["issues"][0]["code"] == "AMOUNT_MISMATCH")
    check("S1 一致金额通过",
          P.process([{"receipt_amount": 1000.0, "system_amount": 1000.0}])[0]["label"] == 0)

    # ---- 故事 2：开票/消费两个日期版本 ------------------------------------
    o2 = P.process([{
        "id": "S2", "invoice_code": CODE,
        "invoice_date": "2026年3月1日", "consumption_date": "2026-02-28",
        "amount": 860.0}])[0]
    check("S2 label=4 日期异常", o2["label"] == 4, str(o2["label"]))
    check("S2 问题码 DATE_ROLE_DIVERGENCE", "DATE_ROLE_DIVERGENCE" in codes(o2))
    check("S2 角色归一为 ISO 双日期",
          o2["invoice_date"] == "2026-03-01" and o2["consumption_date"] == "2026-02-28"
          and o2["primary_date"] == "2026-03-01")
    check("S2 确定性修复并保留类别",
          o2["status"] == "fixed" and o2["detected_labels"] == [4]
          and any(r["kind"] == "assign_date_roles" for r in o2["repairs"]))
    o2b = P.process([{"date_candidates": ["2026-05-01", "2026/05/02"]}])[0]
    check("S2b 无锚点多版本转复核 label=4",
          o2b["label"] == 4 and "DATE_VERSION_CONFLICT" in codes(o2b)
          and o2b["decision"] == "MANUAL_REVIEW")

    # ---- 故事 3：发票代码少一位 ------------------------------------------
    o3 = P.process([{"id": "S3", "invoice_code": "110019400", "amount": 500.0}])[0]
    check("S3 9 位代码 label=5 字段缺失", o3["label"] == 5, str(o3["label"]))
    check("S3 发票代码类问题码", any(c.startswith("INVOICE_CODE") for c in codes(o3)))
    check("S3 转人工且校验不通过",
          o3["status"] == "review" and o3["invoice_code_valid"] is False)
    short = CODE[:6] + CODE[7:]
    o3b = P.process([{"invoice_code": short}])[0]
    check("S3b 11 位删码 label=5 且候选含真码",
          o3b["label"] == 5 and CODE in o3b["issues"][0]["detail"]["candidates"])
    check("S3c 合法代码通过", P.process([{"invoice_code": CODE}])[0]["label"] == 0)
    check("S3d 空白代码 INVOICE_CODE_BLANK",
          "INVOICE_CODE_BLANK" in codes(P.process([{"invoice_code": "  "}])[0]))

    # ---- 故事 4：大小写不一致，不只取小写 --------------------------------
    o4 = P.process([{"id": "S4", "amount": 120.0, "amount_cn": "壹仟贰佰元整"}])[0]
    check("S4 label=3 金额不符", o4["label"] == 3)
    check("S4 AMOUNT_CN_MISMATCH", "AMOUNT_CN_MISMATCH" in codes(o4))
    check("S4 转人工（不静默取小写）", o4["decision"] == "MANUAL_REVIEW")
    check("S4 大写解析值 1200", o4["amount_cn_value"] == 1200.0)
    check("S4 大小写一致通过",
          P.process([{"amount": 1234.56, "amount_cn": "壹仟贰佰叁拾肆元伍角陆分"}])[0]["label"] == 0)

    # ---- 故事 5：6% -> 6.0，税额重算 -------------------------------------
    o5 = P.process([{"id": "S5", "net_amount": 1000.0,
                     "tax_rate": "6.0", "tax_amount": 600.0}])[0]
    check("S5 label=6 税率异常", o5["label"] == 6)
    check("S5 税率归一 + 税额不符双码",
          {"TAX_RATE_NORMALIZED", "TAX_AMOUNT_MISMATCH"} <= set(codes(o5)))
    check("S5 税率更正为 0.06", abs(o5["tax_rate"] - 0.06) < 1e-9)
    check("S5 税额更正为 60.0", o5["tax_amount"] == 60.0)
    check("S5 确定性修复 PASS", o5["status"] == "fixed" and o5["decision"] == "PASS")
    o5b = P.process([{"amount": 1060.0, "tax_rate": "6%", "tax_amount": 60.0}])[0]
    check("S5b 正常 6% 票通过且税额 60",
          o5b["label"] == 0 and o5b["tax_amount"] == 60.0)

    # ---- 故事 6：100 张批量，最后十张超时 --------------------------------
    batch = [{"id": f"B{i:03d}", "amount": 100.0 + i, "invoice_date": "2026-03-01"}
             for i in range(90)]
    batch += [{"id": f"T{i:03d}", "ocr_status": "timeout"} for i in range(10)]
    t0 = time.perf_counter()
    outs, report = P.review(batch)
    elapsed = time.perf_counter() - t0
    check("S6 返回 100 条等长", len(outs) == 100)
    check("S6 报告 terminated/守恒/无丢弃",
          report["terminated"] and report["counts_conserved"] and report["dropped"] == 0
          and report["returned"] == 100)
    check("S6 前 90 张全部通过", [o["label"] for o in outs[:90]] == [0] * 90)
    check("S6 最后 10 张全部 label=7 有结果",
          [o["label"] for o in outs[90:]] == [7] * 10
          and all(o.get("issues") for o in outs[90:]))
    check("S6 100 张有界快速完成 (<5s)", elapsed < 5.0, f"{elapsed:.3f}s")
    check("S6 报告 timed_out=10", report["timed_out"] == 10)
    check("S6 分块参数等价",
          [o["label"] for o in P.process(batch, {"chunk_size": 10})]
          == [o["label"] for o in outs])

    # ---- 接口契约 --------------------------------------------------------
    check("空批 -> []", P.process([]) == [])
    check("None -> []", P.process(None) == [])
    stories = [o1, o2, o3, o4, o5]
    check("业务批确定性", P.process(_story_records()) == P.process(_story_records()))
    P.reset()
    check("reset 隔离", P.process(_story_records()) == P.process(_story_records()))
    rec = {"id": "M", "receipt_amount": 100.0, "system_amount": 101.0}
    snap = json.loads(json.dumps(rec))
    P.process([rec])
    check("输入不被修改", rec == snap)
    weird = [None, 42, object(), "无字段文本", {"foo": 1}, {"ocr_status": "timeout"},
             {"values": [1, 2, 3, 4, 5, 6, 7, 8, 9, 10]}]
    wouts = P.process(weird)
    check("脏数据不崩溃且等长",
          len(wouts) == len(weird) and all(isinstance(o, dict) for o in wouts))
    check("脏数据末条探针精确", wouts[-1] == {"label": 55 % 8})
    check("全部结果 JSON 可序列化",
          bool(json.dumps(P.process(_story_records()), ensure_ascii=False, default=str)))

    # ---- 历史探针口径与预算 ----------------------------------------------
    import probe  # noqa: E402
    m = probe.measure()
    check("探针质量 >=0.99", m["quality"] >= probe.TARGETS["quality"], str(m["quality"]))
    check("探针 p50 <=50ms", m["p50_ms"] <= probe.TARGETS["p50_ms"],
          f"{m['p50_ms']:.2f}ms")
    check("探针 p99 <=120ms", m["p99_ms"] <= probe.TARGETS["p99_ms"],
          f"{m['p99_ms']:.2f}ms")
    check("探针吞吐 >=1000/s", m["throughput"] >= probe.TARGETS["throughput"],
          f"{m['throughput']:.0f}/s")
    check("探针峰值内存 <=224MB", m["peak_mb"] <= probe.TARGETS["peak_mb"],
          f"{m['peak_mb']:.2f}MB")
    m2 = probe.measure(seed=probe.SEED + 1)
    check("二次种子内存不膨胀",
          m2["peak_mb"] <= probe.TARGETS["peak_mb"]
          and m2["peak_mb"] <= m["peak_mb"] * 1.2 + 1.0,
          f"first={m['peak_mb']:.2f} second={m2['peak_mb']:.2f}")

    print()
    if failures:
        print(f"RECEIPT FIELDS VERIFY: FAIL {len(failures)} -> {failures}")
        return 1
    print(f"RECEIPT FIELDS VERIFY: ALL PASS ({checks} checks)")
    return 0


def _story_records():
    return [
        {"id": "S1", "receipt_amount": 1000.0, "system_amount": 1001.0,
         "amount_cn": "壹仟元整"},
        {"id": "S2", "invoice_date": "2026年3月1日", "consumption_date": "2026-02-28"},
        {"id": "S3", "invoice_code": "110019400"},
        {"id": "S4", "amount": 120.0, "amount_cn": "壹仟贰佰元整"},
        {"id": "S5", "net_amount": 1000.0, "tax_rate": "6.0", "tax_amount": 600.0},
        {"id": "S6", "ocr_status": "timeout"},
    ]


if __name__ == "__main__":
    raise SystemExit(main())
