import json

import pytest

from meterloss.meter_ingress.contracts import Reading
from meterloss.meter_ingress.register import assemble, difference
from meterloss.meter_ingress.review import (
    CLOSE, NEXT_SHIFT, PENDING, SUPPLEMENT, late_evidence, review_conflicts,
)
from meterloss.pipeline import run


def raw(minute, quantity, **edits):
    row = dict(meter="W-11", sector="制冷区", minute=minute, received=minute + 1, version=1,
               count_l=quantity, limit_l=10000, max_rate=120, replaced=False, isolated=False,
               source="脉冲终端")
    row.update(edits)
    return row


def ticket_for(tickets, meter="W-11", minute=None):
    return next(row for row in tickets
                if row["meter"] == meter and (minute is None or row["minute"] == minute))


def test_late_record_waits_for_next_shift_and_old_version_still_used():
    # 晚到版本不参与本班裁决，本班按已到档版本裁定。
    original = [raw(30, 100), raw(60, 200), raw(90, 300)]
    update = raw(60, 999, version=2, received=5000)
    tickets, late, resolved = review_conflicts(original + [update], 1000)
    assert tickets == ()
    assert [(row.meter, row.minute, row.version) for row in late] == [("W-11", 60, 2)]
    assert late_evidence(late)[0]["status"] == NEXT_SHIFT
    chosen = next(row for row in resolved if row["minute"] == 60)
    assert chosen["count_l"] == 200 and chosen["version"] == 1


def test_same_version_conflict_closes_on_single_spliceable_reading():
    # 一套读法能拼成合理整段流量，另一套是异常倒转，当班结案并采纳可用读法。
    rows = [raw(30, 100), raw(60, 200), raw(60, 50), raw(90, 300)]
    tickets, late, resolved = review_conflicts(rows, 200)
    ticket = ticket_for(tickets)
    assert ticket["decision"] == CLOSE and ticket["adopted_count_l"] == 200
    assert late == ()
    assert next(row for row in resolved if row["minute"] == 60)["count_l"] == 200
    assert {row["count_l"]: row["flow_ok"] for row in ticket["candidates"]} == {200: True, 50: False}


def test_conflicting_grades_defer_to_supplement_without_adopting():
    # 两套读法都合理但分级不一致，认定单套可能误报，留待补抄且不落地读数。
    rows = [raw(30, 100), raw(60, 200), raw(60, 250), raw(90, 400)]

    def grade(records):
        picked = [row["count_l"] for row in records if row["meter"] == "W-11" and row["minute"] == 60]
        return {"W-11": "偏高" if 200 in picked else "正常"}

    tickets, _, resolved = review_conflicts(rows, 200, grade)
    ticket = ticket_for(tickets)
    assert ticket["decision"] == SUPPLEMENT and ticket["adopted_count_l"] is None
    assert all(row["flow_ok"] for row in ticket["candidates"])
    assert {row["grade"] for row in ticket["candidates"]} == {"偏高", "正常"}
    assert all(row["minute"] != 60 for row in resolved)


def test_unreadable_top_version_goes_pending_and_old_version_cannot_substitute():
    rows = [raw(30, 100), raw(60, 200), raw(60, 10000, version=2), raw(90, 300)]
    tickets, _, resolved = review_conflicts(rows, 200)
    ticket = ticket_for(tickets)
    assert ticket["decision"] == PENDING and ticket["version"] == 2
    assert ticket["candidates"] == []
    assert all(row["minute"] != 60 for row in resolved)


def test_all_candidates_splice_unreasonably_send_to_supplement():
    # 最高版次读得出，但每套读法都拼不出合理整段流量：只报补抄，不硬认一套。
    rows = [raw(30, 100), raw(60, 5000), raw(60, 6000), raw(90, 300)]
    tickets, _, resolved = review_conflicts(rows, 200)
    ticket = ticket_for(tickets)
    assert ticket["decision"] == SUPPLEMENT and ticket["adopted_count_l"] is None
    assert not any(row["flow_ok"] for row in ticket["candidates"])
    assert all(row["minute"] != 60 for row in resolved)


def test_replacement_boundary_never_stitches_continuous_flow_either_side():
    old = Reading.parse(raw(30, 9000))
    boundary = Reading.parse(raw(60, 9950, replaced=True))
    fresh = Reading.parse(raw(90, 58))
    assert difference(old, boundary) == (None, "meter_replaced")
    assert difference(boundary, fresh) == (None, "meter_replaced")
    spans, issues = assemble([raw(30, 9000), raw(60, 9950, replaced=True), raw(90, 58)], 200)
    assert spans == ()
    assert [row["fault"] for row in issues] == ["meter_replaced", "meter_replaced"]
    # 合法寄存器翻转（无换表标记）仍应换算，不与换表混为一谈。
    roll, _ = assemble([raw(30, 9980), raw(60, 30)], 200)
    assert roll[0].liters == 50 and roll[0].rollover


def test_review_is_pure_and_rerun_does_not_add_tickets():
    rows = [raw(30, 100), raw(60, 200), raw(60, 50), raw(90, 300)]
    first = review_conflicts(rows, 200)
    second = review_conflicts(list(reversed(rows)), 200)
    assert first == second
    ids = [row["review_id"] for row in first[0]]
    assert ids == [row["review_id"] for row in second[0]]


def test_application_reviews_sample_conflict_and_defers_late_record_once():
    first = run()
    second = run()
    stage = first["stages"][0]
    tickets = [row for row in stage["records"] if row.get("kind") == "conflict_review"]
    late = [row for row in stage["records"] if row.get("status") == NEXT_SHIFT]
    assert len(tickets) == 1
    assert tickets[0]["meter"] == "ZF-806" and tickets[0]["decision"] == CLOSE
    assert tickets[0]["adopted_count_l"] == 4649
    assert [row["meter"] for row in late] == ["ZF-802"]
    # 结案后重跑，同批冲突不新增复核单。
    assert first == second
    assert sum(row.get("kind") == "conflict_review" for row in second["stages"][0]["records"]) == 1
    json.dumps(first, allow_nan=False)


@pytest.mark.parametrize("bad", [None, "8790", 1.5, True])
def test_review_rejects_non_integer_cutoff(bad):
    with pytest.raises(ValueError):
        review_conflicts([], bad)
