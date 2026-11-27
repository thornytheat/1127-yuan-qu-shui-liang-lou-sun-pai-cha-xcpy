"""同版抄表冲突的当班复核。

抄表校验先按版次消歧，但同一最高版次仍可能带出多套互不相同的读数。此时既不能
按到档顺序覆盖，也不能退回过期版次。本模块对这类冲突给出当班复核结论：

- 晚到记录（接档分钟晚于本班截止）留到下一班，不参与本班裁决。
- 跨换表边界的读数不能拼成连续余流。
- 最高版次没有可用读法（读不出、或读法无法拼成合理整段流量）时只报待补抄，
  旧版次不能顶替。
- 有可用读法时逐套还原整段流量：整段合理且各套读法下的漏损分级一致则结案，
  否则留待补抄，避免认定单套读数造成误报。

复核结论是对原始台账的纯函数，复核单编号由（表号、营运分钟、最高版次）稳定
导出；同一批冲突反复重跑只得到同一批复核单，不会新增。
"""
from collections import defaultdict
from hashlib import sha256
from json import dumps

from .contracts import Reading
from .register import difference

CLOSE = "结案"
SUPPLEMENT = "补抄"
PENDING = "待补抄"
NEXT_SHIFT = "留待下一班"
DEFERRED = "定级延后"

FAULT_LABELS = {
    "sector_changed": "跨换区，不能拼成连续余流",
    "meter_replaced": "跨换表边界，不能拼成连续余流",
    "interval_unreliable": "采样间隔不可靠，无法还原整段流量",
    "non_rollover_reverse": "异常倒转，非寄存器翻转",
    "flow_out_of_range": "流量超出表计量程",
    "整段流量合理": "整段流量合理",
}


def _declared(entry):
    """尽力从原始记录读出表号、营运分钟与版次，读不出返回 None。"""
    if not isinstance(entry, dict):
        return None
    meter = entry.get("meter")
    minute = entry.get("minute")
    version = entry.get("version")
    if not isinstance(meter, str) or not meter.strip():
        return None
    if type(minute) is not int or not 0 <= minute <= 10080:
        return None
    if type(version) is not int or not 1 <= version <= 200:
        return None
    return meter.strip(), minute, version


def _value(reading):
    return (reading.count_l, reading.sector, reading.limit_l, reading.max_rate,
            reading.replaced, reading.isolated)


def _review_id(meter, minute, version):
    raw = dumps([meter, minute, version], ensure_ascii=False, sort_keys=True)
    return sha256(raw.encode()).hexdigest()[:12]


def _reading_or_none(entry):
    try:
        reading = Reading.parse(entry)
    except (ValueError, TypeError, KeyError):
        return None
    if reading.received < reading.minute or reading.count_l >= reading.limit_l:
        return None
    return reading


def _neighbours(representatives, meter, minute):
    earlier = sorted(at for (owner, at) in representatives if owner == meter and at < minute)
    later = sorted(at for (owner, at) in representatives if owner == meter and at > minute)
    previous = representatives[(meter, earlier[-1])] if earlier else None
    following = representatives[(meter, later[0])] if later else None
    return previous, following


def _flow_outcome(representatives, meter, minute, candidate, maximum_gap=90):
    previous, following = _neighbours(representatives, meter, minute)
    checked = 0
    for other, before in ((previous, True), (following, False)):
        if other is None:
            continue
        gap = abs(other.minute - minute)
        if gap == 0 or gap > maximum_gap:
            continue
        checked += 1
        span, error = (difference(other, candidate) if before else difference(candidate, other))
        if span is None:
            return False, FAULT_LABELS.get(error, error)
    if not checked:
        return False, "相邻读数不足，无法判断整段流量"
    return True, "整段流量合理"


def review_conflicts(raw, cutoff, grade=None, maximum_gap=90):
    """对同版冲突给出当班复核结论。

    ``grade`` 接收一组读数记录并返回 ``{meter: 漏损分级}``，用来比较各套可用
    读法下该表的分级是否一致；缺省时只按整段流量裁决。

    返回 ``(tickets, late, resolved)``：复核单、留待下一班的晚到记录，以及裁决
    后可用于后续分级的读数（结案的读数并入，待补抄与补抄处不落地）。
    """
    if type(cutoff) is not int:
        raise ValueError("复核截止分钟须为整数")
    declared = defaultdict(list)
    late = []
    for entry in raw:
        key = _declared(entry)
        if key is None:
            continue
        meter, minute, version = key
        reading = _reading_or_none(entry)
        if reading is not None and reading.received > cutoff:
            late.append(reading)
            continue
        if reading is not None and reading.received < reading.minute:
            reading = None
        declared[(meter, minute)].append((version, reading))

    representatives = {}
    base = []
    groups = {}
    for (meter, minute), rows in sorted(declared.items()):
        top = max(version for version, _ in rows)
        highest = [reading for version, reading in rows if version == top]
        usable = [reading for reading in highest if reading is not None]
        distinct = {_value(reading) for reading in usable}
        if len(usable) == 1:
            chosen = usable[0]
            representatives[(meter, minute)] = chosen
            base.append(chosen)
        elif len(distinct) == 1 and usable:
            chosen = max(usable, key=lambda row: (row.received, row.source))
            representatives[(meter, minute)] = chosen
            base.append(chosen)
        elif not usable and len(rows) == 1:
            continue  # 单条读不出属于 invalid_reading，不是同版冲突
        else:
            groups[(meter, minute)] = (top, usable)

    tickets = []
    adopted = {}
    for (meter, minute), (top, usable) in sorted(groups.items()):
        identifier = _review_id(meter, minute, top)
        if not usable:
            tickets.append({
                "kind": "conflict_review", "meter": meter, "minute": minute, "version": top,
                "decision": PENDING, "adopted_count_l": None, "candidates": [],
                "reason": f"最高版次没有可用读法，{DEFERRED}且旧版次不能顶替",
                "review_id": identifier,
            })
            continue
        candidates = sorted(usable, key=lambda row: (row.count_l, row.received, row.source))
        outcomes = []
        for candidate in candidates:
            flow_ok, note = _flow_outcome(representatives, meter, minute, candidate, maximum_gap)
            outcome = {"count_l": candidate.count_l, "flow_ok": flow_ok, "note": note, "grade": None}
            if flow_ok and grade is not None:
                trial = [row.as_record() for row in base] + [candidate.as_record()]
                outcome["grade"] = grade(tuple(trial)).get(meter)
            outcomes.append(outcome)
        reasonable = [row for row in outcomes if row["flow_ok"]]
        if not reasonable:
            decision, chosen = SUPPLEMENT, None
            reason = f"最高版次读法均拼不出合理整段流量，{DEFERRED}留待补抄"
        else:
            grades = {row["grade"] for row in reasonable}
            if len(grades) == 1:
                pick = min(reasonable, key=lambda row: (row["count_l"], row["note"]))
                decision, chosen = CLOSE, pick["count_l"]
                reason = "整段流量合理且可用读法分级一致，当班结案"
            else:
                decision, chosen = SUPPLEMENT, None
                reason = f"可用读法分级不一致，认定单套读数可能误报，{DEFERRED}留待补抄"
        if chosen is not None:
            adopted[(meter, minute)] = next(row for row in candidates if row.count_l == chosen)
        tickets.append({
            "kind": "conflict_review", "meter": meter, "minute": minute, "version": top,
            "decision": decision, "adopted_count_l": chosen,
            "candidates": outcomes, "reason": reason, "review_id": identifier,
        })

    resolved = list(base)
    resolved.extend(adopted.values())
    resolved.sort(key=lambda row: (row.meter, row.minute, row.received))
    tickets.sort(key=lambda row: (row["meter"], row["minute"], row["version"]))
    late.sort(key=lambda row: (row.meter, row.minute, row.version, row.received))
    return tuple(tickets), tuple(late), tuple(row.as_record() for row in resolved)


def late_evidence(late):
    """晚到记录留到下一班的证据行。"""
    return [{"meter": row.meter, "minute": row.minute, "version": row.version,
             "received": row.received, "status": NEXT_SHIFT} for row in late]
