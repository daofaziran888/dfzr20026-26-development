"""监测断传补件核定：按梯、按采样时段把补传材料对回原报修。

术语约定
--------
* 报修（case）：原始报修记录，两段区间共享同一张报修（``case_no``）。
* 材料（material）：一次补送，有自己的 ``material_id``。重复补送同一材料
  不会新增核定依据；同一编号换了内容则视为冲突。
* 核定依据（basis）：结清某区间时记下的“区间 -> 材料 -> 运行量”。
  结清以依据为准，结清之后再次补送或重开都不会改写已有依据，只有监测
  更正会把依据标记失效，避免重复计数。
* 现场核查（check）：按区间挂的真实取证；已领取/已取证的核查不因重开或
  更正而消失，也不会为同一区间重复派单。
"""
from __future__ import annotations

from datetime import datetime
from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from app.intervals import (
    elementary_ranges,
    format_time,
    intersect,
    merge_ranges,
    minutes_between,
    parse_time,
    subtract,
)
from app.store import store

router = APIRouter(prefix="/api/monitor", tags=["监测补件核定"])

CASE = "repair_case"
MATERIAL = "monitor_material"
SEGMENT = "monitor_segment"
CHECK = "monitor_check"
HANDOVER = "monitor_handover"

CASE_WAIT = "待补传"
CASE_RECHECK = "待重核"
CASE_DONE = "已结清"

SEGMENT_WAIT = "待补传"
SEGMENT_READY = "待结清"
SEGMENT_SETTLED = "已结清"
SEGMENT_RECHECK = "待重核"
SEGMENT_CHECKING = "补查中"
SEGMENT_CHECKED = "已补查"

CHECK_WAIT = "待领取"
CHECK_CLAIMED = "已领取"
CHECK_EVIDENCE = "已取证"

MATERIAL_OK = "有效"
MATERIAL_CORRECTED = "更正后归他梯"

ACTIVE_CHECK = (CHECK_WAIT, CHECK_CLAIMED, CHECK_EVIDENCE)


# ---------------------------------------------------------------- 基础工具

def _now() -> str:
    return format_time(datetime.now())


def _span(row: dict[str, Any]) -> tuple[datetime, datetime]:
    return (
        parse_time(row["起始时刻"], row["采样日期"]),
        parse_time(row["结束时刻"], row["采样日期"]),
    )


def _fmt(start: datetime, end: datetime) -> str:
    return f"{format_time(start)} ~ {format_time(end)}"


def _fmt_ranges(ranges: list[tuple[datetime, datetime]]) -> list[str]:
    return [_fmt(start, end) for start, end in ranges]


def _parse_pair(sample_date: str, start: str, end: str) -> tuple[datetime, datetime]:
    try:
        left = parse_time(start, sample_date)
        right = parse_time(end, sample_date)
    except ValueError as exc:
        raise HTTPException(422, detail=str(exc)) from exc
    if left >= right:
        raise HTTPException(422, detail="采样时段起始必须早于结束")
    return left, right


def _case(case_no: str) -> dict[str, Any]:
    row = next((r for r in store.rows(CASE) if r.get("case_no") == case_no), None)
    if row is None:
        raise HTTPException(404, detail=f"报修 {case_no} 不存在")
    return row


def _segments(case_no: str) -> list[dict[str, Any]]:
    return sorted(
        (r for r in store.rows(SEGMENT) if r.get("case_no") == case_no),
        key=lambda r: int(r.get("segment_no", 0)),
    )


def _checks(case_no: str) -> list[dict[str, Any]]:
    return [r for r in store.rows(CHECK) if r.get("case_no") == case_no]


def _materials(case_no: str) -> list[dict[str, Any]]:
    return [r for r in store.rows(MATERIAL) if r.get("case_no") == case_no]


def _elevator(row: dict[str, Any]) -> str:
    return str(row.get("归属梯") or row.get("elevator") or "")


def _is_original(material: dict[str, Any]) -> bool:
    return "原件" in str(material.get("来源", "")) or bool(material.get("可验原件"))


def _valid(material: dict[str, Any], elevator: str) -> bool:
    return (
        material.get("状态") == MATERIAL_OK
        and _elevator(material) == elevator
    )


def _cover(
    span: tuple[datetime, datetime],
    rows: list[dict[str, Any]],
    elevator: str,
) -> list[dict[str, Any]]:
    """与区间相交、且归属该梯的有效材料。"""
    hits = []
    for row in rows:
        if not _valid(row, elevator):
            continue
        if intersect(span, _span(row)):
            hits.append(row)
    return hits


def _choose(materials: list[dict[str, Any]]) -> dict[str, Any]:
    """同一小段有多份材料时只认一份：原件优先，其次先补送、后编号。"""
    def key(row):
        return (
            0 if _is_original(row) else 1,
            str(row.get("first_seen", "")),
            str(row.get("material_id", "")),
        )
    return sorted(materials, key=key)[0]


def _allocate(
    span: tuple[datetime, datetime], rows: list[dict[str, Any]], elevator: str
) -> tuple[list[dict[str, Any]], list[tuple[datetime, datetime]]]:
    """把区间按材料边界切小段，每段只由一份材料计入运行量。

    返回 (计入明细, 已覆盖的小段)。重叠补传不会重复计数。
    """
    hits = _cover(span, rows, elevator)
    details: list[dict[str, Any]] = []
    covered: list[tuple[datetime, datetime]] = []
    for start, end in elementary_ranges(span[0], span[1], [_span(row) for row in hits]):
        covering = [row for row in hits if intersect((start, end), _span(row))]
        if not covering:
            continue
        chosen = _choose(covering)
        material_span = _span(chosen)
        length = minutes_between(*material_span)
        runs = chosen.get("运行量", 0)
        share = runs * minutes_between(start, end) / length if length else 0
        details.append({
            "区间": _fmt(start, end),
            "material_id": chosen["material_id"],
            "运行量": round(share, 2),
            "来源": chosen.get("来源", ""),
        })
        covered.append((start, end))
    return details, covered


def _segment_basis(case: dict[str, Any], segment_no: int) -> list[dict[str, Any]]:
    return [
        entry for entry in case.get("basis", [])
        if int(entry.get("segment_no", 0)) == segment_no
    ]


# ---------------------------------------------------------------- 区间评估

def _evaluate(case: dict[str, Any], segment: dict[str, Any]) -> dict[str, Any]:
    materials = _materials(case["case_no"])
    checks = _checks(case["case_no"])
    span = _span(segment)
    elevator = segment["elevator"]
    entries = _segment_basis(case, int(segment["segment_no"]))
    valid = [entry for entry in entries if not entry.get("失效")]
    settled = bool(valid) and not segment.get("待重核")
    if settled:
        details = list(valid[-1].get("计入明细", []))
        covered = _covered_from(details)
    else:
        details, covered = _allocate(span, materials, elevator)
    remaining = subtract(span, covered)

    own_checks = [
        check for check in checks
        if int(check.get("segment_no", 0)) == int(segment["segment_no"])
        and check.get("状态") in ACTIVE_CHECK
    ]
    check_ranges = merge_ranges(
        [piece for check in own_checks for piece in _check_ranges(check)]
    )
    uncovered = subtract(span, covered + check_ranges)

    recheck = bool(segment.get("待重核"))
    full = not remaining

    if full:
        if settled:
            status = SEGMENT_SETTLED
        elif recheck:
            status = SEGMENT_RECHECK
        else:
            status = SEGMENT_READY
    elif not uncovered:
        evidenced = all(
            check.get("状态") == CHECK_EVIDENCE for check in own_checks
        ) if own_checks else False
        status = SEGMENT_CHECKED if evidenced else SEGMENT_CHECKING
    else:
        status = SEGMENT_RECHECK if recheck else SEGMENT_WAIT
    if segment.get("已补查"):
        status = SEGMENT_CHECKED if not uncovered else status

    return {
        "status": status,
        "details": details,
        "covered": covered,
        "remaining": remaining,
        "uncovered": uncovered,
        "checks": own_checks,
        "basis": entries,
        "runs": round(sum(item["运行量"] for item in details), 2),
    }


def _covered_from(details: list[dict[str, Any]]) -> list[tuple[datetime, datetime]]:
    covered = []
    for item in details:
        left, _, right = str(item["区间"]).partition(" ~ ")
        covered.append((parse_time(left), parse_time(right)))
    return merge_ranges(covered)


def _check_ranges(check: dict[str, Any]) -> list[tuple[datetime, datetime]]:
    base = check["采样日期"]
    return [
        (parse_time(item["起始"], base), parse_time(item["结束"], base))
        for item in check.get("区间段", [])
    ]


def _segment_view(case: dict[str, Any], segment: dict[str, Any]) -> dict[str, Any]:
    state = _evaluate(case, segment)
    view = {
        "id": segment["id"],
        "segment_no": segment["segment_no"],
        "elevator": segment["elevator"],
        "采样日期": segment["采样日期"],
        "区间": _fmt(*_span(segment)),
        "状态": state["status"],
        "status": state["status"],
        "运行量": state["runs"],
        "已覆盖区间": _fmt_ranges(state["covered"]),
        "缺段": _fmt_ranges(state["remaining"]),
        "待现场核查": _fmt_ranges(state["uncovered"]),
        "计入明细": state["details"],
        "依据": state["basis"],
        "核查": [_check_view(check) for check in state["checks"]],
        "待重核": bool(segment.get("待重核")),
        "pending": state["status"] not in (SEGMENT_SETTLED, SEGMENT_CHECKED),
        "abnormal": bool(segment.get("待重核")),
    }
    return view


def _case_status(case: dict[str, Any], views: list[dict[str, Any]]) -> str:
    if any(view["待重核"] for view in views):
        return CASE_RECHECK
    if all(view["status"] in (SEGMENT_SETTLED, SEGMENT_CHECKED) for view in views):
        return CASE_DONE
    return CASE_WAIT


def _check_view(check: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": check["id"],
        "check_no": check.get("check_no"),
        "case_no": check["case_no"],
        "segment_no": check["segment_no"],
        "elevator": check["elevator"],
        "采样日期": check["采样日期"],
        "区间": check.get("区间"),
        "区间段": [
            {"区间": item.get("区间"), "起始": item.get("起始"), "结束": item.get("结束")}
            for item in check.get("区间段", [])
        ],
        "状态": check["状态"],
        "status": check["状态"],
        "领取人": check.get("领取人", ""),
        "领取时间": check.get("领取时间", ""),
        "取证时间": check.get("取证时间", ""),
        "gps": check.get("gps", ""),
        "证据": check.get("证据", []),
        "备注": check.get("备注", ""),
        "pending": check["状态"] in (CHECK_WAIT, CHECK_CLAIMED),
    }


def _case_view(case: dict[str, Any]) -> dict[str, Any]:
    views = [_segment_view(case, segment) for segment in _segments(case["case_no"])]
    status = _case_status(case, views)
    materials = _materials(case["case_no"])
    return {
        "case_no": case["case_no"],
        "elevator": case["elevator"],
        "采样日期": case["采样日期"],
        "采样时段": case.get("区间"),
        "原收件号": case.get("原收件号", ""),
        "故障": case.get("故障", ""),
        "报修人": case.get("报修人", ""),
        "状态": status,
        "status": status,
        "区间数": len(views),
        "区间": views,
        "材料": [
            {
                "material_id": row["material_id"],
                "归属梯": _elevator(row),
                "采样日期": row["采样日期"],
                "区间": _fmt(*_span(row)),
                "运行量": row.get("运行量", 0),
                "来源": row.get("来源", ""),
                "可验原件": _is_original(row),
                "状态": row.get("状态", MATERIAL_OK),
                "submission_ids": list(row.get("submission_ids", [])),
                "更正原因": row.get("更正原因", ""),
            }
            for row in materials
        ],
        "结清依据": case.get("basis", []),
        "核查": [_check_view(check) for check in _checks(case["case_no"])],
        "待办": {
            "待领取核查": [
                _check_view(check) for check in _checks(case["case_no"])
                if check["状态"] == CHECK_WAIT
            ],
            "已领取核查": [
                _check_view(check) for check in _checks(case["case_no"])
                if check["状态"] == CHECK_CLAIMED
            ],
            "已取证核查": [
                _check_view(check) for check in _checks(case["case_no"])
                if check["状态"] == CHECK_EVIDENCE
            ],
            "待结清区间": [
                {"segment_no": view["segment_no"], "区间": view["区间"],
                 "状态": view["status"], "缺段": view["缺段"]}
                for view in views if view["status"] in (SEGMENT_READY, SEGMENT_WAIT)
            ],
            "待重核区间": [
                {"segment_no": view["segment_no"], "区间": view["区间"],
                 "状态": view["status"], "缺段": view["缺段"]}
                for view in views if view["status"] == SEGMENT_RECHECK
            ],
            "补查中区间": [
                {"segment_no": view["segment_no"], "区间": view["区间"],
                 "待现场核查": view["待现场核查"]}
                for view in views if view["status"] == SEGMENT_CHECKING
            ],
        },
        "运行量核对": {
            "按区间去重": round(sum(view["运行量"] for view in views), 2),
            "补传原始合计": round(sum(float(row.get("运行量", 0)) for row in materials), 2),
        },
        "交班": case.get("handovers", []),
        "pending": status != CASE_DONE,
        "abnormal": status == CASE_RECHECK,
    }


# ---------------------------------------------------------------- 登记

class CaseInput(BaseModel):
    case_no: str = Field(min_length=1)
    elevator: str = Field(min_length=1)
    sample_date: str = Field(min_length=1)
    start_time: str = Field(min_length=1)
    end_time: str = Field(min_length=1)
    cut_at: str = ""
    segment_cuts: list[str] = Field(default_factory=list)
    fault: str = ""
    reporter: str = ""
    original_receipt: str = ""


def _cuts(
    sample_date: str,
    start: datetime,
    end: datetime,
    cut_at: str,
    segment_cuts: list[str],
) -> list[datetime]:
    """采样时段内的切分点；未给切分点时按采样中点切两段。"""
    points = [start, end]
    for raw in ([cut_at] if cut_at else []) + list(segment_cuts):
        cut = parse_time(raw, sample_date)
        if not start < cut < end:
            raise HTTPException(422, detail=f"切分点 {raw} 必须落在采样时段内")
        points.append(cut)
    points = sorted(set(points))
    if len(points) == 2:
        points.insert(1, start + (end - start) / 2)
    return sorted(set(points))


@router.post("/cases")
def create_case(payload: CaseInput):
    """登记原始报修，并把采样时段切成若干区间（同一报修、分别结清）。"""
    start, end = _parse_pair(payload.sample_date, payload.start_time, payload.end_time)
    points = _cuts(payload.sample_date, start, end, payload.cut_at, payload.segment_cuts)
    existing = next(
        (r for r in store.rows(CASE) if r.get("case_no") == payload.case_no), None
    )
    if existing:
        return {"ok": True, "case": _case_view(existing), "message": "报修已存在，沿用原记录"}
    with store.edit(CASE):
        rows = store.rows(CASE)
        case = {
            "id": max((int(r.get("id", 0)) for r in rows), default=0) + 1,
            "case_no": payload.case_no,
            "elevator": payload.elevator,
            "采样日期": payload.sample_date,
            "起始时刻": format_time(start),
            "结束时刻": format_time(end),
            "区间": _fmt(start, end),
            "故障": payload.fault,
            "报修人": payload.reporter,
            "原收件号": payload.original_receipt,
            "basis": [],
            "handovers": [],
            "status": CASE_WAIT,
            "pending": True,
            "abnormal": False,
        }
        rows.append(case)
    with store.edit(SEGMENT):
        rows = store.rows(SEGMENT)
        base = max((int(r.get("id", 0)) for r in rows), default=0)
        for number, (left, right) in enumerate(zip(points, points[1:]), start=1):
            rows.append({
                "id": base + number,
                "case_no": payload.case_no,
                "segment_no": number,
                "elevator": payload.elevator,
                "采样日期": payload.sample_date,
                "起始时刻": format_time(left),
                "结束时刻": format_time(right),
                "区间": _fmt(left, right),
                "待重核": False,
                "status": SEGMENT_WAIT,
                "pending": True,
                "abnormal": False,
            })
    return {"ok": True, "case": _case_view(_case(payload.case_no))}


# ---------------------------------------------------------------- 材料补送

class MaterialInput(BaseModel):
    case_no: str = Field(min_length=1)
    material_id: str = Field(min_length=1)
    elevator: str = Field(min_length=1)
    sample_date: str = Field(min_length=1)
    start_time: str = Field(min_length=1)
    end_time: str = Field(min_length=1)
    runs: int = Field(ge=0, description="该材料时段内的运行量")
    source: str = Field(min_length=1, description="来源，含“原件”可作可验原件")
    mode: str = "补传"
    part: str = ""


def _material_payload(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "case_no": row["case_no"],
        "material_id": row["material_id"],
        "elevator": row.get("elevator"),
        "sample_date": row["采样日期"],
        "start_time": row["起始时刻"],
        "end_time": row["结束时刻"],
        "runs": row.get("运行量", 0),
        "source": row.get("来源", ""),
        "mode": row.get("监测方式", ""),
        "part": row.get("取样部位", ""),
    }


def _differs(row: dict[str, Any], payload: MaterialInput) -> bool:
    return any(
        str(row.get(field, "")) != str(expected)
        for field, expected in [
            ("归属梯", payload.elevator),
            ("采样日期", payload.sample_date),
            ("起始时刻", payload.start_time),
            ("结束时刻", payload.end_time),
            ("运行量", payload.runs),
            ("来源", payload.source),
            ("监测方式", payload.mode),
            ("取样部位", payload.part),
        ]
    )


@router.post("/materials")
def submit_material(payload: MaterialInput):
    """补送材料；同一编号同一内容重复补送只回原记录，不重复计数。

    监测更正后重新投递原件，只登记为补送记录，不会被当成新的核定依据。
    """
    _case(payload.case_no)
    _parse_pair(payload.sample_date, payload.start_time, payload.end_time)
    with store.edit(MATERIAL):
        rows = store.rows(MATERIAL)
        existing = next(
            (r for r in rows if r.get("material_id") == payload.material_id), None
        )
        if existing:
            if _differs(existing, payload):
                raise HTTPException(409, detail=f"材料 {payload.material_id} 已用于另一内容")
            return {
                "ok": True,
                "duplicate": True,
                "material": _material_view(existing),
                "message": "重复补送，沿用原记录",
            }
        submission = f"SUB-{max((int(r.get('submission', 0)) for r in rows), default=0) + 1:04d}"
        record = {
            "id": max((int(r.get("id", 0)) for r in rows), default=0) + 1,
            "submission": int(submission.split("-")[-1]),
            "case_no": payload.case_no,
            "material_id": payload.material_id,
            "elevator": payload.elevator,
            "归属梯": payload.elevator,
            "采样日期": payload.sample_date,
            "起始时刻": payload.start_time,
            "结束时刻": payload.end_time,
            "运行量": payload.runs,
            "来源": payload.source,
            "监测方式": payload.mode,
            "取样部位": payload.part,
            "可验原件": "原件" in payload.source,
            "状态": MATERIAL_OK,
            "submission_ids": [submission],
            "first_seen": _now(),
            "更正原因": "",
            "更正前梯": "",
            "status": MATERIAL_OK,
            "pending": False,
            "abnormal": False,
        }
        rows.append(record)
    return {"ok": True, "duplicate": False, "material": _material_view(record)}


def _material_view(row: dict[str, Any]) -> dict[str, Any]:
    view = _material_payload(row)
    view.update({
        "id": row["id"],
        "归属梯": _elevator(row),
        "可验原件": _is_original(row),
        "状态": row.get("状态", MATERIAL_OK),
        "submission_ids": list(row.get("submission_ids", [])),
        "更正原因": row.get("更正原因", ""),
        "更正前梯": row.get("更正前梯", ""),
        "区间": _fmt(*_span(row)),
        "pending": False,
        "abnormal": row.get("状态") == MATERIAL_CORRECTED,
    })
    return view


class CorrectionInput(BaseModel):
    elevator: str = Field(min_length=1, description="监测更正后的归属梯")
    reason: str = ""


@router.post("/materials/{material_id}/correction")
def correct_material(material_id: str, payload: CorrectionInput):
    """监测更正材料归属梯；已据此结清的区间回到“待重核”。"""
    with store.edit(MATERIAL):
        rows = store.rows(MATERIAL)
        record = next((r for r in rows if r.get("material_id") == material_id), None)
        if record is None:
            raise HTTPException(404, detail=f"材料 {material_id} 不存在")
        effective = record.get("更正前梯") or _elevator(record)
        if (
            record.get("状态") == MATERIAL_CORRECTED
            and payload.elevator == _elevator(record)
        ):
            return {"ok": True, "duplicate": True, "material": _material_view(record)}
        if record.get("状态") == MATERIAL_CORRECTED:
            raise HTTPException(409, detail="该更正已生效，不能再次改动归属")
        previous = _elevator(record)
        if previous == payload.elevator:
            raise HTTPException(422, detail="更正后的归属梯与原梯相同")
        record["更正前梯"] = previous
        record["归属梯"] = payload.elevator
        record["更正原因"] = payload.reason or f"监测更正为 {payload.elevator}"
        record["状态"] = MATERIAL_CORRECTED
        record["abnormal"] = True
        record["status"] = MATERIAL_CORRECTED
    affected = _invalidate_basis(previous, material_id)
    return {
        "ok": True,
        "duplicate": False,
        "material": _material_view(record),
        "影响区间": affected,
        "message": "更正已登记，原梯已结清区间转待重核",
    }


def _invalidate_basis(elevator: str, material_id: str) -> list[str]:
    """把引用已更正材料的结清依据标记失效，并让对应区间回到待重核。

    只按“结清那一刻记下的依据”判断，因此上班据以结清的材料一旦被
    更正，该区间必然重开；其他区间与其他材料不受影响。
    """
    affected: list[str] = []
    cases = [row for row in store.rows(CASE) if row.get("elevator") == elevator]
    for case in cases:
        entries = [
            entry for entry in case.get("basis", [])
            if not entry.get("失效")
            and any(
                item["material_id"] == material_id
                for item in entry.get("计入明细", [])
            )
        ]
        if not entries:
            continue
        affected.extend(
            item["区间"]
            for entry in entries
            for item in entry.get("计入明细", [])
            if item["material_id"] == material_id
        )
        with store.edit(CASE):
            target = next(
                (r for r in store.rows(CASE) if r.get("case_no") == case["case_no"]),
                None,
            )
            if target is None:
                continue
            for entry in target.get("basis", []):
                if not entry.get("失效") and any(
                    item["material_id"] == material_id
                    for item in entry.get("计入明细", [])
                ):
                    entry["失效"] = True
                    entry["失效原因"] = (
                        f"材料 {material_id} 经监测更正为 {elevator} 以外电梯"
                    )
        segment_numbers = {int(entry["segment_no"]) for entry in entries}
        with store.edit(SEGMENT):
            for segment in store.rows(SEGMENT):
                if segment.get("case_no") != case["case_no"]:
                    continue
                if int(segment["segment_no"]) in segment_numbers:
                    segment["待重核"] = True
                    segment["重核原因"] = f"依据材料 {material_id} 归属被更正"
                    segment["abnormal"] = True
    return sorted(set(affected))


# ---------------------------------------------------------------- 结清 / 重开

class SettleInput(BaseModel):
    operator: str = ""
    shift: str = ""
    note: str = ""


@router.post("/cases/{case_no}/segments/{segment_no}/settle")
def settle_segment(case_no: str, segment_no: int, payload: SettleInput):
    """结清区间：必须已被本梯材料补齐，且其中有可验原件。"""
    case = _case(case_no)
    segment = next(
        (r for r in _segments(case_no) if int(r["segment_no"]) == segment_no), None
    )
    if segment is None:
        raise HTTPException(404, detail=f"报修 {case_no} 无区间 {segment_no}")
    state = _evaluate(case, segment)
    if state["status"] == SEGMENT_SETTLED and not segment.get("待重核"):
        return {"ok": True, "duplicate": True, "segment": _segment_view(case, segment)}
    if state["remaining"]:
        raise HTTPException(409, detail={
            "message": "区间尚未补齐，不能结清",
            "缺段": _fmt_ranges(state["remaining"]),
        })
    if not any(
        _is_original(row)
        for row in _cover(_span(segment), _materials(case_no), segment["elevator"])
    ):
        raise HTTPException(409, detail="缺少可验原件，不能结清")
    if not state["details"]:
        raise HTTPException(409, detail="没有可用于结清的材料")
    provenance = {
        row["material_id"]: (_elevator(row), _is_original(row))
        for row in _materials(case_no)
    }
    details = [
        dict(item, 可验原件=provenance[item["material_id"]][1])
        for item in state["details"]
    ]
    entry = {
        "segment_no": segment_no,
        "区间": segment["区间"],
        "计入明细": details,
        "运行量": round(sum(item["运行量"] for item in state["details"]), 2),
        "可验原件": any(item["可验原件"] for item in details),
        "操作人": payload.operator,
        "班次": payload.shift,
        "时间": _now(),
        "失效": False,
        "备注": payload.note,
    }
    with store.edit(CASE):
        target = next(r for r in store.rows(CASE) if r.get("case_no") == case_no)
        target["basis"] = [
            old for old in target.get("basis", [])
            if int(old.get("segment_no", 0)) != segment_no or old.get("失效")
        ] + [entry]
    with store.edit(SEGMENT):
        target = next(
            (r for r in store.rows(SEGMENT)
             if r.get("case_no") == case_no and int(r["segment_no"]) == segment_no), None
        )
        if target:
            target["待重核"] = False
            target["重核原因"] = ""
            target["abnormal"] = False
            target["status"] = SEGMENT_SETTLED
            target["pending"] = False
    current = next(
        r for r in _segments(case_no) if int(r["segment_no"]) == segment_no
    )
    return {
        "ok": True,
        "duplicate": False,
        "segment": _segment_view(_case(case_no), current),
    }


class ReopenInput(BaseModel):
    operator: str = ""
    shift: str = ""
    reason: str = ""


@router.post("/cases/{case_no}/reopen")
def reopen_case(case_no: str, payload: ReopenInput):
    """重开原报修：查明上班依据，把需补查区间接回原案，保留已发生的现场领取与取证。"""
    case = _case(case_no)
    views = [_segment_view(case, segment) for segment in _segments(case_no)]
    basis_audit = list(case.get("basis", []))
    affected = [
        view for view in views
        if view["待重核"] or view["status"] in (SEGMENT_WAIT, SEGMENT_RECHECK)
    ]
    created: list[dict[str, Any]] = []
    for view in affected:
        segment = next(
            r for r in _segments(case_no) if int(r["segment_no"]) == view["segment_no"]
        )
        state = _evaluate(case, segment)
        needed = state["uncovered"]
        if not needed:
            continue
        created.extend(_ensure_checks(case, segment, needed, payload.operator))
    remaining = any(
        view["status"] not in (SEGMENT_SETTLED, SEGMENT_CHECKED) for view in views
    )
    with store.edit(CASE):
        target = next(r for r in store.rows(CASE) if r.get("case_no") == case_no)
        target["状态"] = CASE_RECHECK if remaining else _case_status(case, views)
        target["status"] = target["状态"]
        target["pending"] = target["状态"] != CASE_DONE
        target["abnormal"] = target["状态"] == CASE_RECHECK
        target["reopen_log"] = list(target.get("reopen_log", [])) + [{
            "时间": _now(),
            "操作人": payload.operator,
            "班次": payload.shift,
            "原因": payload.reason,
        }]
    return {
        "ok": True,
        "case": _case_view(_case(case_no)),
        "重开": True,
        "上班结清依据": basis_audit,
        "接回区间": [_fmt_ranges(_check_ranges(check)) for check in created],
        "保留核查": [
            _check_view(check) for check in _checks(case_no)
            if check["状态"] in (CHECK_CLAIMED, CHECK_EVIDENCE)
        ],
    }


def _overlapping_checks(
    rows: list[dict[str, Any]],
    case_no: str,
    segment_no: int,
    start: datetime,
    end: datetime,
) -> list[dict[str, Any]]:
    hits = []
    for check in rows:
        if (
            check.get("case_no") != case_no
            or int(check.get("segment_no", 0)) != int(segment_no)
            or check.get("状态") not in ACTIVE_CHECK
        ):
            continue
        if any(intersect((start, end), piece) for piece in _check_ranges(check)):
            hits.append(check)
    return hits


def _ensure_checks(
    case: dict[str, Any],
    segment: dict[str, Any],
    needed: list[tuple[datetime, datetime]],
    operator: str,
) -> list[dict[str, Any]]:
    """对仍需核查的小段建核查单；与已有核查重叠的部分不重复派单。"""
    created: list[dict[str, Any]] = []
    with store.edit(CHECK):
        rows = store.rows(CHECK)
        for start, end in needed:
            overlap = _overlapping_checks(rows, case["case_no"], segment["segment_no"], start, end)
            if overlap:
                continue
            number = max(
                (int(r.get("check_seq", 0)) for r in rows
                 if r.get("case_no") == case["case_no"]), default=0,
            ) + 1
            check = {
                "id": max((int(r.get("id", 0)) for r in rows), default=0) + 1,
                "check_seq": number,
                "check_no": f"CHK-{case['case_no']}-{number:02d}",
                "case_no": case["case_no"],
                "segment_no": segment["segment_no"],
                "elevator": segment["elevator"],
                "采样日期": segment["采样日期"],
                "区间段": [{
                    "区间": _fmt(start, end),
                    "起始": format_time(start),
                    "结束": format_time(end),
                }],
                "区间": _fmt(start, end),
                "状态": CHECK_WAIT,
                "领取人": "",
                "领取时间": "",
                "取证时间": "",
                "gps": "",
                "证据": [],
                "备注": "",
                "status": CHECK_WAIT,
                "pending": True,
                "abnormal": False,
            }
            rows.append(check)
            created.append(check)
    return created


class CloseInput(BaseModel):
    operator: str = ""
    shift: str = ""


@router.post("/cases/{case_no}/close")
def close_case(case_no: str, payload: CloseInput):
    """结清整张报修：每个区间都必须已结清或已补查取证。"""
    case = _case(case_no)
    views = [_segment_view(case, segment) for segment in _segments(case_no)]
    blocked = [
        view for view in views
        if view["status"] not in (SEGMENT_SETTLED, SEGMENT_CHECKED)
    ]
    if blocked:
        raise HTTPException(409, detail={
            "message": "仍有区间未结清或未取证，不能关闭整张报修",
            "区间": [
                {"segment_no": view["segment_no"], "状态": view["status"],
                 "缺段": view["缺段"], "待现场核查": view["待现场核查"]}
                for view in blocked
            ],
        })
    with store.edit(CASE):
        target = next(r for r in store.rows(CASE) if r.get("case_no") == case_no)
        target["状态"] = CASE_DONE
        target["status"] = CASE_DONE
        target["pending"] = False
        target["abnormal"] = False
        target["closed_at"] = _now()
        target["closed_by"] = payload.operator
    return {"ok": True, "case": _case_view(_case(case_no))}


# ---------------------------------------------------------------- 现场核查

class CheckClaimInput(BaseModel):
    worker: str = Field(min_length=1)
    note: str = ""


@router.post("/cases/{case_no}/segments/{segment_no}/checks")
def claim_check(case_no: str, segment_no: int, payload: CheckClaimInput):
    """在原报修上领取该区间的现场核查；同一区间重复领取回原核查，不另派现场。"""
    case = _case(case_no)
    segment = next(
        (r for r in _segments(case_no) if int(r["segment_no"]) == segment_no), None
    )
    if segment is None:
        raise HTTPException(404, detail=f"报修 {case_no} 无区间 {segment_no}")
    state = _evaluate(case, segment)
    needed = state["uncovered"]
    # 同一区间已有未完成的核查时一律沿用，不因材料变化另开现场。
    outstanding = [check for check in _checks(case_no)
                   if int(check.get("segment_no", 0)) == segment_no
                   and check.get("状态") in ACTIVE_CHECK]
    if needed and not outstanding:
        _ensure_checks(case, segment, needed, payload.worker)
        state = _evaluate(case, segment)
        outstanding = state["checks"]
    if not needed and not outstanding:
        raise HTTPException(409, detail="该区间已由材料补齐，无需现场核查")
    claimed = [check for check in outstanding if check["状态"] == CHECK_CLAIMED]
    if claimed:
        same = [check for check in claimed if check.get("领取人") == payload.worker]
        if same:
            return {"ok": True, "duplicate": True, "check": _check_view(same[0])}
        raise HTTPException(409, detail={
            "message": f"该区间已由 {claimed[0].get('领取人')} 领取，不能另派相同现场",
            "check": _check_view(claimed[0]),
        })
    waiting = [check for check in outstanding if check["状态"] == CHECK_WAIT]
    if not waiting:
        raise HTTPException(409, detail="该区间已取证，无需再次派单")
    check = waiting[0]
    with store.edit(CHECK):
        target = next(r for r in store.rows(CHECK) if r.get("id") == check["id"])
        target["状态"] = CHECK_CLAIMED
        target["status"] = CHECK_CLAIMED
        target["领取人"] = payload.worker
        target["领取时间"] = _now()
        target["备注"] = payload.note
        target["pending"] = True
    return {
        "ok": True,
        "duplicate": False,
        "check": _check_view(target),
        "case_status": _case_status(case, [_segment_view(case, item) for item in _segments(case_no)]),
    }


class EvidenceInput(BaseModel):
    worker: str = Field(min_length=1)
    gps: str = ""
    evidence: list[str] = Field(default_factory=list)
    note: str = ""


@router.post("/checks/{check_id}/evidence")
def submit_evidence(check_id: int, payload: EvidenceInput):
    """提交现场取证；只允许领取人本人提交，重复提交同一证据不重复计数。"""
    with store.edit(CHECK):
        target = next((r for r in store.rows(CHECK) if int(r.get("id", 0)) == check_id), None)
        if target is None:
            raise HTTPException(404, detail=f"核查单 {check_id} 不存在")
        if target["状态"] == CHECK_EVIDENCE:
            if payload.worker == target.get("领取人"):
                return {"ok": True, "duplicate": True, "check": _check_view(target)}
            raise HTTPException(409, detail="该核查单已由他人取证")
        if target["状态"] != CHECK_CLAIMED:
            raise HTTPException(409, detail="核查单尚未领取，不能取证")
        if payload.worker != target.get("领取人"):
            raise HTTPException(409, detail={
                "message": f"核查单由 {target.get('领取人')} 领取，须由领取人取证",
            })
        if not payload.evidence and not payload.gps:
            raise HTTPException(422, detail="取证需至少提供 GPS 或证据清单")
        target["状态"] = CHECK_EVIDENCE
        target["status"] = CHECK_EVIDENCE
        target["取证时间"] = _now()
        target["gps"] = payload.gps
        target["证据"] = sorted(set(payload.evidence))
        target["备注"] = payload.note or target.get("备注", "")
        target["pending"] = False
    case = _case(target["case_no"])
    with store.edit(SEGMENT):
        segment = next(
            (r for r in store.rows(SEGMENT)
             if r.get("case_no") == target["case_no"]
             and int(r["segment_no"]) == int(target["segment_no"])), None
        )
        if segment:
            state = _evaluate(case, segment)
            if state["status"] in (SEGMENT_CHECKED, SEGMENT_SETTLED):
                segment["已补查"] = True
                segment["待重核"] = False
                segment["status"] = state["status"]
                segment["pending"] = False
    return {"ok": True, "duplicate": False, "check": _check_view(target)}


# ---------------------------------------------------------------- 交班与核对

class HandoverInput(BaseModel):
    shift: str = Field(min_length=1, description="交班班次，例如 夜班/早班")
    operator: str = ""
    next_shift: str = ""
    note: str = ""


@router.post("/handover")
def handover(payload: HandoverInput):
    """交班盘点：按区间、运行量、待办核对两班；重复交班不重复计数。"""
    cases = [
        _case_view(row) for row in store.rows(CASE)
        if row.get("状态") != CASE_DONE or row.get("pending")
    ]
    open_cases = [
        view for view in cases
        if view["状态"] != CASE_DONE
    ]
    handover_view = {
        "shift": payload.shift,
        "operator": payload.operator,
        "next_shift": payload.next_shift,
        "cases": open_cases,
        "summary": {
            "报修数": len(open_cases),
            "区间数": sum(view["区间数"] for view in open_cases),
            "已结清区间": sum(
                1 for view in open_cases for item in view["区间"]
                if item["status"] == SEGMENT_SETTLED
            ),
            "待补传区间": sum(
                1 for view in open_cases for item in view["区间"]
                if item["status"] == SEGMENT_WAIT
            ),
            "待重核区间": sum(
                1 for view in open_cases for item in view["区间"]
                if item["status"] == SEGMENT_RECHECK
            ),
            "补查中区间": sum(
                1 for view in open_cases for item in view["区间"]
                if item["status"] == SEGMENT_CHECKING
            ),
            "已补查区间": sum(
                1 for view in open_cases for item in view["区间"]
                if item["status"] == SEGMENT_CHECKED
            ),
            "待领取核查": sum(len(view["待办"]["待领取核查"]) for view in open_cases),
            "已领取核查": sum(len(view["待办"]["已领取核查"]) for view in open_cases),
            "已取证核查": sum(len(view["待办"]["已取证核查"]) for view in open_cases),
            "待结清区间": sum(len(view["待办"]["待结清区间"]) for view in open_cases),
            "运行量合计": round(sum(
                view["运行量核对"]["按区间去重"] for view in open_cases), 2),
            "补传原始合计": round(sum(
                view["运行量核对"]["补传原始合计"] for view in open_cases), 2),
        },
    }
    recorded = False
    for view in open_cases:
        with store.edit(CASE):
            target = next(
                (r for r in store.rows(CASE) if r.get("case_no") == view["case_no"]), None
            )
            if target is None:
                continue
            log = list(target.get("handovers", []))
            if any(
                item.get("shift") == payload.shift and item.get("operator") == payload.operator
                for item in log
            ):
                continue
            log.append({
                "shift": payload.shift,
                "operator": payload.operator,
                "next_shift": payload.next_shift,
                "时间": _now(),
                "note": payload.note,
                "summary": handover_view["summary"],
            })
            target["handovers"] = log
            recorded = True
    handover_view["recorded"] = recorded
    return {"ok": True, **handover_view}


@router.get("/cases/{case_no}")
def get_case(case_no: str):
    return _case_view(_case(case_no))


@router.get("/list/cases")
def list_cases(status: str | None = None):
    rows = [_case_view(row) for row in store.rows(CASE)]
    if status:
        rows = [row for row in rows if row["状态"] == status]
    return {"items": rows, "total": len(rows)}


@router.get("/list/materials")
def list_materials(case_no: str | None = None):
    rows = [
        _material_view(row) for row in store.rows(MATERIAL)
        if not case_no or row.get("case_no") == case_no
    ]
    return {"items": rows, "total": len(rows)}


@router.get("/list/checks")
def list_checks(case_no: str | None = None, status: str | None = None):
    rows = [
        _check_view(row) for row in store.rows(CHECK)
        if (not case_no or row.get("case_no") == case_no)
        and (not status or row.get("状态") == status)
    ]
    return {"items": rows, "total": len(rows)}
