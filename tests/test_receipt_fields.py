"""报销票据字段校验：题面六类故障修复 + 接口契约验收用例。

六故事（与题面逐句对应）：
1. 票据金额与系统填报差一块钱、审核打回        -> label 3 金额不符 / REJECT
2. 同一票日期被识别成开票日期与消费日期两版本   -> label 4 日期异常 / 角色归一修复
3. 发票代码少一位、校验不通过                  -> label 5 字段缺失 / 候选修复或转复核
4. 金额大写与小写不一致、系统只取小写           -> label 3 / MANUAL_REVIEW + 大写解析
5. 税率 6% 被识别成 6.0、税额算错              -> label 6 / 税率归一 + 税额重算
6. 批量一百张最后十张超时无结果                -> 等长 100、尾十条 label 7、报告守恒

另含历史探针 ``sum(values) % 8`` 双通道一致性、确定性、reset 隔离、
输入不变、脏数据不崩溃、JSON 可序列化等契约用例。
"""

from __future__ import annotations

import json
import random
import time

import pytest

from ai import pipeline as P


# ---------------------------------------------------------------------------
# 造数与工具
# ---------------------------------------------------------------------------

CODE = P.make_invoice_code12("01100200011") or "011002000117"


def codes(out):
    return list(out.get("issue_codes", []))


def by_id(outs):
    return {o.get("id"): o for o in outs if isinstance(o, dict) and o.get("id")}


@pytest.fixture(autouse=True)
def _reset():
    P.reset()
    yield
    P.reset()


# ---------------------------------------------------------------------------
# 接口契约
# ---------------------------------------------------------------------------

def test_api_surface():
    assert callable(P.prepare) and callable(P.process) and callable(P.reset)
    assert P.reset() is None
    assert P.prepare([{"values": [1]}]) is None
    assert P.prepare(None) is None


def test_empty_and_none_batch():
    assert P.process([]) == []
    assert P.process(None) == []
    assert P.process([], {"chunk_size": 10}) == []
    outs, report = P.review([])
    assert outs == [] and report["total"] == 0 and report["terminated"] is True


def test_probe_contract_matches_official_oracle():
    """与 bench/probe.py 同参数（width=10, span=144, labels=8）逐条一致。"""
    rnd = random.Random(11)
    for _ in range(300):
        values = [rnd.randrange(144) for _ in range(10)]
        out = P.process([{"values": values}])[0]
        assert out == {"label": sum(values) % 8}
        assert set(out.keys()) == {"label"}


def test_probe_batch_count_order_and_shared_schema():
    rnd = random.Random(7)
    batch = [{"values": [rnd.randrange(144) for _ in range(10)]} for _ in range(200)]
    outs = P.process(batch)
    assert len(outs) == 200
    assert [o["label"] for o in outs] == [sum(r["values"]) % 8 for r in batch]
    assert all(set(o) == {"label"} for o in outs)


def test_business_determinism_and_reset_isolation():
    batch = _six_story_batch()
    a = P.process(batch)
    b = P.process(batch)
    assert a == b
    P.reset()
    assert P.process(batch) == a
    # review 入口同样确定
    outs, report = P.review(batch)
    assert outs == a and report["counts_conserved"] is True


def test_inputs_not_mutated():
    rec = {"id": "X", "receipt_amount": 100.0, "system_amount": 101.0,
           "invoice_date": "2026-03-01", "invoice_code": CODE}
    snapshot = json.loads(json.dumps(rec, ensure_ascii=False))
    P.process([rec])
    assert rec == snapshot
    batch = [dict(rec), {"values": [1, 2, 3]}]
    snap = [dict(x) for x in batch]
    P.process(batch)
    assert batch == snap


def test_outputs_json_serializable():
    outs = P.process(_six_story_batch())
    text = json.dumps(outs, ensure_ascii=False, default=str)
    assert "AMOUNT_MISMATCH" in text and "RECEIPT_TIMEOUT" in text


def test_malformed_records_never_break_batch():
    weird = [None, 42, object(), "一段没有任何票据字段的文本", {"foo": 1},
             {"ocr_status": "timeout"},
             {"values": [1, 2, 3, 4, 5, 6, 7, 8, 9, 10]}]
    outs = P.process(weird)
    assert len(outs) == len(weird)
    assert all(isinstance(o, dict) and isinstance(o["label"], int)
               and 0 <= o["label"] <= 7 for o in outs)
    assert outs[0]["label"] == P.LABEL_FAILED          # None
    assert outs[2]["label"] == P.LABEL_FAILED          # object()
    assert outs[5]["label"] == P.LABEL_TIMEOUT         # 显式超时标记
    assert outs[6] == {"label": 55 % 8}                # 探针契约记录


# ---------------------------------------------------------------------------
# 领域纯函数
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("raw,expected", [
    ("壹仟贰佰叁拾元整", 1230.0),
    ("壹仟贰佰叁拾肆元伍角陆分", 1234.56),
    ("人民币壹佰万元整", 1000000.0),
    ("伍角", 0.5),
    ("壹元零伍分", 1.05),
    ("零元整", 0.0),
    ("壹拾万元整", 100000.0),
    ("壹万贰仟元整", 12000.0),
])
def test_parse_cn_amount(raw, expected):
    assert P.parse_cn_amount(raw) == pytest.approx(expected)


@pytest.mark.parametrize("raw,expected", [
    ("6%", 0.06), ("6％", 0.06), ("百分之六", 0.06), ("百分之十三", 0.13),
    (6.0, 0.06), ("6.0", 0.06), (6, 0.06), ("6", 0.06),
    (0.06, 0.06), ("0.06", 0.06), ("13%", 0.13), ("3%", 0.03),
])
def test_normalize_tax_rate(raw, expected):
    info = P.normalize_tax_rate(raw)
    assert abs(float(info["rate"]) - expected) < 1e-9, (raw, info)


def test_normalize_tax_rate_flags_garbage():
    assert P.normalize_tax_rate(None)["rate"] is None
    assert P.normalize_tax_rate("没有税率")["rate"] is None
    bad = P.normalize_tax_rate("150%")
    assert float(bad["rate"]) == pytest.approx(1.5)


@pytest.mark.parametrize("raw,iso", [
    ("2026年3月1日", "2026-03-01"),
    ("2026/02/28", "2026-02-28"),
    ("2026-03-01 10:20:30", "2026-03-01"),
    ("20260301", "2026-03-01"),
    ("2026.3.1", "2026-03-01"),
])
def test_parse_date_ok(raw, iso):
    assert P.parse_date(raw) == iso


def test_parse_date_invalid():
    assert P.parse_date("2026-13-40") is None
    assert P.parse_date("不是日期") is None
    assert P.parse_date(None) is None


def test_invoice_code_checksum_roundtrip_and_drop_oracle():
    assert P._code12_check_ok(CODE)
    assert P.validate_invoice_code(CODE)["valid"] is True
    # 任意删一位，真码必须出现在修复候选中（oracle 性质）
    rnd = random.Random(20261212)
    for _ in range(120):
        prefix = "".join(str(rnd.randrange(10)) for _ in range(11))
        full = P.make_invoice_code12(prefix)
        if not full:
            continue
        pos = rnd.randrange(12)
        short = full[:pos] + full[pos + 1:]
        rep = P.repair_invoice_code(short)
        assert len(short) == 11 and full in rep["candidates"]


# ---------------------------------------------------------------------------
# 故事 1：金额差一块钱 -> 金额不符 / 打回
# ---------------------------------------------------------------------------

def test_story1_amount_off_by_one_rejected():
    batch = [{
        "id": "R1", "invoice_no": "INV-2026-0001",
        "receipt_amount": 1000.00, "system_amount": 1001.00,
        "amount_cn": "壹仟元整", "invoice_date": "2026-03-01",
    }]
    o = P.process(batch)[0]
    assert o["label"] == P.LABEL_AMOUNT
    assert o["category"] == "金额不符"
    assert o["status"] == "rejected" and o["decision"] == "REJECT"
    assert "AMOUNT_MISMATCH" in codes(o)
    issue = o["issues"][0]
    # Issue 混合兼容：字典式取键 + 字符串子串
    assert issue["code"] == "AMOUNT_MISMATCH" and issue["label"] == 3
    assert "AMOUNT_MISMATCH" in issue
    assert o["evidence"]["amount_reconcile"]["difference"] == pytest.approx(1.0)
    assert o["amount"] == 1000.0 and o["system_amount"] == 1001.0
    assert any(r["kind"] == "return_for_correction" for r in o["repairs"])
    assert o["decision_reason"]  # 非空原因


def test_story1_consistent_amount_passes():
    o = P.process([{"receipt_amount": 1000.0, "system_amount": 1000.0}])[0]
    assert o["label"] == 0 and o["decision"] == "PASS" and o["issues"] == []


# ---------------------------------------------------------------------------
# 故事 2：开票日期 / 消费日期两个版本
# ---------------------------------------------------------------------------

def test_story2_two_date_roles_canonicalized():
    o = P.process([{
        "id": "R2", "invoice_code": CODE,
        "invoice_date": "2026年3月1日", "consumption_date": "2026-02-28",
        "amount": 860.0,
    }])[0]
    assert o["label"] == P.LABEL_DATE
    assert "DATE_ROLE_DIVERGENCE" in codes(o)
    assert o["detected_labels"] == [4]
    assert o["status"] == "fixed" and o["decision"] == "PASS"
    assert o["invoice_date"] == "2026-03-01"
    assert o["consumption_date"] == "2026-02-28"
    assert o["primary_date"] == "2026-03-01"   # 发票/审核以开票日期为准
    assert any(r["kind"] == "assign_date_roles" and r["applied"] for r in o["repairs"])


def test_story2_same_date_roles_pass():
    o = P.process([{"invoice_date": "2026-03-01", "consumption_date": "2026-03-01"}])[0]
    assert o["label"] == 0 and o["issues"] == []


def test_story2_untagged_candidate_versions_go_review():
    o = P.process([{"date_candidates": ["2026-05-01", "2026/05/02"]}])[0]
    assert o["label"] == P.LABEL_DATE
    assert "DATE_VERSION_CONFLICT" in codes(o)
    assert o["status"] == "review" and o["decision"] == "MANUAL_REVIEW"
    assert o["evidence"]["dates"]["candidates"] == ["2026-05-01", "2026-05-02"]


def test_story2_unparseable_date_flagged():
    o = P.process([{"invoice_date": "去年春天"}])[0]
    assert o["label"] == P.LABEL_DATE
    assert "DATE_UNPARSEABLE" in codes(o)


# ---------------------------------------------------------------------------
# 故事 3：发票代码少一位
# ---------------------------------------------------------------------------

def test_story3_nine_digit_code_is_field_missing():
    o = P.process([{"id": "R3a", "invoice_code": "110019400", "amount": 500.0}])[0]
    assert o["label"] == P.LABEL_MISSING
    assert any(c.startswith("INVOICE_CODE") for c in codes(o))
    assert o["status"] == "review" and o["decision"] == "MANUAL_REVIEW"
    assert o["evidence"]["invoice_code"]["length"] == 9
    assert o["invoice_code_valid"] is False


def test_story3_eleven_digit_dropped_code_reports_candidates():
    short = CODE[:6] + CODE[7:]  # 12 位删 1 位 -> 11 位
    assert len(short) == 11
    o = P.process([{"id": "R3b", "invoice_code": short}])[0]
    assert o["label"] == P.LABEL_MISSING
    assert "INVOICE_CODE_MISSING_DIGIT" in codes(o)
    issue = o["issues"][0]
    assert issue["label"] == 5
    # 真码一定在候选中；该弱校验方案下不能唯一恢复时转人工，不假装修好
    assert CODE in issue.detail["candidates"]
    assert o["status"] == "review"


def test_story3_valid_code_passes():
    o = P.process([{"invoice_code": CODE, "amount": 500.0}])[0]
    assert o["label"] == 0
    assert o["invoice_code"] == CODE and o["invoice_code_valid"] is True


def test_story3_blank_code_flagged():
    o = P.process([{"invoice_code": "   ", "amount": 10.0}])[0]
    assert o["label"] == P.LABEL_MISSING
    assert "INVOICE_CODE_BLANK" in codes(o)


# ---------------------------------------------------------------------------
# 故事 4：大写与小写不一致，系统不得只取小写
# ---------------------------------------------------------------------------

def test_story4_cn_lower_mismatch_manual_review():
    o = P.process([{"id": "R4", "amount": 120.00,
                    "amount_cn": "壹仟贰佰元整"}])[0]
    assert o["label"] == P.LABEL_AMOUNT
    assert "AMOUNT_CN_MISMATCH" in codes(o)
    assert o["status"] == "review" and o["decision"] == "MANUAL_REVIEW"
    assert o["amount_cn_value"] == pytest.approx(1200.0)
    assert o["amount"] == 120.0
    assert any(r["kind"] == "request_amount_confirmation" for r in o["repairs"])


def test_story4_cn_lower_consistent_pass():
    o = P.process([{"amount": 1234.56,
                    "amount_cn": "壹仟贰佰叁拾肆元伍角陆分"}])[0]
    assert o["label"] == 0 and o["issues"] == []


def test_story4_ocr_digit_loss_shape_caught():
    # 小写 123 vs 大写壹仟贰佰叁拾（1230）：典型 OCR 丢位
    o = P.process([{"amount": 123.0, "amount_cn": "壹仟贰佰叁拾元整"}])[0]
    assert "AMOUNT_CN_MISMATCH" in codes(o)
    assert o["decision"] == "MANUAL_REVIEW"


# ---------------------------------------------------------------------------
# 故事 5：税率 6% 被识别成 6.0，税额算错
# ---------------------------------------------------------------------------

def test_story5_rate_6_as_6_point_0_normalized_and_tax_recomputed():
    o = P.process([{"id": "R5", "net_amount": 1000.0,
                    "tax_rate": "6.0", "tax_amount": 600.0}])[0]
    assert o["label"] == P.LABEL_TAX
    assert "TAX_RATE_NORMALIZED" in codes(o)
    assert "TAX_AMOUNT_MISMATCH" in codes(o)
    assert o["tax_rate"] == pytest.approx(0.06)
    assert o["tax_amount"] == pytest.approx(60.0)   # 1000 * 6%
    assert o["status"] == "fixed" and o["decision"] == "PASS"
    assert any(r["kind"] == "normalize_percent" and r["applied"] for r in o["repairs"])
    assert any(r["kind"] == "recompute_tax" and r["value"] == 60.0 for r in o["repairs"])


def test_story5_clean_percent_invoice_passes():
    o = P.process([{"amount": 1060.0, "tax_rate": "6%", "tax_amount": 60.0}])[0]
    assert o["label"] == 0 and o["issues"] == []
    assert o["tax_rate"] == pytest.approx(0.06)
    assert o["tax_amount"] == pytest.approx(60.0)   # 1060 / 1.06 * 6%


def test_story5_fraction_rate_consistent():
    o = P.process([{"net_amount": 2000.0, "tax_rate": 0.06, "tax_amount": 120.0}])[0]
    assert o["label"] == 0


def test_story5_illegal_rate_flagged():
    o = P.process([{"tax_rate": "150%"}])[0]
    assert o["label"] == P.LABEL_TAX
    assert "TAX_RATE_INVALID" in codes(o)
    assert o["status"] == "review"


# ---------------------------------------------------------------------------
# 故事 6：批量一百张，最后十张超时无结果
# ---------------------------------------------------------------------------

def _hundred_batch(tail_timeout: bool = True):
    batch = [{"id": f"B{i:03d}", "amount": 100.0 + i,
              "invoice_date": "2026-03-01"} for i in range(90)]
    if tail_timeout:
        batch += [{"id": f"T{i:03d}", "ocr_status": "timeout"} for i in range(10)]
    else:
        batch += [{"id": f"B{i:03d}", "amount": 100.0 + i,
                   "invoice_date": "2026-03-01"} for i in range(90, 100)]
    return batch


def test_story6_hundred_batch_all_returned_tail_classified():
    batch = _hundred_batch(True)
    t0 = time.perf_counter()
    outs, report = P.review(batch)
    elapsed = time.perf_counter() - t0
    assert len(outs) == 100
    assert report["total"] == 100 and report["returned"] == 100
    assert report["all_returned"] is True and report["terminated"] is True
    assert report["dropped"] == 0 and report["counts_conserved"] is True
    assert report["timed_out"] == 10
    assert [o["label"] for o in outs[:90]] == [0] * 90
    assert [o["label"] for o in outs[90:]] == [P.LABEL_TIMEOUT] * 10
    assert all(outs[i] is not None and "label" in outs[i] for i in range(90, 100))
    assert elapsed < 5.0, f"批量处理耗时 {elapsed:.3f}s"
    # 计数守恒
    assert report["label_counts"]["7"] == 10 and report["label_counts"]["0"] == 90


def test_story6_healthy_hundred_all_pass_and_chunked_equivalent():
    batch = _hundred_batch(False)
    outs = P.process(batch)
    assert len(outs) == 100 and all(o["label"] == 0 for o in outs)
    chunked = P.process(batch, {"chunk_size": 10})
    assert [o["label"] for o in chunked] == [o["label"] for o in outs]
    again = P.process(batch)
    assert again == outs


def test_story6_repeat_after_partial_timeout_stable():
    batch = _hundred_batch(True)
    first = P.process(batch)
    P.reset()
    second = P.process(batch)
    assert first == second and len(first) == 100


# ---------------------------------------------------------------------------
# OCR 文本兜底通道 + 六故事一站式
# ---------------------------------------------------------------------------

def test_text_blob_extraction_channel():
    text = ("发票代码：" + CODE + "\n"
            "开票日期：2026-03-01\n"
            "税率：6%\n"
            "价税合计：1060.00\n"
            "税额：60.00")
    o = P.process([{"text": text}])[0]
    assert o["invoice_code"] == CODE
    assert o["invoice_date"] == "2026-03-01"
    assert o["tax_rate"] == pytest.approx(0.06)
    assert o["tax_amount"] == pytest.approx(60.0)
    assert o["label"] == 0


def _six_story_batch():
    return [
        {"id": "S1", "receipt_amount": 1000.0, "system_amount": 1001.0,
         "amount_cn": "壹仟元整"},
        {"id": "S2", "invoice_date": "2026年3月1日", "consumption_date": "2026-02-28"},
        {"id": "S3", "invoice_code": "110019400"},
        {"id": "S4", "amount": 120.0, "amount_cn": "壹仟贰佰元整"},
        {"id": "S5", "net_amount": 1000.0, "tax_rate": "6.0", "tax_amount": 600.0},
        {"id": "S6", "ocr_status": "timeout"},
    ]


def test_six_business_symptoms_one_stop():
    outs = P.process(_six_story_batch())
    assert len(outs) == 6
    assert [o["label"] for o in outs] == [3, 4, 5, 3, 6, 7]
    assert outs[0]["decision"] == "REJECT"
    assert outs[1]["status"] == "fixed"
    assert outs[2]["status"] == "review"
    assert outs[3]["decision"] == "MANUAL_REVIEW"
    assert outs[4]["tax_amount"] == 60.0
    assert outs[5]["status"] == "timeout"
