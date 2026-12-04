"""金额协议：把存量两种旧表示迁移到「十进制分」协议。

存量里的拨付金额有两种旧表示：

1. ``json_number``：数据库 JSON 里的数字（如 ``200000``、``12.5``），
   沿用平台既有口径「元」（见 ``app.business.BASE_FUNDING``）。
2. ``form_text``：旧表单录入的文本（如 ``"12.5万元"``、``"￥12,345.67元"``、
   ``"待定"``、``""``），单位可能写在文本里，也可能缺失或无法识别。

新协议以**整数分（amount_fen）**为唯一规范金额：1 元 = 100 分，全程用
:class:`decimal.Decimal` 精确换算，不做浮点四舍五入。

待核规则（任何一条命中都不得给出规范分额，更不能把无意义文本解释成 0 元）：

* 单位不清楚（纯数字文本且没有任何单位标记，也没有经办人确认单位）→ ``UNIT_UNCLEAR``；
* 换算到元之后小数位超过两位、无法整除到分 → ``TOO_MANY_DECIMALS``；
* 文本无法解析成金额（空串、``待定``、``暂估``、``abc`` 等）→ ``UNPARSEABLE_TEXT``；
* 负数或新版协议对象缺少可识别金额 → ``INVALID_AMOUNT``。

原始提交值始终保留在业务记录的 ``拨付金额`` 字段与对账凭单的 ``raw_amount`` 中，
本模块只做只读解析与规范换算，不修改任何存量数据。
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import Any

PROTOCOL_NAME = "decimal-fen-v1"
PROTOCOL_VERSION = 1
FEN_PER_YUAN = 100

# 核对状态
VERIFIED = "已核对"
PENDING = "待核"

# 待核原因码
REASON_EMPTY = "EMPTY_AMOUNT"
REASON_UNPARSEABLE = "UNPARSEABLE_TEXT"
REASON_UNIT_UNCLEAR = "UNIT_UNCLEAR"
REASON_TOO_MANY_DECIMALS = "TOO_MANY_DECIMALS"
REASON_INVALID = "INVALID_AMOUNT"
REASON_NEGATIVE = "NEGATIVE_AMOUNT"

# 旧表示类型
REP_JSON_NUMBER = "json_number"
REP_FORM_TEXT = "form_text"
REP_NEW_PROTOCOL = "new_protocol"

# 文本单位 -> 换算成元的倍数
UNIT_SCALE_TO_YUAN: dict[str, Decimal] = {
    "元": Decimal(1),
    "圆": Decimal(1),
    "圓": Decimal(1),
    "块": Decimal(1),
    "塊": Decimal(1),
    "万元": Decimal(10000),
    "萬元": Decimal(10000),
    "万": Decimal(10000),
    "萬": Decimal(10000),
    "亿元": Decimal(100000000),
    "億元": Decimal(100000000),
    "亿": Decimal(100000000),
    "億": Decimal(100000000),
    "千": Decimal(1000),
    "仟": Decimal(1000),
    "百": Decimal(100),
    "佰": Decimal(100),
    "十": Decimal(10),
    "拾": Decimal(10),
    "角": Decimal("0.1"),
    "分": Decimal("0.01"),
}

# 经办人确认单位时使用的归一化单位
ASSUMED_UNIT_SCALE: dict[str, Decimal] = {
    "yuan": Decimal(1),
    "元": Decimal(1),
    "wan": Decimal(10000),
    "万元": Decimal(10000),
    "yi": Decimal(100000000),
    "亿元": Decimal(100000000),
    "fen": Decimal("0.01"),
    "分": Decimal("0.01"),
}

_FULLWIDTH_DIGITS = {ord("０") + i: ord("0") + i for i in range(10)}
_FULLWIDTH_PUNCT = {
    ord("．"): ".",
    ord("，"): ",",
    ord("　"): " ",
    ord("－"): "-",
    ord("−"): "-",
    ord("﹩"): "$",
    ord("￥"): "¥",
}

_CN_DIGIT = {
    "零": 0, "〇": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4,
    "五": 5, "六": 6, "七": 7, "八": 8, "九": 9,
    "壹": 1, "贰": 2, "叁": 3, "肆": 4, "伍": 5,
    "陆": 6, "柒": 7, "捌": 8, "玖": 9,
}
_CN_SMALL_UNIT = {"十": 10, "拾": 10, "百": 100, "佰": 100, "千": 1000, "仟": 1000}
_CN_BIG_UNIT = {"万": 10000, "萬": 10000, "亿": 100000000, "億": 100000000}
_CN_YUAN_MARK = {"元", "圆", "圓", "块", "塊"}

_ARABIC_TOKEN_RE = re.compile(
    r"(\d+(?:\.\d+)?)\s*"
    r"(万元|萬元|亿元|億元|元|圆|圓|块|塊|万|萬|亿|億|千|仟|百|佰|十|拾|角|分)?"
)
_CURRENCY_SYMBOL_RE = re.compile(r"[¥￥$]|RMB|CNY|人民币", re.IGNORECASE)
_LEADING_NEGATIVE_RE = re.compile(r"^\s*[-−]")
_FILLER_WORDS = ("人民币", "RMB", "CNY", "大约", "大概", "约", "左右", "整", "正")

_FEN_KEYS = ("amount_fen", "amountFen", "amount_cents", "amountCents", "amount_cents", "fen", "cents", "分")
_YUAN_KEYS = ("amount_yuan", "amountYuan", "amount", "yuan", "value", "金额", "拨付金额")
_UNIT_KEYS = ("unit", "currency", "单位", "币种")


@dataclass(frozen=True)
class AmountParse:
    """一次金额解析的结果。``fen`` 为 None 时表示待核，禁止当作 0 元使用。"""

    status: str
    raw: Any
    representation: str
    fen: int | None = None
    yuan: Decimal | None = None
    unit: str | None = None
    reason: str | None = None
    message: str = ""
    normalized: str | None = None
    candidate_fen: int | None = None

    @property
    def verified(self) -> bool:
        return self.status == VERIFIED and self.fen is not None

    def to_protocol(self) -> dict[str, Any]:
        """写入业务记录的新版金额协议侧边栏（不覆盖原始 ``拨付金额``）。"""
        return {
            "protocol": PROTOCOL_NAME,
            "version": PROTOCOL_VERSION,
            "status": self.status,
            "amount_fen": self.fen,
            "amount_yuan": format_yuan(self.fen) if self.fen is not None else None,
            "representation": self.representation,
            "unit": self.unit,
            "reason": self.reason,
            "message": self.message,
        }

    def as_dict(self) -> dict[str, Any]:
        data = self.to_protocol()
        data.update({
            "raw": self.raw,
            "normalized": self.normalized,
            "candidate_fen": self.candidate_fen,
        })
        return data


def normalize_text(value: str) -> str:
    """全角数字/标点转半角，去掉首尾空白。"""
    return value.translate(_FULLWIDTH_DIGITS).translate(_FULLWIDTH_PUNCT).strip()


def fen_to_yuan(fen: int) -> Decimal:
    """整数分 -> 精确的元 Decimal。"""
    return Decimal(int(fen)) / Decimal(FEN_PER_YUAN)


def format_yuan(fen: int | None) -> str | None:
    """分 -> 固定两位小数的元文本，如 ``120000.00``。"""
    if fen is None:
        return None
    return str((Decimal(int(fen)) / Decimal(FEN_PER_YUAN)).quantize(Decimal("0.01")))


def format_yuan_display(fen: int | None) -> str:
    """分 -> 带千分位与「元」的展示文本；待核返回 ``待核``。"""
    if fen is None:
        return "待核"
    yuan = (Decimal(int(fen)) / Decimal(FEN_PER_YUAN)).quantize(Decimal("0.01"))
    sign = "-" if yuan < 0 else ""
    digits, _, cents = f"{abs(yuan):.2f}".partition(".")
    grouped = re.sub(r"(?=(\d{3})+$)", ",", digits)
    return f"{sign}{grouped}.{cents}元"


def _fen_from_yuan_decimal(yuan: Decimal) -> tuple[int | None, bool]:
    """把元 Decimal 精确换算成分；不能整除到分返回 (None, False)。"""
    fen_dec = yuan * Decimal(FEN_PER_YUAN)
    integral = fen_dec.to_integral_value()
    if fen_dec == integral:
        return int(integral), True
    return None, False


def _coerce_fen(value: Any) -> int | None:
    """把协议里的分字段 coercion 成非负整数分；无法识别返回 None。"""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    if isinstance(value, float):
        if not value.is_finite() or value < 0 or not float(value).is_integer():
            return None
        return int(value)
    if isinstance(value, Decimal):
        if value < 0 or value != value.to_integral_value():
            return None
        return int(value)
    if isinstance(value, str):
        text = normalize_text(value).replace(",", "")
        if re.fullmatch(r"\d+", text):
            return int(text)
    return None


def _pending(raw: Any, representation: str, reason: str, message: str,
             normalized: str | None = None, candidate_fen: int | None = None) -> AmountParse:
    return AmountParse(
        status=PENDING, raw=raw, representation=representation,
        reason=reason, message=message, normalized=normalized,
        candidate_fen=candidate_fen,
    )


def _verified(raw: Any, representation: str, fen: int, yuan: Decimal,
              unit: str, normalized: str | None = None) -> AmountParse:
    return AmountParse(
        status=VERIFIED, raw=raw, representation=representation,
        fen=fen, yuan=yuan, unit=unit, normalized=normalized,
    )


def parse_json_number(value: int | float | Decimal) -> AmountParse:
    """解析 JSON 数字旧表示：平台机读口径为元，精确到分。"""
    raw = value
    if isinstance(value, bool) or not isinstance(value, (int, float, Decimal)):
        return _pending(raw, REP_JSON_NUMBER, REASON_INVALID,
                        f"JSON 金额 {value!r} 不是合法数字，需经办人核对")
    try:
        dec = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return _pending(raw, REP_JSON_NUMBER, REASON_INVALID,
                        f"JSON 金额 {value!r} 无法解析，需经办人核对")
    if not dec.is_finite():
        return _pending(raw, REP_JSON_NUMBER, REASON_INVALID,
                        f"JSON 金额 {value!r} 不是有限数值，需经办人核对")
    if dec < 0:
        return _pending(raw, REP_JSON_NUMBER, REASON_NEGATIVE,
                        f"JSON 金额 {value} 为负数，拨付金额不应为负，需经办人核对")
    fen, exact = _fen_from_yuan_decimal(dec)
    if not exact:
        return _pending(
            raw, REP_JSON_NUMBER, REASON_TOO_MANY_DECIMALS,
            f"JSON 数字金额 {value} 元超过两位小数，无法精确核对到分，已识别为待核",
            normalized=str(dec),
        )
    return _verified(raw, REP_JSON_NUMBER, fen or 0, dec, "yuan", normalized=str(dec))


def _parse_chinese_expression(text: str) -> Decimal | None:
    """解析中文金额表达式（含大写、十百千万亿、角分），返回以元为单位的 Decimal。"""
    total = Decimal(0)
    section = Decimal(0)
    digit: Decimal | None = None
    fraction = Decimal(0)
    saw = False
    for ch in text:
        if ch in _CN_DIGIT:
            digit = Decimal(_CN_DIGIT[ch])
            saw = True
        elif ch in _CN_SMALL_UNIT:
            saw = True
            unit = Decimal(_CN_SMALL_UNIT[ch])
            section += unit if digit is None else digit * unit
            digit = None
        elif ch in _CN_BIG_UNIT:
            saw = True
            if digit is not None:
                section += digit
                digit = None
            total += section * Decimal(_CN_BIG_UNIT[ch])
            section = Decimal(0)
        elif ch in _CN_YUAN_MARK:
            saw = True
            total += section + (digit or Decimal(0))
            section = Decimal(0)
            digit = None
        elif ch == "角":
            saw = True
            fraction += (digit or Decimal(0)) * Decimal("0.1")
            digit = None
        elif ch == "分":
            saw = True
            fraction += (digit or Decimal(0)) * Decimal("0.01")
            digit = None
        elif ch == "厘":
            saw = True
            fraction += (digit or Decimal(0)) * Decimal("0.001")
            digit = None
        # 其余字符（标点、空白、货币符号等）忽略
    total += section + (digit or Decimal(0))
    value = total + fraction
    return value if saw and value > 0 else None


def _strip_filler(text: str) -> str:
    cleaned = text
    for word in _FILLER_WORDS:
        cleaned = cleaned.replace(word, "")
    cleaned = cleaned.replace(",", "").replace("，", "")
    cleaned = re.sub(r"[¥￥$€\s]", "", cleaned)
    return cleaned


def parse_form_text(text: str, *, assumed_unit: str | None = None) -> AmountParse:
    """解析旧表单文本金额。

    ``assumed_unit`` 仅在经办人对「单位不明」的纯数字文本确认单位时使用，
    取值 ``yuan`` / ``wan`` / ``yi`` / ``fen``（也接受中文单位名）。
    """
    raw = text
    if not isinstance(text, str):
        return _pending(raw, REP_FORM_TEXT, REASON_UNPARSEABLE,
                        f"表单金额 {text!r} 不是文本，无法按旧表单口径核对")
    normalized = normalize_text(text)
    if not normalized:
        return _pending(raw, REP_FORM_TEXT, REASON_EMPTY,
                        "表单金额为空，缺少拨付金额，需经办人补录核对", normalized="")

    if _LEADING_NEGATIVE_RE.search(normalized):
        return _pending(raw, REP_FORM_TEXT, REASON_NEGATIVE,
                        f"旧表单文本「{text}」为负数金额，需经办人核对", normalized=normalized)

    currency_mark = bool(_CURRENCY_SYMBOL_RE.search(normalized))
    core = _strip_filler(normalized)
    if not core:
        return _pending(raw, REP_FORM_TEXT, REASON_UNPARSEABLE,
                        f"旧表单文本「{text}」没有可识别的金额数字，不能按零元处理",
                        normalized=normalized)

    # 路径一：中文数字金额（壹拾贰万伍仟元整 / 十二万三千元 / 一元二角三分）。
    # 必须出现中文数字字符才走该路径；「12.5万元」这类阿拉伯数字+中文单位
    # 由下面的阿拉伯 tokenizer 处理（万/千等单位同样能识别）。
    if any(ch in _CN_DIGIT for ch in core):
        yuan = _parse_chinese_expression(core)
        if yuan is None:
            return _pending(raw, REP_FORM_TEXT, REASON_UNPARSEABLE,
                            f"旧表单中文金额「{text}」无法解析，不能按零元处理",
                            normalized=normalized)
        fen, exact = _fen_from_yuan_decimal(yuan)
        if not exact:
            return _pending(raw, REP_FORM_TEXT, REASON_TOO_MANY_DECIMALS,
                            f"旧表单文本「{text}」换算到元后超过两位小数，无法精确到分，已识别为待核",
                            normalized=normalized, candidate_fen=None)
        return _verified(raw, REP_FORM_TEXT, fen or 0, yuan, "yuan", normalized=normalized)

    # 路径二：阿拉伯数字 + 可选单位
    tokens = list(_ARABIC_TOKEN_RE.finditer(core))
    if not tokens:
        return _pending(raw, REP_FORM_TEXT, REASON_UNPARSEABLE,
                        f"旧表单文本「{text}」无法识别为金额（如“待定/暂估”等无意义文本），不能解释成零元",
                        normalized=normalized)

    yuan = Decimal(0)
    explicit_unit = currency_mark
    unit_label: str | None = None
    candidate = Decimal(0)
    for match in tokens:
        number = Decimal(match.group(1))
        unit = match.group(2)
        candidate += number
        if unit:
            scale = UNIT_SCALE_TO_YUAN[unit]
            yuan += number * scale
            explicit_unit = True
            unit_label = unit
        else:
            yuan += number  # 无单位标记时先按元累计，仅作候选
    if currency_mark and unit_label is None:
        unit_label = "元"

    if not explicit_unit:
        # 经办人已确认单位：按确认口径换算
        if assumed_unit is not None and assumed_unit in ASSUMED_UNIT_SCALE:
            scale = ASSUMED_UNIT_SCALE[assumed_unit]
            yuan = candidate * scale
            unit_label = assumed_unit
        else:
            cand_fen, _ = _fen_from_yuan_decimal(candidate)
            return _pending(
                raw, REP_FORM_TEXT, REASON_UNIT_UNCLEAR,
                f"旧表单文本「{text}」只有数字、没有单位标记，无法确认是元还是万元等口径，"
                f"已识别为待核，请经办人核对单位后跟进",
                normalized=normalized, candidate_fen=cand_fen,
            )

    fen, exact = _fen_from_yuan_decimal(yuan)
    if not exact:
        return _pending(
            raw, REP_FORM_TEXT, REASON_TOO_MANY_DECIMALS,
            f"旧表单文本「{text}」按单位「{unit_label or '元'}」换算到元后超过两位小数，"
            f"无法精确核对到分，已识别为待核",
            normalized=normalized,
        )
    return _verified(raw, REP_FORM_TEXT, fen or 0, yuan, unit_label or "yuan",
                     normalized=normalized)


def parse_protocol_dict(data: dict[str, Any]) -> AmountParse:
    """解析新版金额协议对象（携带 amount_fen，或明确单位的元值）。"""
    raw = data
    if not isinstance(data, dict):
        return _pending(raw, REP_NEW_PROTOCOL, REASON_INVALID,
                        f"新版金额协议对象 {data!r} 结构非法，需经办人核对")

    # 嵌套 {"amount": {"amount_fen": ...}}
    nested = data.get("amount")
    if isinstance(nested, dict) and not any(k in data for k in _FEN_KEYS + _YUAN_KEYS):
        return parse_protocol_dict(nested)

    for key in _FEN_KEYS:
        if key in data and data[key] is not None:
            fen = _coerce_fen(data[key])
            if fen is None:
                return _pending(raw, REP_NEW_PROTOCOL, REASON_INVALID,
                                f"新版协议字段 {key}={data[key]!r} 不是合法的整数分金额，需经办人核对")
            return _verified(raw, REP_NEW_PROTOCOL, fen, fen_to_yuan(fen), "fen")

    unit_hint = None
    for key in _UNIT_KEYS:
        if key in data and data[key] is not None:
            unit_hint = str(data[key]).strip()
            break

    for key in _YUAN_KEYS:
        if key in data and data[key] is not None:
            value = data[key]
            if isinstance(value, dict):
                return parse_protocol_dict(value)
            if isinstance(value, (int, float, Decimal)) and not isinstance(value, bool):
                parsed = parse_json_number(value)
                if parsed.verified:
                    return _verified(raw, REP_NEW_PROTOCOL, parsed.fen or 0,
                                     parsed.yuan or Decimal(0), unit_hint or "yuan")
                return _pending(raw, REP_NEW_PROTOCOL, parsed.reason or REASON_INVALID,
                                parsed.message)
            if isinstance(value, str):
                forced = "fen" if unit_hint and unit_hint.lower() in ("fen", "分", "cents") else (
                    unit_hint if unit_hint in ASSUMED_UNIT_SCALE else "yuan")
                parsed = parse_form_text(value, assumed_unit=forced if forced != "fen" else None)
                if forced == "fen":
                    fen = _coerce_fen(value.replace(",", ""))
                    if fen is None:
                        return _pending(raw, REP_NEW_PROTOCOL, REASON_INVALID,
                                        f"新版协议分金额 {value!r} 非法")
                    return _verified(raw, REP_NEW_PROTOCOL, fen, fen_to_yuan(fen), "fen")
                if parsed.verified:
                    return _verified(raw, REP_NEW_PROTOCOL, parsed.fen or 0,
                                     parsed.yuan or Decimal(0), unit_hint or "yuan")
                return _pending(raw, REP_NEW_PROTOCOL, parsed.reason or REASON_INVALID,
                                parsed.message)

    return _pending(raw, REP_NEW_PROTOCOL, REASON_INVALID,
                    "新版金额协议对象缺少 amount_fen / amount_yuan，无法核对，需经办人补充")


def parse_amount(value: Any, *, assumed_unit: str | None = None) -> AmountParse:
    """金额解析统一入口：按 Python 类型自动识别旧表示或新协议。

    业务记录里的 ``拨付金额`` 原样传入即可；本函数绝不抛异常、绝不把待核值变成 0。
    """
    try:
        if value is None:
            return _pending(None, REP_FORM_TEXT, REASON_EMPTY,
                            "拨付金额为空，需经办人补录核对")
        if isinstance(value, bool):
            return _pending(value, REP_JSON_NUMBER, REASON_INVALID,
                            f"拨付金额 {value!r} 不是合法金额，需经办人核对")
        if isinstance(value, dict):
            return parse_protocol_dict(value)
        if isinstance(value, (int, float, Decimal)):
            return parse_json_number(value)
        if isinstance(value, str):
            return parse_form_text(value, assumed_unit=assumed_unit)
        return _pending(value, "unknown", REASON_UNPARSEABLE,
                        f"拨付金额 {value!r} 的类型 {type(value).__name__} 不受支持，需经办人核对")
    except Exception as exc:  # 防御性兜底：解析器自身异常也只能待核，不能吞成 0
        return _pending(value, "unknown", REASON_UNPARSEABLE,
                        f"金额解析异常：{exc}，已识别为待核，请经办人跟进")


def legacy_projection(parsed: AmountParse) -> Any:
    """旧运行环境读取适配器：尽量还原该笔金额在旧格式下的形态。

    * JSON 数字旧表示 -> 原始数字；
    * 表单文本旧表示 -> 原始文本；
    * 新版分协议 -> 以元为单位的 JSON 数字（整元去小数点，否则保留两位）；
    * 待核 -> 原样返回原始值（绝不伪造 0）。
    """
    if parsed.representation == REP_JSON_NUMBER:
        return parsed.raw
    if parsed.representation == REP_FORM_TEXT:
        return parsed.raw
    if parsed.fen is None:
        return parsed.raw
    yuan = fen_to_yuan(parsed.fen).quantize(Decimal("0.01"))
    if yuan == yuan.to_integral_value():
        return int(yuan)
    return float(yuan)
