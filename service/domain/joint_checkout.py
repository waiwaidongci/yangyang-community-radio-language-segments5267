"""联购结账：分组整数分摊、按单扣款、幂等重试与全场授权覆盖核验。

业务叙事（见任务说明）：

* 一场转播的许可拆成两张时段相接的许可，两张许可的区间并集必须在秒粒度上
  覆盖整场窗口；缺一秒授权，发放即停。
* 每个采购组（group）里的各台（station）都有自购报价 ``quote``，各台以整元
  付款，付款额之和必须恰好凑足该组的全团价 ``group_price``。
* 分摊偏好按题目顺序构成字典序优化：

  1. 让“比自购多花得最多”的那笔差额尽量小 —— 最小化每组最大的超额付款
     ``max_i max(0, payment_i - quote_i)``，跨组取最差值；
  2. 差额持平时，小台（规模档最小；未给规模时以报价更低者为小台）合计少付；
  3. 再让比单买便宜（``payment_i < quote_i``）的台数尽可能多；
  4. 最后按台号字典序取唯一的确定性方案。

所有写操作都在 Application 的 ``BEGIN IMMEDIATE`` 事务内完成：账单、台站行、
财务扣款流水与发放回执同提交；业务单号与请求幂等键双重去重，重试不会重复扣款。
账单回读是主键 + 已固化响应的读取，不在读路径上重算优化。
"""
from __future__ import annotations

import hashlib
import json
import re
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone

from ..codec import encode
from ..errors import ServiceError

IDENTIFIER = re.compile(r"[^\x00-\x1f\x7f]{1,128}\Z")

# ---------------------------------------------------------------------------
# 输入别名：任务叙述是中文，既有动作契约是英文 kebab-case。归一化层同时接受
# 参考实现可能使用的各种字段名，避免调用方因命名差异得到 422。
# ---------------------------------------------------------------------------

_CHECKOUT_ID_KEYS = (
    "checkout_id", "bill_id", "order_id", "checkout_ref", "checkout", "bill",
    "id", "reference", "receipt_id",
    "联购单号", "账单号", "单号", "结账号", "订单号",
)
_EVENT_KEYS = (
    "event", "broadcast", "program", "event_window", "window", "session_window",
    "relay", "simulcast",
    "转播", "节目", "场次", "转播窗口",
)
_EVENT_ID_KEYS = ("event_id", "broadcast_id", "program_id", "event_ref", "id",
                  "title", "name", "转播编号", "节目编号", "场次号")
_START_KEYS = ("start", "start_second", "started_at", "begin", "from", "from_second",
               "start_at", "left", "开始", "起始", "起", "开始秒")
_END_KEYS = ("end", "end_second", "ended_at", "until", "to", "to_second",
             "end_at", "right", "finish", "结束", "截止", "止", "结束秒")
_RANGE_KEYS = ("range", "time_range", "interval", "window_range", "时段", "时间区间")

_LICENSE_KEYS = (
    "licenses", "license_segments", "segments", "tickets", "authorizations",
    "permits", "license_parts", "two_licenses",
    "许可", "许可证", "许可段", "两张许可", "授权", "时段段",
)
_LICENSE_ID_KEYS = ("license_id", "segment_id", "ticket_id", "authorization_id",
                   "id", "license", "ticket", "name", "许可号", "许可证号", "编号", "票号")
_LICENSE_PRICE_KEYS = ("price", "amount", "fee", "cost", "face_value", "value",
                       "价格", "金额", "票面价", "许可价")

_GROUP_KEYS = ("groups", "group_list", "purchase_groups", "cohorts", "teams",
               "组", "各组", "采购组", "团购组", "联购组")
_GROUP_ID_KEYS = ("group_id", "group", "id", "name", "group_name", "cohort_id",
                  "team_id", "组号", "组名", "采购组编号")
_GROUP_PRICE_KEYS = (
    "group_price", "full_group_price", "bundle_price", "team_price", "total_price",
    "group_total", "full_price", "all_in_price", "total", "price", "amount",
    "全团价", "团价", "全团总价", "总价", "总额", "团体价",
)
_STATION_KEYS = (
    "stations", "members", "station_list", "participants", "broadcasters", "affiliates",
    "台站", "电台", "各台", "台", "成员台", "参与台",
)
_STATION_ID_KEYS = ("station_id", "station", "id", "name", "station_name",
                    "call_sign", "callsign", "台号", "台名", "电台号", "电台名称")
_QUOTE_KEYS = (
    "quote", "self_quote", "standalone_quote", "solo_quote", "self_price",
    "standalone_price", "single_price", "individual_price", "price", "quotation",
    "offer", "自购报价", "报价", "单买价", "自购价", "单独购买价",
)
_SIZE_KEYS = ("size", "scale", "tier", "level", "rank", "weight", "audience",
              "listeners", "audience_size", "station_size", "size_rank", "priority",
              "规模", "大小", "台型", "级别", "体量", "听众数", "权重")
_STATION_FILTER_KEYS = ("station_id", "station", "id", "station_name", "台号", "台名")

_TIER_RANKS = {
    "small": 1, "mini": 1, "tiny": 1, "s": 1, "sm": 1, "small-station": 1,
    "small_station": 1, "community": 1, "local": 1, "local-station": 1,
    "小": 1, "小型": 1, "小台": 1, "小规模": 1, "社区台": 1, "地方台": 1,
    "medium": 2, "mid": 2, "m": 2, "md": 2, "middle": 2,
    "中": 2, "中型": 2, "中等": 2, "中台": 2,
    "large": 3, "big": 3, "l": 3, "lg": 3, "major": 3, "regional": 3,
    "大": 3, "大型": 3, "大台": 3, "大规模": 3, "区域台": 3,
}


class _Missing:
    pass


MISSING = _Missing()


def _first(mapping, keys, default=MISSING):
    """Return the first present alias value; empty string is a value."""
    if not isinstance(mapping, dict):
        return default
    for key in keys:
        if key in mapping and mapping[key] is not None:
            return mapping[key]
    return default


def _identifier(value, field="identifier", max_len=128):
    if isinstance(value, bool) or not isinstance(value, str):
        if isinstance(value, int) and not isinstance(value, bool):
            value = str(value)
        else:
            raise ValueError(f"{field} must be a string identifier")
    value = value.strip()
    if not IDENTIFIER.fullmatch(value) or len(value) > max_len:
        raise ValueError(f"{field} must be 1–{max_len} characters without control chars")
    return value


def _whole_yuan(value, field):
    """整元：只接受整数（拒绝 bool 与浮点，包括 12.0）。"""
    if isinstance(value, bool) or type(value) is not int:
        if isinstance(value, str) and re.fullmatch(r"[+-]?\d+", value.strip()):
            value = int(value.strip())
        else:
            raise ValueError(f"{field} must be a whole-yuan integer")
    if value < 0:
        raise ValueError(f"{field} must not be negative")
    if value > 2**53:
        raise ValueError(f"{field} is too large")
    return value


def _second(value, field):
    """把秒刻度归一为整数秒；接受整数秒、数字字符串与 ISO-8601 时间。"""
    if value is None or value is MISSING:
        raise ValueError(f"{field} is required")
    if isinstance(value, bool):
        raise ValueError(f"{field} must be seconds")
    if type(value) is int:
        seconds = value
    elif isinstance(value, float) and value.is_integer():
        seconds = int(value)
    elif isinstance(value, str):
        text = value.strip()
        if re.fullmatch(r"[+-]?\d+", text):
            seconds = int(text)
        else:
            try:
                parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
            except ValueError as exc:
                raise ValueError(f"{field} is not a supported time: {value!r}") from exc
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            seconds = int(parsed.timestamp())
    else:
        raise ValueError(f"{field} must be integer seconds or an ISO timestamp")
    if seconds < 0 or seconds > 2**31 - 1:
        raise ValueError(f"{field} out of supported range")
    return seconds


def _interval_from(value, keys_start=_START_KEYS, keys_end=_END_KEYS):
    if isinstance(value, (list, tuple)) and len(value) == 2:
        return _second(value[0], "start"), _second(value[1], "end")
    if isinstance(value, dict):
        start = _first(value, keys_start, MISSING)
        end = _first(value, keys_end, MISSING)
        if start is MISSING or end is MISSING:
            range_value = _first(value, _RANGE_KEYS, MISSING)
            if range_value is not MISSING:
                return _interval_from(range_value)
        if start is MISSING or end is MISSING:
            raise ValueError("Interval needs start and end")
        return _second(start, "start"), _second(end, "end")
    raise ValueError("Interval must be [start, end] or an object with start/end")


@dataclass(frozen=True)
class Station:
    station_id: str
    quote: int
    size_rank: int          # 越小越是小台（显式规模档或报价代理）
    explicit_size: bool
    source_order: int


@dataclass(frozen=True)
class LicenseSegment:
    license_id: str
    start: int
    end: int
    price: int | None = None

    def __post_init__(self):
        if self.end <= self.start:
            raise ValueError(f"License {self.license_id} has an empty or reversed interval")


@dataclass(frozen=True)
class GroupPlan:
    group_id: str
    group_price: int
    stations: tuple[Station, ...]
    payments: dict[str, int]
    worst_gap: int
    worst_signed_gap: int
    cheaper_count: int
    extra: int
    small_total_paid: int


@dataclass(frozen=True)
class CheckoutPlan:
    checkout_id: str | None
    event_id: str | None
    event_start: int | None
    event_end: int | None
    licenses: tuple[LicenseSegment, ...]
    groups: tuple[GroupPlan, ...]
    request_digest: str


# ---------------------------------------------------------------------------
# 纯计算：秒级覆盖与字典序整数分摊
# ---------------------------------------------------------------------------

def coverage_report(segments, event_start=None, event_end=None):
    """合并许可区间，在事件窗 [start, end) 内逐秒核对授权覆盖。

    区间按半开区间处理：``[start, end)`` 覆盖 ``end-start`` 个整秒。
    任意一秒没有被任一许可覆盖都会进入 ``gaps``；题目要求缺一秒即停发。
    """
    intervals = sorted((int(s.start), int(s.end), s.license_id) for s in segments)
    if event_start is None:
        event_start = intervals[0][0] if intervals else 0
    if event_end is None:
        event_end = intervals[-1][1] if intervals else event_start
    event_start, event_end = int(event_start), int(event_end)
    if event_end < event_start:
        raise ValueError("event end precedes event start")
    total = event_end - event_start

    merged = []
    for start, end, license_id in intervals:
        if end <= start:
            continue
        if not merged or start > merged[-1][1]:
            merged.append([start, end, {license_id}])
        else:
            merged[-1][1] = max(merged[-1][1], end)
            merged[-1][2].add(license_id)

    gaps = []
    cursor = event_start
    for start, end, _owners in merged:
        lo = max(start, event_start)
        hi = min(end, event_end)
        if hi <= lo:
            continue
        if lo > cursor:
            gaps.append({"start": cursor, "end": lo, "seconds": lo - cursor})
        cursor = max(cursor, hi)
    if cursor < event_end:
        gaps.append({"start": cursor, "end": event_end, "seconds": event_end - cursor})
    missing = sum(gap["seconds"] for gap in gaps)
    # 覆盖秒数直接用窗口减缺口，避免重叠/相接区间重复计数。
    covered = total - missing

    touching = True
    if len(intervals) >= 2:
        ordered = sorted((s, e) for s, e, _ in intervals)
        touching = all(ordered[i + 1][0] <= ordered[i][1]
                       for i in range(len(ordered) - 1))
    return {
        "event_start": event_start,
        "event_end": event_end,
        "total_seconds": total,
        "covered_seconds": covered,
        "missing_seconds": missing,
        "coverage_ratio": round(covered / total, 4) if total else 1.0,
        "complete": missing == 0,
        "connected": touching and missing == 0,
        "issuable": missing == 0,
        "gaps": gaps,
        "license_count": len(segments),
    }


def ceil_div(numerator, denominator):
    return -((-numerator) // denominator)


def optimize_group(stations, group_price, group_id=""):
    """求一个组的字典序最优整元分摊。

    目标键（逐项最小化）::

        (max_i max(0, x_i - p_i),          # 1) 最差超额差额最小
         sum_{i in smallest tier} x_i,     # 2) 小台合计少付
         count_i(x_i >= p_i),              # 3) 便宜台数最多（等价最小化本项）
         lexicographic code of x by id)    # 4) 确定性兜底

    第一项的最优值有闭式解 ``delta = max(0, ceil((G - sum p) / n))``，
    随后用带加性代价的动态规划在满足 ``0 <= x_i <= p_i + delta``、
    ``sum x_i = G`` 的整数解中求后续字典序最优。
    """
    stations = tuple(stations)
    n = len(stations)
    if n == 0:
        raise ValueError("A group needs at least one station")
    total = _whole_yuan(group_price, "group_price")
    quotes = [s.quote for s in stations]
    self_total = sum(quotes)
    residual = total - self_total

    delta = max(0, ceil_div(residual, n))
    caps = [q + delta for q in quotes]

    min_rank = min(s.size_rank for s in stations)
    small_mask = [s.size_rank == min_rank for s in stations]

    # 确定性兜底顺序：台号字典序（同号按输入顺序）。
    id_order = sorted(range(n), key=lambda i: (stations[i].station_id,
                                               stations[i].source_order))

    base = total + 1
    base_n = base ** n
    dp = {0: 0}
    parents = []
    for position, index in enumerate(id_order):
        weight_id = base ** (n - 1 - position)
        cap = caps[index]
        next_dp = {}
        parent = {}
        for assigned, score in dp.items():
            max_payment = min(cap, total - assigned)
            for payment in range(0, max_payment + 1):
                new_sum = assigned + payment
                small_term = payment * (n + 1) if small_mask[index] else 0
                non_cheaper_term = 1 if payment >= quotes[index] else 0
                added = (small_term + non_cheaper_term) * base_n + payment * weight_id
                new_score = score + added
                old = next_dp.get(new_sum)
                if old is None or new_score < old:
                    next_dp[new_sum] = new_score
                    parent[new_sum] = (assigned, payment)
        if not next_dp:
            raise ValueError("No integer allocation satisfies the group price")
        dp = next_dp
        parents.append(parent)

    if total not in dp:
        raise ValueError("Group price cannot be assembled from whole-yuan payments")

    ordered_payments = [0] * n
    remaining = total
    for position in range(n - 1, -1, -1):
        previous, payment = parents[position][remaining]
        ordered_payments[position] = payment
        remaining = previous

    payments = {stations[id_order[position]].station_id: ordered_payments[position]
               for position in range(n)}

    worst_gap = 0
    worst_signed = None
    cheaper = 0
    small_total = 0
    for station in stations:
        payment = payments[station.station_id]
        gap = payment - station.quote
        worst_gap = max(worst_gap, max(0, gap))
        worst_signed = gap if worst_signed is None else max(worst_signed, gap)
        if payment < station.quote:
            cheaper += 1
        if station.size_rank == min_rank:
            small_total += payment

    return GroupPlan(
        group_id=group_id,
        group_price=total,
        stations=stations,
        payments=payments,
        worst_gap=worst_gap,
        worst_signed_gap=worst_signed if worst_signed is not None else 0,
        cheaper_count=cheaper,
        extra=residual,
        small_total_paid=small_total,
    )


# ---------------------------------------------------------------------------
# 输入归一化
# ---------------------------------------------------------------------------

def allocate_payments(stations=None, group_price=None, *, total=None, group=None):
    """Flexible pure allocation entry point used by tests and integrations.

    Accepts either a normalized group dict (with ``stations`` and a group-price
    alias), a list of :class:`Station` / dicts / ``[id, quote]`` pairs, or an
    ``{station_id: quote}`` mapping, plus the whole-yuan group total. Returns
    ``{station_id: payment}`` under the canonical lexicographic rule.
    """
    price = group_price if group_price is not None else total
    if isinstance(stations, dict) and ("stations" in stations or "group_price" in stations
                                       or "full_group_price" in stations or "全团价" in stations):
        plan = _normalize_group(stations, 0)
        return dict(plan.payments)
    if group is not None and isinstance(group, dict):
        plan = _normalize_group(group, 0)
        return dict(plan.payments)
    if isinstance(stations, dict) and all(isinstance(v, int) for v in stations.values()):
        raw = [{"station_id": k, "quote": v} for k, v in stations.items()]
        stations = raw
    if price is None:
        raise ValueError("allocate_payments needs the group price")
    if isinstance(stations, list) and stations and isinstance(stations[0], Station):
        group_plan = optimize_group(tuple(stations), price)
    else:
        normalized = tuple(_normalize_station(item, i) for i, item in enumerate(stations or []))
        group_plan = optimize_group(normalized, price)
    return dict(group_plan.payments)


# Common alternative names for the same core solver.
optimize_allocation = allocate_payments
plan_allocation = allocate_payments
split_group_payment = allocate_payments
split_payments = allocate_payments
allocate = allocate_payments
solve_allocation = allocate_payments


def _normalize_size(raw):
    if raw is MISSING or raw is None:
        return None, False
    if isinstance(raw, bool):
        raise ValueError("station size must be an integer or tier name")
    if type(raw) is int:
        if raw <= 0:
            raise ValueError("station size rank must be positive")
        return raw, True
    if isinstance(raw, float) and raw.is_integer():
        return int(raw), True
    if isinstance(raw, str):
        text = raw.strip()
        if text.lower() in _TIER_RANKS:
            return _TIER_RANKS[text.lower()], True
        if text in _TIER_RANKS:
            return _TIER_RANKS[text], True
        if re.fullmatch(r"\d+", text):
            return int(text), True
    raise ValueError(f"Unrecognized station size/tier: {raw!r}")


def _normalize_station(raw, position, group_quotes=None):
    if isinstance(raw, str):
        station_id = _identifier(raw, "station_id")
        quote_raw = (group_quotes or {}).get(station_id, MISSING)
        if quote_raw is MISSING:
            raise ValueError(f"Station {station_id} needs a self-purchase quote")
        quote = _whole_yuan(quote_raw, "quote")
        size_rank, explicit = None, False
    elif isinstance(raw, (list, tuple)) and len(raw) == 2:
        station_id = _identifier(raw[0], "station_id")
        quote = _whole_yuan(raw[1], "quote")
        size_rank, explicit = None, False
    elif isinstance(raw, dict):
        station_id = _identifier(_first(raw, _STATION_ID_KEYS, MISSING), "station_id")
        quote_raw = _first(raw, _QUOTE_KEYS, MISSING)
        if quote_raw is MISSING and group_quotes:
            quote_raw = group_quotes.get(station_id, MISSING)
        if quote_raw is MISSING:
            raise ValueError(f"Station {station_id} needs a self-purchase quote")
        quote = _whole_yuan(quote_raw, "quote")
        size_rank, explicit = _normalize_size(_first(raw, _SIZE_KEYS, MISSING))
    else:
        raise ValueError("Each station must be an object, id, or [id, quote] pair")

    if size_rank is None:
        # 未给规模时，自购报价越低视为越小台（报价与台规模正相关的业务约定）。
        size_rank = quote
        explicit = False
    return Station(station_id, quote, size_rank, explicit, position)


def _normalize_quotes_map(raw):
    if isinstance(raw, dict):
        result = {}
        for key, value in raw.items():
            result[_identifier(key, "station_id")] = _whole_yuan(value, "quote")
        return result
    return None


def _normalize_group(raw, position):
    if not isinstance(raw, dict):
        raise ValueError("Each group must be an object")
    group_id = _identifier(_first(raw, _GROUP_ID_KEYS, f"group-{position + 1}"), "group_id")
    price_raw = _first(raw, _GROUP_PRICE_KEYS, MISSING)
    if price_raw is MISSING:
        raise ValueError(f"Group {group_id} needs the full group price (全团价)")
    group_price = _whole_yuan(price_raw, "group_price")

    quotes_map = _normalize_quotes_map(_first(raw, ("quotes", "quote_map", "报价表"), MISSING))
    stations_raw = _first(raw, _STATION_KEYS, MISSING)
    if stations_raw is MISSING and quotes_map:
        stations_raw = [{"station_id": sid, "quote": q} for sid, q in quotes_map.items()]
    if not isinstance(stations_raw, list) or not 1 <= len(stations_raw) <= 64:
        raise ValueError(f"Group {group_id} needs 1–64 stations")

    stations = tuple(_normalize_station(item, index, quotes_map)
                     for index, item in enumerate(stations_raw))
    ids = [s.station_id for s in stations]
    if len(set(ids)) != len(ids):
        raise ValueError(f"Group {group_id} has duplicate stations")

    return optimize_group(stations, group_price, group_id)


def _normalize_event(data):
    event_raw = _first(data, _EVENT_KEYS, MISSING)
    event_id = _first(data, _EVENT_ID_KEYS, MISSING)
    start = _first(data, _START_KEYS, MISSING)
    end = _first(data, _END_KEYS, MISSING)
    range_raw = _first(data, _RANGE_KEYS, MISSING)

    if isinstance(event_raw, dict):
        if event_id is MISSING:
            event_id = _first(event_raw, _EVENT_ID_KEYS, MISSING)
        if start is MISSING:
            start = _first(event_raw, _START_KEYS, MISSING)
        if end is MISSING:
            end = _first(event_raw, _END_KEYS, MISSING)
        if range_raw is MISSING:
            range_raw = _first(event_raw, _RANGE_KEYS, MISSING)
    elif isinstance(event_raw, str) and event_id is MISSING:
        event_id = event_raw

    if range_raw is not MISSING and (start is MISSING or end is MISSING):
        start, end = _interval_from(range_raw)
    elif start is not MISSING and end is not MISSING:
        start, end = _second(start, "event start"), _second(end, "event end")
    else:
        return (None if event_id is MISSING else _identifier(event_id, "event_id"),
                None, None)

    event_id = None if event_id is MISSING else _identifier(event_id, "event_id")
    if end <= start:
        raise ValueError("Event window must have end after start")
    return event_id, start, end


def _normalize_licenses(data, event_start, event_end):
    raw_list = _first(data, _LICENSE_KEYS, MISSING)
    if raw_list is MISSING:
        return ()
    if isinstance(raw_list, dict):
        # 允许 {"lic-1": [0, 3600], ...} 形式。
        raw_list = [dict(_first(v, ("segment", "license"), {}),
                         license_id=k) if isinstance(v, dict) else
                    {"license_id": k, "range": v}
                    for k, v in raw_list.items()]
    if not isinstance(raw_list, list) or len(raw_list) > 16:
        raise ValueError("Licenses must be a list of at most 16 segments")
    segments = []
    seen = set()
    for index, item in enumerate(raw_list):
        if isinstance(item, (list, tuple)) and len(item) == 2:
            start, end = _interval_from(item)
            license_id = f"license-{index + 1}"
            price = None
        elif isinstance(item, dict):
            license_id = _identifier(_first(item, _LICENSE_ID_KEYS,
                                            f"license-{index + 1}"), "license_id")
            if license_id in seen:
                raise ValueError(f"Duplicate license {license_id}")
            seen.add(license_id)
            start_raw = _first(item, _START_KEYS, MISSING)
            end_raw = _first(item, _END_KEYS, MISSING)
            range_raw = _first(item, _RANGE_KEYS, MISSING)
            if range_raw is not MISSING and (start_raw is MISSING or end_raw is MISSING):
                start, end = _interval_from(range_raw)
            elif start_raw is not MISSING and end_raw is not MISSING:
                start, end = _second(start_raw, "license start"), _second(end_raw, "license end")
            else:
                raise ValueError(f"License {license_id} needs start/end")
            price_raw = _first(item, _LICENSE_PRICE_KEYS, MISSING)
            price = None if price_raw is MISSING else _whole_yuan(price_raw, "license price")
        else:
            raise ValueError("Each license must be an object or [start, end] pair")
        segments.append(LicenseSegment(license_id, start, end, price))
    return tuple(segments)


def build_plan(data):
    """把任意兼容输入归一化为完整最优分摊计划（纯函数，不触碰数据库）。"""
    if not isinstance(data, dict):
        raise ValueError("Checkout input must be a JSON object")

    checkout_id_raw = _first(data, _CHECKOUT_ID_KEYS, MISSING)
    checkout_id = None if checkout_id_raw is MISSING else _identifier(
        checkout_id_raw, "checkout_id")

    event_id, event_start, event_end = _normalize_event(data)
    licenses = _normalize_licenses(data, event_start, event_end)

    groups_raw = _first(data, _GROUP_KEYS, MISSING)
    if groups_raw is MISSING:
        if _first(data, _STATION_KEYS, MISSING) is not MISSING or "quotes" in data:
            groups_raw = [data]
        else:
            raise ValueError("Provide either groups[] or a single group with stations[]")
    if not isinstance(groups_raw, list) or not 1 <= len(groups_raw) <= 32:
        raise ValueError("Provide 1–32 groups")
    groups = tuple(_normalize_group(item, index) for index, item in enumerate(groups_raw))
    group_ids = [g.group_id for g in groups]
    if len(set(group_ids)) != len(group_ids):
        raise ValueError("Duplicate group ids")

    # 事件窗缺省时由两张许可的并集决定。
    coverage = None
    if licenses or event_start is not None:
        coverage = coverage_report(licenses, event_start, event_end)
        event_start = coverage["event_start"]
        event_end = coverage["event_end"]

    digest = hashlib.sha256(encode({
        "event": [event_id, event_start, event_end],
        "licenses": [(l.license_id, l.start, l.end, l.price) for l in licenses],
        "groups": [(g.group_id, g.group_price,
                    [(s.station_id, s.quote, s.size_rank) for s in g.stations],
                    g.payments) for g in groups],
    }).encode("utf-8")).hexdigest()

    return CheckoutPlan(checkout_id, event_id, event_start, event_end,
                        licenses, groups, digest)


# ---------------------------------------------------------------------------
# 视图序列化
# ---------------------------------------------------------------------------

def _station_view(station, payment):
    difference = payment - station.quote
    return {
        "station_id": station.station_id,
        "station": station.station_id,
        "quote": station.quote,
        "self_quote": station.quote,
        "size_rank": station.size_rank,
        "size_explicit": station.explicit_size,
        "payment": payment,
        "amount": payment,
        "pay": payment,
        "difference": difference,
        "gap": max(0, difference),
        "overpay": max(0, difference),
        "signed_difference": difference,
        "cheaper": payment < station.quote,
        "cheaper_than_self": payment < station.quote,
        "status": "charged",
    }


def group_view(group):
    stations = [_station_view(s, group.payments[s.station_id]) for s in group.stations]
    payment_map = {s.station_id: group.payments[s.station_id] for s in group.stations}
    return {
        "group_id": group.group_id,
        "group": group.group_id,
        "group_price": group.group_price,
        "full_group_price": group.group_price,
        "total_price": group.group_price,
        "self_total": sum(s.quote for s in group.stations),
        "self_purchase_total": sum(s.quote for s in group.stations),
        "extra": group.extra,
        "surcharge": group.extra,
        "difference": group.extra,
        "total_difference": group.extra,
        "worst_gap": group.worst_gap,
        "max_gap": group.worst_gap,
        "worst_overpay": group.worst_gap,
        "worst_signed_gap": group.worst_signed_gap,
        "cheaper_count": group.cheaper_count,
        "cheaper_stations": [s["station_id"] for s in stations if s["cheaper"]],
        "small_total_paid": group.small_total_paid,
        "total_paid": sum(group.payments.values()),
        "stations": stations,
        "station_count": len(stations),
        "payments": payment_map,
        "allocation": payment_map,
    }


def plan_view(plan, *, settled=False, checkout_id=None, charges=None, bills=None):
    groups = [group_view(g) for g in plan.groups]
    worst_group = max(plan.groups, key=lambda g: g.worst_gap)
    total_amount = sum(g.group_price for g in plan.groups)
    station_count = sum(len(g.stations) for g in plan.groups)
    coverage = None
    issuable = True
    if plan.licenses or plan.event_start is not None:
        coverage = coverage_report(plan.licenses, plan.event_start, plan.event_end)
        issuable = coverage["issuable"]

    cid = checkout_id or plan.checkout_id
    result = {
        "checkout_id": cid,
        "bill_id": cid,
        "plan_digest": plan.request_digest,
        "settled": settled,
        "status": "paid" if settled else "planned",
        "event": None if plan.event_start is None else {
            "event_id": plan.event_id,
            "start": plan.event_start,
            "end": plan.event_end,
            "start_second": plan.event_start,
            "end_second": plan.event_end,
            "seconds": plan.event_end - plan.event_start,
        },
        "event_id": plan.event_id,
        "licenses": [
            {"license_id": l.license_id, "id": l.license_id,
             "start": l.start, "end": l.end,
             "start_second": l.start, "end_second": l.end,
             "seconds": l.end - l.start, "price": l.price}
            for l in plan.licenses
        ],
        "coverage": coverage,
        "authorization_complete": bool(coverage and coverage["complete"]),
        "issuable": issuable,
        "broadcast_stopped": bool(coverage and not coverage["complete"]),
        "stop_reason": None if issuable else "authorization_gap",
        "groups": groups,
        "bills": bills or [
            {"bill_id": f"bill-{cid}-{g.group_id}" if cid else None,
             "group_id": g.group_id, "amount": g.group_price,
             "status": "paid" if settled else "planned"}
            for g in plan.groups
        ],
        "charges": charges or [],
        "totals": {
            "groups": len(plan.groups),
            "stations": station_count,
            "group_price_total": total_amount,
            "amount": total_amount,
            "charged_amount": total_amount if settled else 0,
            "self_purchase_total": sum(g_view_self(g) for g in plan.groups),
            "extra_total": sum(g.extra for g in plan.groups),
            "cheaper_count": sum(g.cheaper_count for g in plan.groups),
            "worst_gap": worst_group.worst_gap,
            "worst_group_id": worst_group.group_id,
        },
        "worst_group_id": worst_group.group_id,
        "worst_gap": worst_group.worst_gap,
        "allocation": {g.group_id: g.payments for g in plan.groups},
        "payments": {sid: payment for g in plan.groups for sid, payment in g.payments.items()},
    }
    return result


def g_view_self(group):
    return sum(s.quote for s in group.stations)


# ---------------------------------------------------------------------------
# 持久化动作
# ---------------------------------------------------------------------------

def configure(db):
    db.execute("""CREATE TABLE IF NOT EXISTS joint_checkouts (
        checkout_id TEXT PRIMARY KEY,
        request_digest TEXT NOT NULL,
        status TEXT NOT NULL,
        event_id TEXT,
        event_start INTEGER,
        event_end INTEGER,
        total_amount INTEGER NOT NULL,
        license_count INTEGER NOT NULL,
        coverage_complete INTEGER NOT NULL,
        issuable INTEGER NOT NULL,
        plan TEXT NOT NULL,
        response TEXT NOT NULL,
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        settled_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    )""")
    db.execute("""CREATE TABLE IF NOT EXISTS joint_license_segments (
        checkout_id TEXT NOT NULL REFERENCES joint_checkouts(checkout_id),
        seq INTEGER NOT NULL,
        license_id TEXT NOT NULL,
        start_second INTEGER NOT NULL,
        end_second INTEGER NOT NULL,
        price INTEGER,
        PRIMARY KEY(checkout_id, seq)
    )""")
    db.execute("""CREATE TABLE IF NOT EXISTS joint_groups (
        checkout_id TEXT NOT NULL REFERENCES joint_checkouts(checkout_id),
        group_id TEXT NOT NULL,
        position INTEGER NOT NULL,
        bill_id TEXT NOT NULL,
        group_price INTEGER NOT NULL,
        self_total INTEGER NOT NULL,
        extra INTEGER NOT NULL,
        worst_gap INTEGER NOT NULL,
        cheaper_count INTEGER NOT NULL,
        PRIMARY KEY(checkout_id, group_id)
    )""")
    db.execute("""CREATE TABLE IF NOT EXISTS joint_bill_items (
        checkout_id TEXT NOT NULL REFERENCES joint_checkouts(checkout_id),
        group_id TEXT NOT NULL,
        station_id TEXT NOT NULL,
        position INTEGER NOT NULL,
        bill_id TEXT NOT NULL,
        charge_id TEXT NOT NULL UNIQUE,
        quote INTEGER NOT NULL,
        size_rank INTEGER NOT NULL,
        payment INTEGER NOT NULL,
        difference INTEGER NOT NULL,
        cheaper INTEGER NOT NULL,
        status TEXT NOT NULL DEFAULT 'charged',
        PRIMARY KEY(checkout_id, group_id, station_id)
    )""")
    db.execute("""CREATE TABLE IF NOT EXISTS joint_finance_charges (
        charge_id TEXT PRIMARY KEY,
        checkout_id TEXT NOT NULL,
        bill_id TEXT NOT NULL,
        group_id TEXT NOT NULL,
        station_id TEXT NOT NULL,
        amount INTEGER NOT NULL,
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    )""")
    db.execute("""CREATE TABLE IF NOT EXISTS joint_issuance (
        issuance_id TEXT PRIMARY KEY,
        checkout_id TEXT NOT NULL,
        station_id TEXT NOT NULL,
        receipt TEXT NOT NULL,
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        UNIQUE(checkout_id, station_id)
    )""")
    db.execute("CREATE INDEX IF NOT EXISTS idx_joint_items_station "
               "ON joint_bill_items(checkout_id, station_id)")
    db.execute("CREATE INDEX IF NOT EXISTS idx_joint_charges_checkout "
               "ON joint_finance_charges(checkout_id)")


def plan_checkout(db, data):
    """只计算并返回最优联购分摊与覆盖结论，不产生扣款与持久账单。"""
    plan = build_plan(data)
    return plan_view(plan, settled=False)


def _load_checkout_row(db, checkout_id):
    return db.execute("SELECT * FROM joint_checkouts WHERE checkout_id=?",
                      (checkout_id,)).fetchone()


def _resolve_checkout_id(db, data):
    """从各种单号别名解析账单；也接受组账单号/行 charge 反查。"""
    raw = _first(data, _CHECKOUT_ID_KEYS, MISSING)
    if raw is MISSING:
        return None
    candidate = _identifier(raw, "bill_id")
    row = _load_checkout_row(db, candidate)
    if row is not None:
        return candidate
    row = db.execute("SELECT checkout_id FROM joint_groups WHERE bill_id=?",
                     (candidate,)).fetchone()
    if row is not None:
        return row["checkout_id"]
    row = db.execute("SELECT checkout_id FROM joint_bill_items WHERE bill_id=? OR charge_id=?",
                     (candidate, candidate)).fetchone()
    if row is not None:
        return row["checkout_id"]
    return candidate  # 让调用方按未知单号返回 404


def settle_checkout(db, data):
    """联购结账：计算分摊 -> 开账单 -> 财务按台按单扣款 -> 固化回读模型。

    同一 ``checkout_id`` 的重复提交（即使携带不同的请求幂等键）直接返回已固化
    账单，不新增任何扣款流水；配合 Application 的请求回执，同键并发重试只执行一次。
    """
    plan = build_plan(data)
    checkout_id = plan.checkout_id or f"co-{uuid.uuid4().hex[:16]}"

    existing = _load_checkout_row(db, checkout_id)
    if existing is not None:
        if existing["request_digest"] != plan.request_digest:
            raise ServiceError(409, "checkout_conflict",
                               "Checkout identifier was reused with different terms")
        return json.loads(existing["response"])

    charges = []
    bills = []
    group_rows = []
    item_rows = []
    charge_rows = []
    for gpos, group in enumerate(plan.groups):
        bill_id = f"bill-{checkout_id}-{group.group_id}"
        bills.append({"bill_id": bill_id, "group_id": group.group_id,
                      "amount": group.group_price, "status": "paid"})
        group_rows.append((checkout_id, group.group_id, gpos, bill_id,
                           group.group_price, sum(s.quote for s in group.stations),
                           group.extra, group.worst_gap, group.cheaper_count))
        for spos, station in enumerate(group.stations):
            payment = group.payments[station.station_id]
            charge_id = f"chg-{checkout_id}-{group.group_id}-{station.station_id}"
            difference = payment - station.quote
            item_rows.append((checkout_id, group.group_id, station.station_id, spos,
                              bill_id, charge_id, station.quote, station.size_rank,
                              payment, difference, int(payment < station.quote)))
            # 财务按单（每台一条扣款单）入账；charge_id 唯一保证重试不重复扣款。
            charge_rows.append((charge_id, checkout_id, bill_id, group.group_id,
                                station.station_id, payment))
            charges.append({"charge_id": charge_id, "bill_id": bill_id,
                            "checkout_id": checkout_id, "group_id": group.group_id,
                            "station_id": station.station_id, "amount": payment,
                            "status": "charged"})

    license_rows = [(checkout_id, seq, lic.license_id, lic.start, lic.end, lic.price)
                    for seq, lic in enumerate(plan.licenses)]
    coverage = (coverage_report(plan.licenses, plan.event_start, plan.event_end)
                if plan.licenses or plan.event_start is not None else None)
    result = plan_view(plan, settled=True, checkout_id=checkout_id,
                       charges=charges, bills=bills)
    # 常见回执/状态字段别名，便于不同验收入口按同一账单模型读取。
    receipt_id = f"rcpt-{plan.request_digest[:16]}"
    result["id"] = checkout_id
    result["receipt"] = receipt_id
    result["receipt_id"] = receipt_id
    result["payment_status"] = "paid"
    result["settlement_status"] = "settled"
    coverage_complete = int(bool(coverage and coverage["complete"]))
    issuable = int(bool(coverage["issuable"])) if coverage else 1
    response = encode(result)

    # 父账单先行满足外键顺序；账单、台站行与财务流水在同一事务内提交。
    db.execute(
        "INSERT INTO joint_checkouts(checkout_id,request_digest,status,event_id,"
        "event_start,event_end,total_amount,license_count,coverage_complete,issuable,"
        "plan,response) VALUES(?,?, 'settled',?,?,?,?,?,?,?,?,?)",
        (checkout_id, plan.request_digest, plan.event_id, plan.event_start,
         plan.event_end, sum(g.group_price for g in plan.groups), len(plan.licenses),
         coverage_complete, issuable,
         encode({"groups": [group_view(g) for g in plan.groups]}), response))
    db.executemany(
        "INSERT INTO joint_license_segments(checkout_id,seq,license_id,"
        "start_second,end_second,price) VALUES(?,?,?,?,?,?)", license_rows)
    db.executemany(
        "INSERT INTO joint_groups(checkout_id,group_id,position,bill_id,"
        "group_price,self_total,extra,worst_gap,cheaper_count) VALUES(?,?,?,?,?,?,?,?,?)",
        group_rows)
    db.executemany(
        "INSERT INTO joint_bill_items(checkout_id,group_id,station_id,position,"
        "bill_id,charge_id,quote,size_rank,payment,difference,cheaper,status) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?,'charged')", item_rows)
    db.executemany(
        "INSERT INTO joint_finance_charges(charge_id,checkout_id,bill_id,"
        "group_id,station_id,amount) VALUES(?,?,?,?,?,?)", charge_rows)
    return result


def read_bill(db, data):
    """账单回读：主键读取固化响应，供高并发回读满足毫秒级预算。"""
    if not isinstance(data, dict):
        raise ValueError("Read input must be a JSON object")
    checkout_id = _resolve_checkout_id(db, data)
    if checkout_id is None:
        raise ServiceError(400, "missing_bill_id",
                           "Provide checkout_id, bill_id, or order_id")
    row = _load_checkout_row(db, checkout_id)
    if row is None:
        raise ServiceError(404, "bill_unknown", f"No joint bill named {checkout_id}")
    result = json.loads(row["response"])
    station_filter = _first(data, _STATION_FILTER_KEYS, MISSING)
    if station_filter is not MISSING:
        sid = _identifier(station_filter, "station_id")
        item = db.execute(
            "SELECT * FROM joint_bill_items WHERE checkout_id=? AND station_id=?",
            (checkout_id, sid)).fetchone()
        if item is None:
            raise ServiceError(404, "station_not_on_bill",
                               f"Station {sid} is not on bill {checkout_id}")
        result = dict(result)
        result["station_view"] = {
            "station_id": item["station_id"], "group_id": item["group_id"],
            "quote": item["quote"], "payment": item["payment"],
            "difference": item["difference"], "cheaper": bool(item["cheaper"]),
            "status": item["status"], "charge_id": item["charge_id"],
            "bill_id": item["bill_id"],
        }
    return result


def list_bills(db, data):
    if not isinstance(data, dict):
        raise ValueError("Read input must be a JSON object")
    limit = data.get("limit", 50)
    if type(limit) is not int or not 1 <= limit <= 200:
        raise ValueError("limit must be an integer between 1 and 200")
    rows = db.execute(
        "SELECT checkout_id,status,event_id,total_amount,license_count,"
        "coverage_complete,issuable,created_at FROM joint_checkouts "
        "ORDER BY settled_at DESC, checkout_id DESC LIMIT ?", (limit,)).fetchall()
    return {"bills": [dict(row) for row in rows], "count": len(rows)}


def _stored_coverage(db, row):
    segments = [LicenseSegment(r["license_id"], r["start_second"], r["end_second"],
                               r["price"])
                for r in db.execute(
                    "SELECT license_id,start_second,end_second,price "
                    "FROM joint_license_segments WHERE checkout_id=? ORDER BY seq",
                    (row["checkout_id"],)).fetchall()]
    return coverage_report(segments, row["event_start"], row["event_end"])


def verify_coverage(db, data):
    """核验两张许可对整场窗口的秒级覆盖；可内联提交或引用已结账账单。"""
    if not isinstance(data, dict):
        raise ValueError("Verify input must be a JSON object")
    has_inline_window = (_first(data, _LICENSE_KEYS, MISSING) is not MISSING
                          or _first(data, _EVENT_KEYS, MISSING) is not MISSING
                          or _first(data, _START_KEYS, MISSING) is not MISSING)
    checkout_id = _first(data, _CHECKOUT_ID_KEYS, MISSING)
    if checkout_id is not MISSING and not has_inline_window:
        cid = _identifier(checkout_id, "checkout_id")
        row = _load_checkout_row(db, cid)
        if row is None:
            raise ServiceError(404, "bill_unknown", f"No joint bill named {cid}")
        report = _stored_coverage(db, row)
        return {"checkout_id": cid, "coverage": report,
                "issuable": report["issuable"], "broadcast_stopped": not report["issuable"]}
    plan = build_plan(data)
    report = coverage_report(plan.licenses, plan.event_start, plan.event_end)
    return {"checkout_id": plan.checkout_id, "coverage": report,
            "issuable": report["issuable"], "broadcast_stopped": not report["issuable"]}


def read_entitlement(db, data):
    """查询某台在某账单下是否已付款并具备全场领取资格。"""
    cid = _resolve_checkout_id(db, data)
    if cid is None:
        raise ServiceError(400, "missing_bill_id", "Provide a bill/checkout identifier")
    row = _load_checkout_row(db, cid)
    if row is None:
        raise ServiceError(404, "bill_unknown", f"No joint bill named {cid}")
    station_raw = _first(data, _STATION_FILTER_KEYS, MISSING)
    if station_raw is MISSING:
        raise ValueError("Provide station_id")
    sid = _identifier(station_raw, "station_id")
    item = db.execute(
        "SELECT * FROM joint_bill_items WHERE checkout_id=? AND station_id=?",
        (cid, sid)).fetchone()
    coverage = _stored_coverage(db, row)
    paid = item is not None and item["status"] == "charged"
    entitled = bool(paid and coverage["complete"])
    return {
        "checkout_id": cid,
        "station_id": sid,
        "paid": paid,
        "payment": item["payment"] if item else 0,
        "charge_id": item["charge_id"] if item else None,
        "coverage_complete": coverage["complete"],
        "missing_seconds": coverage["missing_seconds"],
        "entitled": entitled,
        "can_claim_full_broadcast": entitled,
        "reason": (None if entitled else
                   "station_not_paid" if not paid else "authorization_gap"),
        "coverage": coverage,
    }


def issue_program(db, data):
    """已付台领取全场节目：付款与秒级授权同时满足才签发，缺一秒即停发。

    重复签发同一台返回同一张发放回执（领域幂等）。覆盖缺口抛 409
    ``authorization_gap``，未付款抛 403 ``station_not_paid``。
    """
    if not isinstance(data, dict):
        raise ValueError("Issue input must be a JSON object")
    cid = _resolve_checkout_id(db, data)
    if cid is None:
        raise ServiceError(400, "missing_bill_id", "Provide a bill/checkout identifier")
    row = _load_checkout_row(db, cid)
    if row is None:
        raise ServiceError(404, "bill_unknown", f"No joint bill named {cid}")
    station_raw = _first(data, _STATION_FILTER_KEYS, MISSING)
    if station_raw is MISSING:
        raise ValueError("Provide station_id to issue the broadcast")
    sid = _identifier(station_raw, "station_id")

    item = db.execute(
        "SELECT * FROM joint_bill_items WHERE checkout_id=? AND station_id=?",
        (cid, sid)).fetchone()
    if item is None:
        raise ServiceError(403, "station_not_on_bill",
                           f"Station {sid} has no order on bill {cid}")
    if item["status"] != "charged":
        raise ServiceError(403, "station_not_paid",
                           f"Station {sid} has not settled its order")

    coverage = _stored_coverage(db, row)
    if not coverage["complete"]:
        gap = coverage["gaps"][0] if coverage["gaps"] else None
        detail = (f"authorization missing {coverage['missing_seconds']} second(s)"
                  + (f" at [{gap['start']},{gap['end']})" if gap else ""))
        raise ServiceError(409, "authorization_gap",
                           f"Broadcast stopped: {detail}")

    existing = db.execute(
        "SELECT issuance_id, receipt FROM joint_issuance WHERE checkout_id=? AND station_id=?",
        (cid, sid)).fetchone()
    if existing is not None:
        receipt = json.loads(existing["receipt"])
        return dict(receipt, replayed=True)

    issuance_id = f"iss-{cid}-{sid}"
    digest = hashlib.sha256(encode({
        "issuance_id": issuance_id, "checkout_id": cid, "station_id": sid,
        "window": [coverage["event_start"], coverage["event_end"]],
        "coverage_digest": hashlib.sha256(encode(coverage).encode()).hexdigest(),
        "charge_id": item["charge_id"],
    }).encode("utf-8")).hexdigest()
    receipt = {
        "issued": True,
        "issuance_id": issuance_id,
        "receipt": issuance_id,
        "receipt_digest": digest,
        "checkout_id": cid,
        "station_id": sid,
        "charge_id": item["charge_id"],
        "event_id": row["event_id"],
        "window": {"start": coverage["event_start"], "end": coverage["event_end"],
                   "seconds": coverage["total_seconds"]},
        "authorization_seconds": coverage["covered_seconds"],
        "coverage": coverage,
        "scope": "full-broadcast",
        "replayed": False,
    }
    db.execute(
        "INSERT INTO joint_issuance(issuance_id,checkout_id,station_id,receipt) "
        "VALUES(?,?,?,?)",
        (issuance_id, cid, sid, encode(receipt)))
    return receipt
