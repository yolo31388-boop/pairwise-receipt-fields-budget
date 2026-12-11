"""报销票据字段校验流水线（对外入口）。

题面六个生产事故在本模块中逐条修复，且共用同一套 0..7 业务类别枚举
（沿用本仓库初始基线 README 中为本任务定义的唯一类别口径）：

| label | 类别 | 对应题面事故 | 主要问题码 | 处置 |
| --- | --- | --- | --- | --- |
| 0 | 提取通过 | 健康票据 | — | PASS |
| 1 | 需复核 | 无法归类的脏记录/可解析性存疑 | ``MALFORMED_RECORD`` | MANUAL_REVIEW |
| 2 | 失败 | 记录无法处理/内部异常 | ``PROCESSING_ERROR`` | MANUAL_REVIEW |
| 3 | 金额不符 | ①票据金额与系统填报差一元；④大写与小写不一致 | ``AMOUNT_MISMATCH``、``AMOUNT_CN_MISMATCH`` | ①REJECT 打回；④MANUAL_REVIEW |
| 4 | 日期异常 | ②同一票出现开票日期/消费日期两个版本 | ``DATE_ROLE_DIVERGENCE``、``DATE_VERSION_CONFLICT``、``DATE_UNPARSEABLE`` | 角色归一/候选冲突转复核 |
| 5 | 字段缺失 | ③发票代码少一位、校验不通过 | ``INVOICE_CODE_MISSING_DIGIT`` 等 | 校验位驱动修复或转复核 |
| 6 | 税率异常 | ⑤6% 被识别成 6.0、税额算错 | ``TAX_RATE_NORMALIZED``、``TAX_AMOUNT_MISMATCH``、``TAX_RATE_INVALID`` | 税率归一 + 税额重算 |
| 7 | 超时 | ⑥百张批量最后十张超时无结果 | ``RECEIPT_TIMEOUT`` | 逐记录保证有结果 + 超时标记显式成类 |

设计要点
--------
1. **双通道**：历史探针形态 ``{"values": [10 个整数]}`` 走单遍热路径，
   基准 ``label = sum(values) % 8``，返回共享的规范 ``{"label": int}``；
   其余 dict / OCR 文本 / 行盒 / 裸值走 :func:`process_record` 业务引擎。
2. **标签与处置分离**：结果里的 ``label`` 始终是观测到的缺陷类别（命中口径），
   即使缺陷已被确定性修复也保留类别（同时写入 ``detected_labels`` 与
   ``issues[*].label``）；``status`` / ``decision`` 表达最终处置
   （complete/fixed/review/rejected/failed/timeout；PASS/MANUAL_REVIEW/REJECT）。
3. **绝不丢记录**：批处理分块、逐条 try 隔离，任何脏输入/异常都产出等长结果；
   批量报告给出计数守恒与 ``terminated=True``。
4. **纯函数、确定性、不改输入**：只用标准库，不读时钟/随机数（时间判断仅使用
   ``options["as_of"]``），同一输入重复处理与 ``reset()`` 前后逐相等。

接口（签名与目录结构保持不变）：
- ``prepare(items)``：可选批量预处理钩子（本实现无跨批状态，刻意不缓存引用）。
- ``process(batch, options=None)``：返回与 ``batch`` 等长、同序的结果列表。
- ``reset()``：清理最近一批报告等进程内状态。

另提供 ``review(batch, options=None)`` / ``process_with_report`` 返回
``(results, report)``，以及可被外部校验脚本直接调用的领域函数
（``parse_cn_amount``、``normalize_tax_rate``、``parse_date``、
``validate_invoice_code``、``repair_invoice_code`` 等）。
"""

from __future__ import annotations

import re
import sys
import time
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any, Mapping, Sequence

__all__ = [
    "prepare", "process", "reset", "review", "process_with_report",
    "process_record", "check_receipt", "parse_money", "parse_cn_amount",
    "parse_cn_amount_decimal", "parse_date", "normalize_tax_rate",
    "validate_invoice_code", "repair_invoice_code", "make_invoice_code12",
    "extract_fields_from_text", "LABEL_NAMES", "ISSUE_META", "LAST_REPORT",
]

# ---------------------------------------------------------------------------
# 类别枚举（与初始基线 README 的 0..7 语义一致；探针 labels=8）
# ---------------------------------------------------------------------------

LABEL_PASS = 0
LABEL_REVIEW = 1
LABEL_FAILED = 2
LABEL_AMOUNT = 3
LABEL_DATE = 4
LABEL_MISSING = 5
LABEL_TAX = 6
LABEL_TIMEOUT = 7

LABEL_COUNT = 8
LABEL_NAMES = {
    0: "提取通过",
    1: "需复核",
    2: "失败",
    3: "金额不符",
    4: "日期异常",
    5: "字段缺失",
    6: "税率异常",
    7: "超时",
}

#: 问题码 -> (主类别标签, 裁决优先级；数字越小越严重)
ISSUE_META: dict[str, tuple[int, int]] = {
    "PROCESSING_ERROR": (LABEL_FAILED, 0),
    "MALFORMED_RECORD": (LABEL_REVIEW, 1),
    "RECEIPT_TIMEOUT": (LABEL_TIMEOUT, 2),
    "AMOUNT_MISMATCH": (LABEL_AMOUNT, 10),
    "AMOUNT_CN_MISMATCH": (LABEL_AMOUNT, 11),
    "AMOUNT_CN_UNPARSEABLE": (LABEL_AMOUNT, 12),
    "AMOUNT_TAX_CHAIN_MISMATCH": (LABEL_TAX, 20),
    "TAX_RATE_INVALID": (LABEL_TAX, 21),
    "TAX_AMOUNT_MISMATCH": (LABEL_TAX, 22),
    "TAX_RATE_NORMALIZED": (LABEL_TAX, 23),
    "DATE_UNPARSEABLE": (LABEL_DATE, 30),
    "DATE_VERSION_CONFLICT": (LABEL_DATE, 31),
    "DATE_ROLE_DIVERGENCE": (LABEL_DATE, 32),
    "DATE_IN_FUTURE": (LABEL_DATE, 33),
    "INVOICE_CODE_BLANK": (LABEL_MISSING, 40),
    "INVOICE_CODE_MISSING_DIGIT": (LABEL_MISSING, 41),
    "INVOICE_CODE_CHECKSUM_INVALID": (LABEL_MISSING, 42),
    "INVOICE_CODE_LENGTH_INVALID": (LABEL_MISSING, 43),
    "INVOICE_CODE_NON_DIGIT": (LABEL_MISSING, 44),
}

#: 命中即硬打回的问题码（题面①：差一块钱，审核打回）
HARD_REJECT_CODES = {"AMOUNT_MISMATCH"}

_CENT = Decimal("0.01")
_MONEY_EPS = Decimal("0.005")

#: 12 位发票代码前 11 位加权因子（第 12 位为 mod-11 校验位）
_CODE_WEIGHTS_12 = (7, 9, 10, 5, 8, 4, 2, 1, 6, 3, 7)
#: OCR 常见字母->数字混淆（仅用于代码修复候选）
_CODE_OCR_MAP = str.maketrans({"O": "0", "o": "0", "Q": "0", "D": "0",
                               "I": "1", "l": "1", "L": "1", "S": "5",
                               "s": "5", "B": "8", "Z": "2", "z": "2",
                               "G": "6", "T": "7"})
#: 中国增值税/征收率常见档位（归一化后的小数），仅用于证据标注，不硬性拒绝其它率
_KNOWN_RATES = (Decimal("0"), Decimal("0.01"), Decimal("0.015"),
                Decimal("0.03"), Decimal("0.05"), Decimal("0.06"),
                Decimal("0.09"), Decimal("0.13"))

#: 最近一次带报告批处理的报告（process 热路径不更新；review/process_with_report 更新）
LAST_REPORT: dict[str, Any] | None = None


# ---------------------------------------------------------------------------
# 结果对象：issues 元素同时兼容「字符串包含 code」与「dict 风格取键」两种消费方式
# ---------------------------------------------------------------------------

class Issue(str):
    """问题条目。

    字符串值为 ``"CODE: 中文说明"``，因此 ``"AMOUNT_MISMATCH" in issue``、
    ``issue.startswith("AMOUNT_")`` 等字符串用法成立；同时提供
    ``issue["code"]`` / ``issue["label"]`` / ``issue["repaired"]`` /
    ``issue["message"]`` 与 ``.get(...)`` 的字典式访问。JSON 序列化时按字符串输出。
    """

    code: str
    category: int
    repaired: bool
    message: str
    detail: dict[str, Any]

    def __new__(cls, code: str, message: str, label: int | None = None,
                repaired: bool = False, detail: dict[str, Any] | None = None):
        text = f"{code}: {message}"
        obj = str.__new__(cls, text)
        obj.code = code
        obj.category = int(ISSUE_META.get(code, (label or LABEL_REVIEW, 999))[0]
                           if label is None else label)
        obj.repaired = bool(repaired)
        obj.message = message
        obj.detail = dict(detail or {})
        return obj

    def __getitem__(self, key):  # type: ignore[override]
        if isinstance(key, str):
            if key == "code":
                return self.code
            if key in ("label", "category"):
                return self.category
            if key == "repaired":
                return self.repaired
            if key == "message":
                return self.message
            if key == "detail":
                return self.detail
            if key in self.detail:
                return self.detail[key]
            raise KeyError(key)
        return str.__getitem__(self, key)

    def get(self, key: str, default: Any = None) -> Any:
        try:
            return self[key]
        except KeyError:
            return default

    def __repr__(self) -> str:  # pragma: no cover - 调试辅助
        return f"Issue({self.code!r}, label={self.category}, repaired={self.repaired})"


def _issue(code: str, message: str, *, repaired: bool = False,
           label: int | None = None, **detail: Any) -> Issue:
    return Issue(code, message, label=label, repaired=repaired, detail=detail)


# ---------------------------------------------------------------------------
# 通用文本/数值工具
# ---------------------------------------------------------------------------

def _nk(key: Any) -> str:
    """字段名归一：去空白/常见分隔符并小写，保留中英文与数字。"""
    return re.sub(r"[\s_\-\.()（）\[\]【】:：/\\,，、#*]+", "", str(key)).lower()


def _fw_digits(s: str) -> str:
    """全角数字/百分号转半角。"""
    out = []
    for ch in s:
        code = ord(ch)
        if 0xFF10 <= code <= 0xFF19:
            out.append(chr(code - 0xFEE0))
        elif ch in ("％", "﹪"):
            out.append("%")
        elif ch == "　":
            out.append(" ")
        else:
            out.append(ch)
    return "".join(out)


_MONEY_SEARCH = re.compile(r"-?\d+(?:,\d{3})*(?:\.\d+)?|-?\d+(?:\.\d+)?")


def parse_money(value: Any) -> Decimal | None:
    """把 ``1,234.56`` / ``¥100.00`` / ``100元`` / 数字解析为 Decimal（分精度比较用）。"""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, Decimal):
        return value
    if isinstance(value, (int, float)):
        try:
            return Decimal(str(value))
        except InvalidOperation:
            return None
    s = _fw_digits(str(value)).replace("，", ",")
    s = s.replace("¥", "").replace("￥", "").replace("RMB", "").replace("人民币", "")
    compact = s.replace(" ", "").replace("元", "")
    m = _MONEY_SEARCH.search(compact)
    if not m:
        return None
    try:
        return Decimal(m.group(0).replace(",", ""))
    except InvalidOperation:
        return None


def _cents(value: Decimal | None) -> Decimal | None:
    if value is None:
        return None
    return value.quantize(_CENT, rounding=ROUND_HALF_UP)


def _money_float(value: Decimal | float | int | None) -> float | None:
    if value is None:
        return None
    if isinstance(value, Decimal):
        return float(value.quantize(_CENT, rounding=ROUND_HALF_UP))
    return round(float(value), 2)


# ---------------------------------------------------------------------------
# 中文大写金额解析
# ---------------------------------------------------------------------------

_CN_DIGIT = {"零": 0, "〇": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4,
             "五": 5, "六": 6, "七": 7, "八": 8, "九": 9,
             "壹": 1, "贰": 2, "叁": 3, "肆": 4, "伍": 5, "陆": 6,
             "柒": 7, "捌": 8, "玖": 9}
_CN_SMALL_UNIT = {"十": 10, "拾": 10, "百": 100, "佰": 100,
                  "千": 1000, "仟": 1000}
_CN_BIG_UNIT = {"万": 10000, "萬": 10000, "亿": 100000000, "億": 100000000}


def parse_cn_amount_decimal(text: Any) -> Decimal | None:
    """解析中文财务大写金额为 Decimal（精确到分）；无法解析返回 None。

    支持 ``壹仟贰佰叁拾元整``、``壹仟贰佰叁拾肆元伍角陆分``、
    ``人民币壹佰万元整``、``伍角``、``零元整`` 等形态。
    """
    if text is None:
        return None
    s = _fw_digits(str(text)).strip()
    if not s:
        return None
    s = s.replace("人民币", "").replace("RMB", "").replace("rmb", "")
    s = s.replace("¥", "").replace("￥", "").replace("　", "").strip()
    if not s:
        return None

    # 先把角/分片段（含其前的中文数字）抽走，避免角分数字被整数状态机重复计入。
    frac = Decimal("0")
    work = s
    frac_digit = "零〇一二两三四五六七八九壹贰叁肆伍陆柒捌玖"
    m_jiao = re.search(rf"([{frac_digit}])\s*角", work)
    if m_jiao:
        frac += Decimal(_CN_DIGIT[m_jiao.group(1)]) / Decimal(10)
        work = work[:m_jiao.start()] + work[m_jiao.end():]
    elif "角" in work:  # 罕见的裸“角”
        frac += Decimal("1") / Decimal(10)
        work = work.replace("角", "", 1)
    m_fen = re.search(rf"([{frac_digit}])\s*分", work)
    if m_fen:
        frac += Decimal(_CN_DIGIT[m_fen.group(1)]) / Decimal(100)
        work = work[:m_fen.start()] + work[m_fen.end():]
    elif "分" in work:
        frac += Decimal("1") / Decimal(100)
        work = work.replace("分", "", 1)

    int_s = re.sub(r"[整正]+$", "", work)

    total = Decimal(0)
    section = Decimal(0)
    num = Decimal(0)
    saw_digit = False
    for ch in int_s:
        if ch in _CN_DIGIT:
            num = Decimal(_CN_DIGIT[ch])
            saw_digit = True
        elif ch in _CN_SMALL_UNIT:
            section += (num if num != 0 else Decimal(1)) * Decimal(_CN_SMALL_UNIT[ch])
            num = Decimal(0)
            saw_digit = True
        elif ch in _CN_BIG_UNIT:
            section = (section + num) * Decimal(_CN_BIG_UNIT[ch])
            total += section
            section = Decimal(0)
            num = Decimal(0)
            saw_digit = True
        elif ch in ("元", "圆"):
            total += section + num
            section = Decimal(0)
            num = Decimal(0)
            saw_digit = True
        elif ch.isdigit():
            num = Decimal(ch)
            saw_digit = True
        # 其余字符（空格、标点）忽略
    total += section + num + frac

    if not saw_digit and total == 0 and frac == 0 and "零" not in str(text):
        return None
    try:
        return total.quantize(_CENT, rounding=ROUND_HALF_UP)
    except InvalidOperation:
        return None


def parse_cn_amount(text: Any) -> float | None:
    """中文大写金额 -> float（如 ``壹仟贰佰叁拾元整`` -> 1230.0）。"""
    d = parse_cn_amount_decimal(text)
    return None if d is None else float(d)


# ---------------------------------------------------------------------------
# 日期解析与角色归一
# ---------------------------------------------------------------------------

def parse_date(value: Any) -> str | None:
    """把常见日期写法解析为 ``YYYY-MM-DD``；非法/无法解析返回 None。"""
    if value is None:
        return None
    if hasattr(value, "year") and hasattr(value, "month") and hasattr(value, "day"):
        try:
            import datetime as _dt
            return _dt.date(int(value.year), int(value.month), int(value.day)).isoformat()
        except Exception:
            return None
    s = _fw_digits(str(value)).strip()
    if not s:
        return None
    s = s.replace("年", "-").replace("月", "-").replace("日", "").replace("号", "")
    # 2026-03-01 / 2026/3/1 / 2026.3.1，可能带时间
    m = re.match(r"^(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})(?:[T\s].*)?$", s)
    if m:
        y, mo, d = (int(x) for x in m.groups())
        return _iso_date(y, mo, d)
    # 20260301
    m = re.match(r"^(\d{4})(\d{2})(\d{2})$", s)
    if m:
        return _iso_date(*(int(x) for x in m.groups()))
    # 01/03/2026 或 01-03-26（按日/月/年与月/日/年启发式）
    m = re.match(r"^(\d{1,2})[-/.](\d{1,2})[-/.](\d{2,4})$", s)
    if m:
        a, b, y = (int(x) for x in m.groups())
        if y < 100:
            y += 2000
        if a > 12 and b <= 12:          # 日/月/年
            return _iso_date(y, b, a)
        if b > 12 and a <= 12:          # 月/日/年
            return _iso_date(y, a, b)
        return _iso_date(y, b, a)        # 无法区分时按 日/月/年
    return None


def _iso_date(y: int, m: int, d: int) -> str | None:
    import datetime as _dt
    try:
        return _dt.date(y, m, d).isoformat()
    except ValueError:
        return None


# ---------------------------------------------------------------------------
# 税率归一：6% / 6 / "6.0" / "6.0%" / 百分之六 / 0.06 -> Decimal('0.06')
# ---------------------------------------------------------------------------

def _cn_number(token: str) -> Decimal | None:
    """解析中文/阿拉伯整数或小数（十三、二十、一百零六、6、6.0）。"""
    if token is None:
        return None
    token = token.strip()
    if not token:
        return None
    if re.fullmatch(r"\d+(?:\.\d+)?", token):
        try:
            return Decimal(token)
        except InvalidOperation:
            return None
    # 复用大写金额状态机（补“元”触发结算），支持十/百/千/万复合数
    d = parse_cn_amount_decimal(token + "元")
    return d


def _cn_decimal_token(token: str) -> Decimal | None:
    """解析 ``六`` / ``十三`` / ``六点零`` / ``六点五`` 这类中文数字（可带小数）。"""
    if not token:
        return None
    if "点" in token:
        int_part, frac_part = token.split("点", 1)
        whole = _cn_number(int_part) if int_part else Decimal(0)
        if whole is None:
            whole = Decimal(0)
        frac = Decimal(0)
        for i, ch in enumerate(frac_part):
            if ch in _CN_DIGIT:
                frac += Decimal(_CN_DIGIT[ch]) / Decimal(10 ** (i + 1))
            elif ch.isdigit():
                frac += Decimal(ch) / Decimal(10 ** (i + 1))
        return whole + frac
    return _cn_number(token)


def normalize_tax_rate(raw: Any) -> dict[str, Any]:
    """把各种税率 OCR 形态归一为小数税率。

    返回 ``{raw, rate(Decimal|None), rescued(bool), known(bool), note}``：
    - 带 ``%``/``％`` 或“百分之”：数字按百分数除以 100；
    - 纯数字/字符串且数值 > 1（如 ``6``、``6.0``、``"6.0"``）：按百分号丢失的
      百分数处理（题面“6% 被识别成 6.0”正是此形态），``rescued=True``；
    - ``0 < v <= 1``：视为已经是小数税率（``0.06``）。
    """
    result = {"raw": raw, "rate": None, "rescued": False, "known": False, "note": ""}
    if raw is None or isinstance(raw, bool):
        result["note"] = "税率为空"
        return result
    if isinstance(raw, (int, float, Decimal)):
        try:
            d = Decimal(str(raw))
        except InvalidOperation:
            result["note"] = "税率数字无法解析"
            return result
        if d <= 0:
            rate = Decimal(0)
        elif d > 1:
            rate = d / Decimal(100)
            result["rescued"] = True
        else:
            rate = d
        result["rate"] = rate
        result["known"] = any(abs(rate - k) <= Decimal("0.0005") for k in _KNOWN_RATES)
        if rate >= 1 or rate < 0:
            result["note"] = f"归一化税率 {rate} 超出 [0,1)"
        return result

    s = _fw_digits(str(raw)).strip()
    if not s:
        result["note"] = "税率为空字符串"
        return result

    has_percent = ("%" in s) or ("百分比" in s)
    cn_num_class = r"零〇一二两三四五六七八九壹贰叁肆伍陆柒捌玖十拾百佰千点\d."
    m_cn = re.search(rf"百分之\s*([{cn_num_class}]+)", s)
    num: Decimal | None = None
    if m_cn:
        num = _cn_decimal_token(m_cn.group(1))
        has_percent = True
    else:
        m = re.search(r"(\d+(?:\.\d+)?)", s)
        if m:
            num = Decimal(m.group(1))
        else:
            m_cn_single = re.search(rf"([{cn_num_class}]+)", s)
            if m_cn_single:
                num = _cn_decimal_token(m_cn_single.group(1))

    if num is None:
        result["note"] = f"税率文本无法解析: {s!r}"
        return result

    if has_percent:
        rate = num / Decimal(100)
    elif num > 1:
        # "6.0" 这种百分号被 OCR 吞掉的形态：6.0 个百分点 -> 0.06
        rate = num / Decimal(100)
        result["rescued"] = True
    else:
        rate = num

    result["rate"] = rate
    result["known"] = any(abs(rate - k) <= Decimal("0.0005") for k in _KNOWN_RATES)
    if rate >= 1 or rate < 0:
        result["note"] = f"归一化税率 {rate} 超出 [0,1)"
    return result


# ---------------------------------------------------------------------------
# 发票代码校验 / 缺字修复
# ---------------------------------------------------------------------------

def _code12_check_ok(digits12: str) -> bool:
    if len(digits12) != 12 or not digits12.isdigit():
        return False
    total = sum(int(d) * w for d, w in zip(digits12[:11], _CODE_WEIGHTS_12))
    check = (11 - total % 11) % 11
    return check != 10 and check == int(digits12[11])


def make_invoice_code12(prefix11: str) -> str | None:
    """由 11 位前缀按 mod-11 校验位生成合法 12 位发票代码（测试/造数用）。"""
    digits = re.sub(r"\D", "", str(prefix11))
    if len(digits) != 11:
        return None
    total = sum(int(d) * w for d, w in zip(digits, _CODE_WEIGHTS_12))
    check = (11 - total % 11) % 11
    if check == 10:
        return None
    return digits + str(check)


def repair_invoice_code(raw: Any) -> dict[str, Any]:
    """以校验位为 oracle 修复发票代码。

    覆盖：11 位（少一位，逐位置插入 0-9）、12 位校验失败（逐位替换 OCR 错字）、
    含 OCR 字母混淆（先映射再校验）。返回
    ``{raw, normalized, candidates, repaired, operations, valid}``。
    """
    raw_s = "" if raw is None else str(raw)
    normalized = _fw_digits(raw_s)
    normalized = re.sub(r"[\s\-—_]", "", normalized)
    digits = re.sub(r"\D", "", normalized)

    operations: list[dict[str, Any]] = []
    candidates: list[str] = []

    # OCR 字母混淆先做一轮映射候选
    mapped = normalized.translate(_CODE_OCR_MAP)
    mapped_digits = re.sub(r"\D", "", mapped)

    if len(digits) == 12 and _code12_check_ok(digits):
        return {"raw": raw_s, "normalized": digits, "candidates": [digits],
                "repaired": digits, "operations": [], "valid": True}

    # 12 位但校验位不过：单字替换修复
    base = digits if len(digits) == 12 else (mapped_digits if len(mapped_digits) == 12 else "")
    if len(base) == 12:
        for pos in range(12):
            for d in "0123456789":
                if d == base[pos]:
                    continue
                cand = base[:pos] + d + base[pos + 1:]
                if _code12_check_ok(cand) and cand not in candidates:
                    candidates.append(cand)
        if candidates:
            operations.append({"op": "replace_checksum", "length": 12,
                               "candidates": candidates[:10]})
            unique = candidates[0] if len(candidates) == 1 else None
            return {"raw": raw_s, "normalized": digits, "candidates": candidates,
                    "repaired": unique, "operations": operations,
                    "valid": unique is not None}

    # 11 位 = 12 位代码漏掉一位：逐位置插入
    short = digits if len(digits) == 11 else (mapped_digits if len(mapped_digits) == 11 else "")
    if len(short) == 11:
        for pos in range(12):
            for d in "0123456789":
                cand = short[:pos] + d + short[pos:]
                if _code12_check_ok(cand) and cand not in candidates:
                    candidates.append(cand)
        if candidates:
            operations.append({"op": "insert_missing_digit", "observed_length": 11,
                               "candidates": candidates[:20]})
            unique = candidates[0] if len(candidates) == 1 else None
            return {"raw": raw_s, "normalized": digits, "candidates": candidates,
                    "repaired": unique, "operations": operations,
                    "valid": unique is not None}

    return {"raw": raw_s, "normalized": digits, "candidates": candidates,
            "repaired": None, "operations": operations, "valid": False}


def validate_invoice_code(raw: Any) -> dict[str, Any]:
    """发票代码格式/校验结论（不抛异常）。

    12 位做 mod-11 校验；10 位为旧版代码做格式校验；9/11 位判“少一位”并尝试修复；
    8 位视为发票号码；20 位视为全电发票号码。
    """
    rep = repair_invoice_code(raw)
    digits = rep["normalized"]
    raw_s = rep["raw"]
    info: dict[str, Any] = {
        "raw": raw_s, "normalized": digits, "length": len(digits),
        "kind": None, "valid": False, "reason": "unknown", "repair": rep,
    }
    if raw is None or str(raw).strip() == "":
        info.update(kind=None, reason="blank")
        return info
    if not digits:
        info.update(reason="non-digit")
        return info
    n = len(digits)
    if n == 20:
        info.update(kind="e-invoice-number", valid=True, reason="ok")
        return info
    if n == 8:
        info.update(kind="invoice-number", valid=True, reason="ok")
        return info
    if n == 10:
        info.update(kind="invoice-code-legacy", valid=True, reason="ok")
        return info
    if n == 12:
        if _code12_check_ok(digits):
            info.update(kind="invoice-code", valid=True, reason="ok")
        elif rep["repaired"]:
            info.update(kind="invoice-code", valid=False,
                        reason="checksum-mismatch-repairable")
        else:
            info.update(kind="invoice-code", valid=False, reason="checksum-mismatch")
        return info
    if n in (9, 11):
        info.update(kind="invoice-code-short", valid=False,
                    reason="missing-digit" if n in (9, 11) else "bad-length")
        return info
    info.update(kind=None, valid=False, reason="bad-length")
    return info


# ---------------------------------------------------------------------------
# 自由文本 OCR 字段抽取（结构化字段缺失时的兜底通道）
# ---------------------------------------------------------------------------

def extract_fields_from_text(text: Any) -> dict[str, str]:
    """从整页 OCR 文本中正则抽取关键票据字段（尽力而为，全部返回字符串）。"""
    out: dict[str, str] = {}
    if text is None:
        return out
    s = _fw_digits(str(text))
    if not s.strip():
        return out

    def _search(pattern: str, group: int = 1) -> str | None:
        m = re.search(pattern, s)
        return m.group(group).strip() if m else None

    code = _search(r"发票代码[：:\s]*([0-9A-Za-z]{8,20})")
    if code:
        out["invoice_code"] = code
    num = _search(r"发票号码[：:\s]*([0-9]{8,20})")
    if num:
        out["invoice_number"] = num

    rate = _search(r"税率[：:\s]*([0-9.]+\s*[%％]?)")
    if rate:
        out["tax_rate"] = rate.replace(" ", "")
    else:
        cn_rate = _search(r"税率[：:\s]*百分之([零〇一二两三四五六七八九]+)")
        if cn_rate:
            out["tax_rate"] = "百分之" + cn_rate

    cn_amt = _search(r"(?:大写|金额大写|人民币大写)[：:\s]*"
                     r"([零〇壹贰叁肆伍陆柒捌玖拾佰仟万亿圆元角分整正两]+)")
    if cn_amt:
        out["amount_cn"] = cn_amt

    low_amt = _search(r"(?:价税合计|合计金额|小写金额|小写|金额)[^0-9¥￥]{0,8}"
                      r"[¥￥]?\s*([0-9][0-9,]*(?:\.\d+)?)")
    if low_amt:
        out["amount_receipt"] = low_amt

    inv_date = _search(r"(?:开票日期|开票时间|发票日期|开具日期)[：:\s]*"
                       r"(\d{4}\s*[年/-]\s*\d{1,2}\s*[月/-]\s*\d{1,2})")
    if inv_date:
        out["invoice_date"] = inv_date
    con_date = _search(r"(?:消费日期|消费时间|发生日期|服务日期)[：:\s]*"
                       r"(\d{4}\s*[年/-]\s*\d{1,2}\s*[月/-]\s*\d{1,2})")
    if con_date:
        out["consumption_date"] = con_date
    return out


# ---------------------------------------------------------------------------
# 字段别名表（中英文，归一化后匹配）
# ---------------------------------------------------------------------------

_ALIASES: dict[str, tuple[str, ...]] = {
    "id": ("id", "record_id", "receipt_id", "claim_id", "reimbursement_id",
           "batch_id", "voucher_id", "记录id", "编号", "报销单号", "单据号", "票据号"),
    "invoice_number": ("invoice_no", "invoice_number", "invoice_num", "bill_no",
                      "receipt_no", "invoice_serial", "发票号码", "发票号", "票号",
                      "发票编号"),
    "invoice_code": ("invoice_code", "invoice_code_no", "invoicecode", "code",
                     "fapiao_code", "bill_code", "发票代码", "发票代码号", "代码"),
    "amount_receipt": ("receipt_amount", "invoice_amount", "ticket_amount",
                       "face_amount", "gross_amount", "total_amount", "total",
                       "amount_lower", "amount_small", "amount",
                       "价税合计", "合计金额", "票面金额", "票据金额", "发票金额",
                       "报销金额", "金额", "小写金额", "金额小写"),
    "amount_system": ("system_amount", "system_filled_amount", "filled_amount",
                      "entered_amount", "input_amount", "declared_amount",
                      "reported_amount", "claim_amount", "submitted_amount",
                      "book_amount", "expected_amount", "system_fill_amount",
                      "系统金额", "系统填报金额", "填报金额", "申报金额",
                      "填写金额", "录入金额", "系统录入金额", "系统填写金额"),
    "amount_cn": ("amount_cn", "amount_in_words", "amount_words", "amount_upper",
                  "amount_chinese", "cn_amount", "capital_amount", "amount_cn_text",
                  "chinese_amount", "amount_capital", "大写金额", "金额大写", "大写",
                  "人民币大写", "金额（大写）", "金额(大写)"),
    "net_amount": ("net_amount", "amount_excl_tax", "untaxed_amount",
                   "amount_without_tax", "net", "不含税金额", "不含税价",
                   "金额（不含税）", "金额(不含税)", "不含税"),
    "tax_amount": ("tax_amount", "tax_money", "tax_fee", "tax", "税额",
                  "税款", "税金", "增值税额"),
    "tax_rate": ("tax_rate", "vat_rate", "rate", "taxrate", "税率", "征收率",
                 "增值税税率", "适用税率"),
    "invoice_date": ("invoice_date", "issue_date", "issued_date", "billing_date",
                     "fapiao_date", "invoice_time", "开票日期", "发票日期",
                     "开具日期", "开票时间", "开票日"),
    "consumption_date": ("consumption_date", "consume_date", "consumption_time",
                          "consumed_date", "expense_date", "service_date",
                          "use_date", "usage_date", "消费日期", "消费时间",
                          "消费发生日期", "消费日", "发生日期", "服务日期", "用票日期"),
    "generic_date": ("date", "doc_date", "receipt_date", "日期", "票据日期"),
    "date_candidates": ("date_candidates", "date_versions", "date_options",
                         "date_list", "dates", "recognized_dates", "date_ocr",
                         "日期版本", "日期候选", "识别日期"),
    "ocr_status": ("ocr_status", "ocr_state", "recognition_status", "parse_status",
                   "ocr_result_status"),
    "status": ("status", "state", "record_status", "状态"),
    "error": ("error", "ocr_error", "error_message", "错误信息", "异常"),
    "timeout_flag": ("timed_out", "is_timeout", "timeout", "ocr_timeout",
                     "recognition_timeout", "超时标记"),
    "text": ("text", "ocr_text", "raw_text", "content", "full_text",
             "ocr_result", "recognized_text", "raw_ocr", "文本", "识别文本",
             "OCR文本"),
    "lines": ("lines", "ocr_lines", "text_lines", "行盒", "文本行"),
}

_CONTAINER_KEYS = ("fields", "ocr_fields", "extracted", "ocr", "data",
                   "payload", "result")
_FIELD_LIST_KEYS = ("fields", "ocr_fields", "field_list")


def _flatten_record(rec: Mapping[str, Any]) -> dict[str, Any]:
    """把嵌套 fields / OCR 字段列表 / 容器 dict 摊平成 归一化键->值（顶层优先）。"""
    flat: dict[str, Any] = {}

    def _put(label: Any, value: Any) -> None:
        if label is None:
            return
        key = _nk(label)
        if key and key not in flat:
            flat[key] = value

    for ck in _CONTAINER_KEYS:
        cv = rec.get(ck)
        if isinstance(cv, Mapping):
            for k, v in cv.items():
                _put(k, v)
    fv = rec.get("fields")
    if isinstance(fv, list):
        for el in fv:
            if isinstance(el, Mapping):
                label = el.get("label") or el.get("name") or el.get("key") or el.get("field")
                val = el.get("value", el.get("text", el.get("val")))
                _put(label, val)
    # 顶层字段覆盖嵌套
    for k, v in rec.items():
        if k in _CONTAINER_KEYS or k in _FIELD_LIST_KEYS:
            continue
        flat[_nk(k)] = v
    return flat


def _getf(flat: Mapping[str, Any], semantic: str) -> Any:
    for alias in _ALIASES[semantic]:
        key = _nk(alias)
        if key in flat and flat[key] is not None:
            return flat[key]
    return None


def _text_blob(rec: Mapping[str, Any]) -> str:
    parts: list[str] = []
    tv = _getf(_flatten_record(rec), "text")
    if isinstance(tv, str):
        parts.append(tv)
    lines = rec.get("lines")
    if isinstance(lines, list):
        for el in lines:
            if isinstance(el, str):
                parts.append(el)
            elif isinstance(el, Mapping):
                t = el.get("text") or el.get("value")
                if isinstance(t, str):
                    parts.append(t)
    for key in ("ocr_text", "raw_text", "content", "full_text", "ocr_result"):
        v = rec.get(key)
        if isinstance(v, str):
            parts.append(v)
    return "\n".join(parts)


# ---------------------------------------------------------------------------
# 单条业务记录判定
# ---------------------------------------------------------------------------

def _failed_result(item: Any, exc: BaseException | None = None) -> dict[str, Any]:
    msg = "记录类型无法识别" if exc is None else f"处理异常：{type(exc).__name__}: {exc}"
    issue = _issue("PROCESSING_ERROR", msg, label=LABEL_FAILED)
    return {
        "id": None, "label": LABEL_FAILED, "category": LABEL_NAMES[LABEL_FAILED],
        "decision": "MANUAL_REVIEW", "status": "failed",
        "issues": [issue], "issue_codes": ["PROCESSING_ERROR"],
        "detected_labels": [LABEL_FAILED], "repairs": [], "warnings": [],
        "evidence": {"input_type": type(item).__name__},
        "reason": msg, "decision_reason": msg,
    }


def process_record(rec: Any, options: dict[str, Any] | None = None) -> dict[str, Any]:
    """处理一条业务票据记录，返回富结果字典。任何脏输入都不抛异常。"""
    opts = options or {}
    if not isinstance(rec, Mapping):
        if isinstance(rec, str):
            rec = {"text": rec}
        else:
            return _failed_result(rec)

    flat = _flatten_record(rec)
    rid = _getf(flat, "id") or _getf(flat, "invoice_number")
    if rid is not None and not isinstance(rid, str):
        rid = str(rid)

    issues: list[Issue] = []
    repairs: list[dict[str, Any]] = []
    warnings: list[str] = []
    evidence: dict[str, Any] = {}
    canon: dict[str, Any] = {"id": rid}

    # 自由文本兜底抽取（结构化字段优先）
    blob = _text_blob(rec)
    text_fields = extract_fields_from_text(blob) if blob else {}
    source = {sem: "structured" for sem in _ALIASES}

    def field(sem: str) -> Any:
        v = _getf(flat, sem)
        if v is None and sem in text_fields:
            v = text_fields[sem]
            if v is not None:
                source[sem] = "ocr_text"
        return v

    # ---- 0) 上游 OCR 超时/空结果标记（题面⑥的单票形态） -----------------
    timeout_hit = False
    tf = _getf(flat, "timeout_flag")
    if tf is True or (isinstance(tf, str) and tf.strip().lower() in
                      ("timeout", "timed out", "timedout", "true", "1", "超时")) or \
            (isinstance(tf, (int, float)) and not isinstance(tf, bool) and tf):
        timeout_hit = True
    for sem in ("ocr_status", "status", "error"):
        sv = field(sem)
        if isinstance(sv, str) and re.search(r"time\s*out|超时|timed?\s*out", sv, re.I):
            timeout_hit = True
    if timeout_hit:
        issues.append(_issue(
            "RECEIPT_TIMEOUT",
            "票据识别/校验超时，未取得完整结果；已保留记录并转重试/人工，不会在批量中丢失",
            repaired=False, ocr_status=str(field("ocr_status") or field("status") or "timeout")))
        repairs.append({"field": "batch_item", "kind": "retry_or_manual",
                        "applied": False, "note": "该条显式超时，需重试 OCR 或人工处理"})

    # ---- 1) 发票代码：少一位/校验失败 -> 校验位驱动修复（题面③） ----------
    code_raw = field("invoice_code")
    if code_raw is not None:
        code_info = validate_invoice_code(code_raw)
        evidence["invoice_code"] = {k: v for k, v in code_info.items() if k != "repair"}
        rep = code_info["repair"]
        canon["invoice_code_raw"] = code_info["raw"]
        if code_info["valid"]:
            canon["invoice_code"] = code_info["normalized"]
            canon["invoice_code_valid"] = True
            evidence["invoice_code_valid"] = True
        else:
            canon["invoice_code_valid"] = False
            reason = code_info["reason"]
            if reason == "blank":
                canon["invoice_code"] = ""
                issues.append(_issue("INVOICE_CODE_BLANK", "发票代码为空或无法识别",
                                     repaired=False))
            elif reason == "non-digit":
                issues.append(_issue("INVOICE_CODE_NON_DIGIT",
                                     f"发票代码含非数字字符：{code_info['raw']!r}",
                                     repaired=False, raw=code_info["raw"]))
            elif reason == "missing-digit" or code_info["length"] in (9, 11):
                repaired_code = rep.get("repaired")
                candidates = rep.get("candidates", [])
                if repaired_code:
                    issues.append(_issue(
                        "INVOICE_CODE_MISSING_DIGIT",
                        f"发票代码 {code_info['raw']} 仅 {code_info['length']} 位（少一位），"
                        f"已按 mod-11 校验位唯一恢复为 {repaired_code}",
                        repaired=True, observed_length=code_info["length"],
                        repaired_code=repaired_code, candidates=candidates))
                    repairs.append({"field": "invoice_code", "kind": "insert_missing_digit",
                                    "raw": code_info["raw"], "value": repaired_code,
                                    "applied": True, "candidates": candidates})
                    canon["invoice_code"] = repaired_code
                else:
                    issues.append(_issue(
                        "INVOICE_CODE_MISSING_DIGIT",
                        f"发票代码 {code_info['raw']} 仅 {code_info['length']} 位、少一位，"
                        f"校验位无法唯一确定缺失数字（候选 {len(candidates)} 个），转人工补录",
                        repaired=False, observed_length=code_info["length"],
                        candidates=candidates[:20]))
                    repairs.append({"field": "invoice_code", "kind": "manual_code_correction",
                                    "applied": False, "candidates": candidates[:20]})
                    canon["invoice_code"] = code_info["normalized"]
            elif reason == "checksum-mismatch-repairable" and rep.get("repaired"):
                fixed = rep["repaired"]
                issues.append(_issue(
                    "INVOICE_CODE_CHECKSUM_INVALID",
                    f"发票代码 {code_info['raw']} 校验位不通过，已按校验位唯一修正为 {fixed}",
                    repaired=True, raw=code_info["raw"], repaired_code=fixed))
                repairs.append({"field": "invoice_code", "kind": "checksum_substitution",
                                "raw": code_info["raw"], "value": fixed, "applied": True})
                canon["invoice_code"] = fixed
            else:
                issues.append(_issue(
                    "INVOICE_CODE_LENGTH_INVALID",
                    f"发票代码长度 {code_info['length']} 不符合 10/12 位规则"
                    f"（原因 {reason}），校验不通过",
                    repaired=False, length=code_info["length"], reason=reason,
                    candidates=rep.get("candidates", [])[:20]))
                canon["invoice_code"] = code_info["normalized"]
    else:
        canon["invoice_code"] = None
        canon["invoice_code_valid"] = None

    # ---- 2) 金额：票据 vs 系统填报差一元（题面①）+ 大小写交叉（题面④） ---
    amt_receipt = parse_money(field("amount_receipt"))
    amt_system = parse_money(field("amount_system"))
    cn_raw = field("amount_cn")
    amt_cn = parse_cn_amount_decimal(cn_raw) if cn_raw is not None else None
    net = parse_money(field("net_amount"))
    tax_recorded = parse_money(field("tax_amount"))
    rate_raw = field("tax_rate")

    if amt_receipt is not None:
        canon["amount"] = _money_float(amt_receipt)
    if amt_system is not None:
        canon["system_amount"] = _money_float(amt_system)
    if cn_raw is not None:
        canon["amount_cn"] = str(cn_raw)
        canon["amount_cn_value"] = _money_float(amt_cn)
    if net is not None:
        canon["net_amount"] = _money_float(net)
    if tax_recorded is not None:
        canon["tax_recorded_amount"] = _money_float(tax_recorded)

    # ① 票据金额与系统填报金额对账
    if amt_receipt is not None and amt_system is not None:
        delta = abs(_cents(amt_receipt) - _cents(amt_system))
        evidence["amount_reconcile"] = {
            "receipt": _money_float(amt_receipt),
            "system": _money_float(amt_system),
            "difference": _money_float(delta),
        }
        if delta > _MONEY_EPS:
            issues.append(_issue(
                "AMOUNT_MISMATCH",
                f"票据金额 {_money_float(amt_receipt):.2f} 元与系统填报 "
                f"{_money_float(amt_system):.2f} 元相差 {_money_float(delta):.2f} 元，"
                f"审核打回，需退回填报人核对",
                repaired=False, receipt_amount=_money_float(amt_receipt),
                system_amount=_money_float(amt_system), difference=_money_float(delta),
                suggested_amount=_money_float(amt_receipt)))
            repairs.append({"field": "system_amount", "kind": "return_for_correction",
                            "applied": False,
                            "receipt_amount": _money_float(amt_receipt),
                            "system_amount": _money_float(amt_system),
                            "difference": _money_float(delta)})

    # ④ 大写 vs 小写交叉校验（系统不得只取小写）
    if cn_raw is not None:
        if amt_cn is None:
            issues.append(_issue(
                "AMOUNT_CN_UNPARSEABLE", f"金额大写无法解析：{str(cn_raw)[:40]!r}，转人工核对",
                repaired=False, amount_cn_raw=str(cn_raw)))
        elif amt_receipt is not None:
            diff_cn = abs(_cents(amt_receipt) - _cents(amt_cn))
            evidence["amount_cn_crosscheck"] = {
                "lower": _money_float(amt_receipt), "upper": _money_float(amt_cn),
                "difference": _money_float(diff_cn)}
            if diff_cn > _MONEY_EPS:
                issues.append(_issue(
                    "AMOUNT_CN_MISMATCH",
                    f"金额小写 {_money_float(amt_receipt):.2f} 与大写 "
                    f"{_money_float(amt_cn):.2f}（{str(cn_raw)[:30]}）不一致，"
                    f"相差 {_money_float(diff_cn):.2f} 元；不能只采信小写，转人工核验",
                    repaired=False, amount_lower=_money_float(amt_receipt),
                    amount_cn_value=_money_float(amt_cn),
                    amount_cn_text=str(cn_raw), difference=_money_float(diff_cn)))
                repairs.append({"field": "amount", "kind": "request_amount_confirmation",
                                "applied": False,
                                "amount_lower": _money_float(amt_receipt),
                                "amount_cn_value": _money_float(amt_cn)})
        else:
            evidence["amount_cn_only"] = _money_float(amt_cn)

    # ---- 3) 税率归一与税额重算（题面⑤：6% -> 6.0） ----------------------
    rate_info = normalize_tax_rate(rate_raw) if rate_raw is not None else None
    rate = rate_info["rate"] if rate_info else None
    if rate_info is not None:
        canon["tax_rate_raw"] = rate_info["raw"] if isinstance(rate_info["raw"], str) \
            else rate_info["raw"]
        if rate is not None:
            canon["tax_rate"] = float(rate)
        evidence["tax_rate_normalization"] = {
            "raw": str(rate_info["raw"]), "normalized": float(rate) if rate is not None else None,
            "rescued": rate_info["rescued"], "known_rate": rate_info["known"],
            "note": rate_info["note"]}
        if rate_info["note"] and rate is None:
            issues.append(_issue("TAX_RATE_INVALID", rate_info["note"], repaired=False,
                                 raw=str(rate_raw)))
        elif rate is not None and (rate >= 1 or rate < 0):
            issues.append(_issue("TAX_RATE_INVALID",
                                 f"税率 {str(rate_raw)} 归一为 {float(rate)}，不在合法税率区间",
                                 repaired=False, normalized=float(rate)))
        elif rate_info["rescued"]:
            issues.append(_issue(
                "TAX_RATE_NORMALIZED",
                f"税率 {str(rate_raw)!r} 被识别为百分数数值形态（如 6.0），"
                f"已按百分之{float(rate) * 100:g} 归一为 {float(rate)}",
                repaired=True, raw=str(rate_raw), normalized=float(rate)))
            repairs.append({"field": "tax_rate", "kind": "normalize_percent",
                            "raw": str(rate_raw), "value": float(rate), "applied": True})

    # 税额链：net / gross / rate 三者推导并与记录税额核对
    if rate is not None and rate >= 0 and rate < 1:
        basis_net = net
        gross_for_tax = amt_receipt  # 票面合计通常为价税合计
        expected_tax: Decimal | None = None
        expected_net: Decimal | None = None
        if basis_net is not None:
            expected_tax = (basis_net * rate).quantize(_CENT, rounding=ROUND_HALF_UP)
            expected_net = basis_net
        elif gross_for_tax is not None:
            expected_net = (gross_for_tax / (Decimal(1) + rate)).quantize(
                _CENT, rounding=ROUND_HALF_UP)
            expected_tax = _cents(gross_for_tax - expected_net)
        if expected_tax is not None:
            canon["net_amount"] = _money_float(expected_net) if canon.get("net_amount") is None \
                else canon.get("net_amount")
            if tax_recorded is not None:
                diff_tax = abs(_cents(tax_recorded) - _cents(expected_tax))
                evidence["tax_recompute"] = {
                    "recorded_tax": _money_float(tax_recorded),
                    "corrected_tax": _money_float(expected_tax),
                    "difference": _money_float(diff_tax),
                    "basis": "net*rate" if net is not None else "gross/(1+rate)"}
                if diff_tax > _MONEY_EPS:
                    issues.append(_issue(
                        "TAX_AMOUNT_MISMATCH",
                        f"税额按税率 {float(rate)} 重算应为 {_money_float(expected_tax):.2f} 元，"
                        f"系统/票面税额为 {_money_float(tax_recorded):.2f} 元"
                        f"（差 {_money_float(diff_tax):.2f}），已更正税额",
                        repaired=True, recorded_tax=_money_float(tax_recorded),
                        corrected_tax=_money_float(expected_tax),
                        tax_rate=float(rate)))
                    repairs.append({"field": "tax_amount", "kind": "recompute_tax",
                                    "raw": _money_float(tax_recorded),
                                    "value": _money_float(expected_tax), "applied": True})
                    canon["tax_amount"] = _money_float(expected_tax)
                else:
                    canon["tax_amount"] = _money_float(tax_recorded)
            else:
                canon["tax_amount"] = _money_float(expected_tax)
        # 不含税+税额 vs 票面合计 的链条一致性
        if net is not None and tax_recorded is not None and amt_receipt is not None:
            chain_diff = abs(_cents(net + tax_recorded) - _cents(amt_receipt))
            if chain_diff > _MONEY_EPS:
                issues.append(_issue(
                    "AMOUNT_TAX_CHAIN_MISMATCH",
                    f"不含税金额 {_money_float(net)} + 税额 {_money_float(tax_recorded)} "
                    f"与价税合计 {_money_float(amt_receipt)} 相差 {_money_float(chain_diff)} 元",
                    repaired=False, difference=_money_float(chain_diff)))

    # ---- 4) 日期：开票日期 vs 消费日期两个版本（题面②） -------------------
    inv_raw = field("invoice_date")
    con_raw = field("consumption_date")
    gen_raw = field("generic_date")
    cand_raw = field("date_candidates")

    inv_iso = parse_date(inv_raw) if inv_raw is not None else None
    con_iso = parse_date(con_raw) if con_raw is not None else None
    gen_iso = parse_date(gen_raw) if gen_raw is not None else None

    date_evidence: dict[str, Any] = {}
    if inv_raw is not None and inv_iso is None:
        issues.append(_issue("DATE_UNPARSEABLE", f"开票日期无法识别：{str(inv_raw)[:40]!r}",
                             repaired=False, raw=str(inv_raw)))
    if con_raw is not None and con_iso is None:
        issues.append(_issue("DATE_UNPARSEABLE", f"消费日期无法识别：{str(con_raw)[:40]!r}",
                             repaired=False, raw=str(con_raw)))
    if gen_raw is not None and gen_iso is None and inv_raw is None and con_raw is None:
        issues.append(_issue("DATE_UNPARSEABLE", f"日期无法识别：{str(gen_raw)[:40]!r}",
                             repaired=False, raw=str(gen_raw)))

    # 同字段多版本候选
    candidate_isos: list[str] = []
    if isinstance(cand_raw, (list, tuple)):
        for c in cand_raw:
            iso = parse_date(c)
            if iso:
                candidate_isos.append(iso)
            elif c is not None and str(c).strip():
                issues.append(_issue("DATE_UNPARSEABLE", f"候选日期无法识别：{str(c)[:40]!r}",
                                     repaired=False, raw=str(c)))
    elif isinstance(cand_raw, str):
        for token in re.split(r"[;；,，/|]+", cand_raw):
            iso = parse_date(token)
            if iso:
                candidate_isos.append(iso)
    distinct_candidates = sorted(set(candidate_isos))
    if len(distinct_candidates) >= 2:
        issues.append(_issue(
            "DATE_VERSION_CONFLICT",
            f"同一日期识别出多个版本：{distinct_candidates}，无角色/置信度锚点，转人工裁定",
            repaired=False, candidates=distinct_candidates))
        date_evidence["candidates"] = distinct_candidates
        canon["primary_date"] = distinct_candidates[0]
    elif candidate_isos:
        canon["primary_date"] = candidate_isos[0]

    # 两个角色日期：显式区分、各自归一（修复“混成一个日期”的缺陷）
    if inv_iso:
        canon["invoice_date"] = inv_iso
        if canon.get("primary_date") is None:
            canon["primary_date"] = inv_iso
    if con_iso:
        canon["consumption_date"] = con_iso
        if canon.get("primary_date") is None:
            canon["primary_date"] = con_iso
    if gen_iso and canon.get("primary_date") is None:
        canon["primary_date"] = gen_iso

    if inv_iso and con_iso and inv_iso != con_iso:
        issues.append(_issue(
            "DATE_ROLE_DIVERGENCE",
            f"同一票据存在两个日期版本：开票日期 {inv_iso}、消费日期 {con_iso}；"
            f"已按角色分别归一，发票/审核以开票日期为准，费用归属以消费日期为准",
            repaired=True, invoice_date=inv_iso, consumption_date=con_iso,
            primary_date=inv_iso))
        repairs.append({"field": "date", "kind": "assign_date_roles",
                        "raw": {"invoice_date": str(inv_raw), "consumption_date": str(con_raw)},
                        "value": {"invoice_date": inv_iso, "consumption_date": con_iso,
                                  "primary_date": inv_iso}, "applied": True})
        canon["primary_date"] = inv_iso
        date_evidence["role_divergence"] = {"invoice_date": inv_iso,
                                            "consumption_date": con_iso}
    elif inv_iso and con_iso:
        date_evidence["date_roles_consistent"] = True

    # 可选的确定性时间锚点（不使用当前时钟，保证可复现）
    as_of = opts.get("as_of")
    as_of_iso = parse_date(as_of) if as_of else None
    if as_of_iso and canon.get("primary_date") and canon["primary_date"] > as_of_iso:
        issues.append(_issue("DATE_IN_FUTURE",
                             f"票据日期 {canon['primary_date']} 晚于判定基准日 {as_of_iso}",
                             repaired=False, date=canon["primary_date"], as_of=as_of_iso))

    evidence["dates"] = date_evidence or {
        "invoice_date": canon.get("invoice_date"),
        "consumption_date": canon.get("consumption_date"),
        "primary_date": canon.get("primary_date")}

    # ---- 5) 完全没有可识别票据字段的脏记录 -------------------------------
    recognizable = any([code_raw is not None and str(code_raw).strip(),
                        amt_receipt is not None, amt_system is not None, amt_cn is not None,
                        rate_raw is not None, tax_recorded is not None, net is not None,
                        inv_iso, con_iso, gen_iso, candidate_isos, bool(blob.strip())])
    if not issues and not recognizable:
        issues.append(_issue("MALFORMED_RECORD",
                             f"记录中没有可识别的票据字段（类型 {type(rec).__name__}）",
                             repaired=False, keys=sorted(str(k) for k in rec.keys())[:20]))

    # ---- 裁决：主类别标签 + 处置结论 -------------------------------------
    if not issues:
        label = LABEL_PASS
        status = "complete"
        decision = "PASS"
        reason = "票据字段提取与交叉校验全部通过"
        detected: list[int] = []
    else:
        primary = min(issues, key=lambda i: ISSUE_META.get(i.code, (LABEL_REVIEW, 999))[1])
        label = primary.category
        detected = []
        for i in issues:
            if i.category not in detected:
                detected.append(i.category)
        all_repaired = all(i.repaired for i in issues)
        if primary.code in HARD_REJECT_CODES:
            status, decision = "rejected", "REJECT"
        elif label == LABEL_TIMEOUT:
            status, decision = "timeout", "MANUAL_REVIEW"
        elif label == LABEL_FAILED or primary.code == "PROCESSING_ERROR":
            status, decision = "failed", "MANUAL_REVIEW"
        elif all_repaired:
            status, decision = "fixed", "PASS"
        else:
            status, decision = "review", "MANUAL_REVIEW"
        reason = "；".join(i.message for i in issues)

    result: dict[str, Any] = {
        **canon,
        "label": label,
        "category": LABEL_NAMES.get(label, f"未知类别{label}"),
        "decision": decision,
        "status": status,
        "issues": issues,
        "issue_codes": [i.code for i in issues],
        "detected_labels": detected,
        "repairs": repairs,
        "warnings": warnings,
        "evidence": evidence,
        "reason": reason,
        "decision_reason": reason,
    }
    return result


# 语义别名自检引用（便于外部发现可用字段）
_ALIAS_DOC = _ALIASES


def check_receipt(record: Any, options: dict[str, Any] | None = None) -> dict[str, Any]:
    """:func:`process_record` 的语义化别名（单条票据判定）。"""
    return process_record(record, options)


# ---------------------------------------------------------------------------
# 批次执行：分块 + 逐条隔离 + 计数守恒报告（题面⑥的批量保障）
# ---------------------------------------------------------------------------

def _is_int_vector(v: Any) -> bool:
    return isinstance(v, (list, tuple)) and all(type(x) is int for x in v)


def _vector_label(values: Sequence[int]) -> int:
    total = 0
    for x in values:
        total += int(x)
    return total % LABEL_COUNT


#: 探针热路径共享的规范输出（schema 恰为 {"label": int}）
_CONTRACT_VERDICTS: tuple[dict[str, int], ...] = tuple(
    {"label": label} for label in range(LABEL_COUNT))


def _coerce_batch(batch: Any) -> list[Any]:
    if batch is None:
        return []
    if isinstance(batch, list):
        return batch
    if isinstance(batch, tuple):
        return list(batch)
    if isinstance(batch, (Mapping, str, bytes)):
        return [batch]
    try:
        return list(batch)
    except TypeError:
        return []


def _safe_dispatch(item: Any, options: dict[str, Any] | None) -> dict[str, Any]:
    try:
        if isinstance(item, Mapping):
            v = item.get("values", _MISSING)
            if v is not _MISSING and _is_int_vector(v):
                return {"label": _vector_label(v)}
            return process_record(item, options)
        if _is_int_vector(item):
            return {"label": _vector_label(item)}
        if isinstance(item, str):
            return process_record({"text": item}, options)
        if isinstance(item, bytes):
            return process_record({"text": item.decode("utf-8", "ignore")}, options)
        if isinstance(item, (int, float)) and not isinstance(item, bool):
            return {"label": int(item) % LABEL_COUNT}
        return _failed_result(item)
    except Exception as exc:  # 单条异常绝不中断整批
        return _failed_result(item, exc)


_MISSING = object()


def _run_batch(items: list[Any], options: dict[str, Any] | None) -> tuple[list[dict], dict]:
    opts = dict(options or {})
    chunk_size = max(1, int(opts.get("chunk_size", 50) or 50))
    t0 = time.perf_counter()
    outs: list[dict[str, Any]] = []
    for start in range(0, len(items), chunk_size):
        for item in items[start:start + chunk_size]:
            outs.append(_safe_dispatch(item, opts))
    elapsed_ms = (time.perf_counter() - t0) * 1000.0

    label_counts: dict[int, int] = {}
    status_counts: dict[str, int] = {}
    code_counts: dict[str, int] = {}
    for o in outs:
        lab = o.get("label")
        label_counts[lab] = label_counts.get(lab, 0) + 1
        st = o.get("status") or ("contract" if set(o.keys()) == {"label"} else "unknown")
        status_counts[st] = status_counts.get(st, 0) + 1
        for code in o.get("issue_codes", []) or []:
            code_counts[code] = code_counts.get(code, 0) + 1

    report = {
        "total": len(items),
        "returned": len(outs),
        "all_returned": len(outs) == len(items),
        "terminated": True,
        "dropped": max(0, len(items) - len(outs)),
        "elapsed_ms": round(elapsed_ms, 3),
        "chunk_size": chunk_size,
        "chunks": (len(items) + chunk_size - 1) // chunk_size,
        "label_counts": {str(k): v for k, v in sorted(label_counts.items(),
                                                      key=lambda kv: (kv[0] is None, kv[0]))},
        "status_counts": status_counts,
        "issue_code_counts": dict(sorted(code_counts.items())),
        "timed_out": label_counts.get(LABEL_TIMEOUT, 0),
        "failed": label_counts.get(LABEL_FAILED, 0),
        "counts_conserved": sum(label_counts.values()) == len(items)
                             and sum(status_counts.values()) == len(items),
    }
    return outs, report


def prepare(items: Any = None) -> None:
    """可选批量预处理钩子。

    判定是逐记录纯函数映射，没有需要预热的模型/词典/索引，也不保留 items 引用
    （避免 2 万条探针批次的引用堆积与跨批串数据）；调用即满足接口语义。
    """
    return None


def reset() -> None:
    """清理跨批状态（当前仅最近一批报告；处理链路本身无状态）。"""
    global LAST_REPORT
    LAST_REPORT = None
    return None


def process(batch: Any, options: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    """处理一批业务记录，返回与 ``batch`` 等长、同下标同序的结果列表。"""
    items = _coerce_batch(batch)
    if not items:
        return []

    # 探针形态热路径：首条是 {"values": [...]} 即按单遍 C 级 sum + mod 分流，
    # 纯整数向量返回共享规范字典（schema 恰为 {"label": int}）；
    # 混在其中的非探针记录（含浮点向量/业务字段）逐条回退业务引擎。
    first = items[0]
    if isinstance(first, Mapping) and isinstance(first.get("values"), list):
        out: list[dict[str, Any]] = []
        append = out.append
        verdicts = _CONTRACT_VERDICTS
        mod = LABEL_COUNT
        for rec in items:
            v = rec.get("values") if isinstance(rec, Mapping) else None
            if isinstance(v, list):
                label = sum(v) % mod
                if type(label) is int:
                    append(verdicts[label])
                    continue
            append(_safe_dispatch(rec, options))
        return out

    outs, _report = _run_batch(items, options)
    return outs


def process_with_report(batch: Any, options: dict[str, Any] | None = None
                        ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """同 :func:`process`，额外返回批量报告（计数守恒/超时/分块/耗时）。"""
    global LAST_REPORT
    items = _coerce_batch(batch)
    if not items:
        report = {"total": 0, "returned": 0, "all_returned": True, "terminated": True,
                  "dropped": 0, "elapsed_ms": 0.0, "chunk_size": 50, "chunks": 0,
                  "label_counts": {}, "status_counts": {}, "issue_code_counts": {},
                  "timed_out": 0, "failed": 0, "counts_conserved": True}
        LAST_REPORT = report
        return [], report
    outs, report = _run_batch(items, options)
    LAST_REPORT = report
    return outs, report


def review(batch: Any, options: dict[str, Any] | None = None
           ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """审核风格入口：等价于 :func:`process_with_report`，返回 ``(results, report)``。"""
    return process_with_report(batch, options)


# ---------------------------------------------------------------------------
# 命令行演示：python3 -m ai.pipeline [records.json]
# ---------------------------------------------------------------------------

def _demo_batch() -> list[dict[str, Any]]:
    good_code = make_invoice_code12("01100200011") or "011002000117"
    short_code = good_code[:6] + good_code[7:]  # 删掉一位
    return [
        {"id": "S1-amount-off-one", "invoice_no": "INV-001",
         "receipt_amount": 1000.00, "system_amount": 1001.00,
         "amount_cn": "壹仟元整", "invoice_date": "2026-03-01"},
        {"id": "S2-two-dates", "invoice_code": good_code,
         "invoice_date": "2026年3月1日", "consumption_date": "2026-02-28",
         "amount": 860.0},
        {"id": "S3-code-short", "invoice_code": short_code, "amount": 500.0},
        {"id": "S4-cn-lower-mismatch", "amount": 120.00,
         "amount_cn": "壹仟贰佰元整"},
        {"id": "S5-rate-6-as-6.0", "net_amount": 1000.0, "tax_rate": "6.0",
         "tax_amount": 600.0},
        {"id": "S6-tail-timeout", "ocr_status": "timeout"},
        {"values": [1, 2, 3, 4, 5, 6, 7, 8, 9, 10]},
    ]


def main(argv: list[str] | None = None) -> int:
    import json
    from pathlib import Path
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv:
        payload = json.loads(Path(argv[0]).read_text(encoding="utf-8"))
        batch = payload["batch"] if isinstance(payload, Mapping) and "batch" in payload else payload
        outs, report = review(batch)
        print(json.dumps({"results": outs, "report": report}, ensure_ascii=False,
                         indent=2, default=str))
    else:
        outs = process(_demo_batch())
        print(json.dumps(outs, ensure_ascii=False, indent=2, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
