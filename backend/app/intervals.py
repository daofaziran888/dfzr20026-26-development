"""采样时段区间运算：解析时间点、区间并集、补集和按分钟切分。

补传材料往往互相部分重叠，只有先把区间按边界切成互不重叠的小段，
才能判断“哪个区间确实补齐”，也才能避免把重叠的运行量重复计入。
"""
from __future__ import annotations

from datetime import datetime

STAMP = "%Y-%m-%d %H:%M"
_FULL_FORMATS = (
    "%Y-%m-%d %H:%M",
    "%Y-%m-%d %H:%M:%S",
    "%Y-%m-%dT%H:%M",
    "%Y-%m-%dT%H:%M:%S",
)
_TIME_FORMATS = ("%H:%M", "%H:%M:%S")


def parse_time(value: str, base_date: str | None = None) -> datetime:
    """接受完整时间或只有时分的时间；只有时分时借用采样日期。"""
    text = str(value or "").strip()
    if not text:
        raise ValueError("时间不能为空")
    for fmt in _FULL_FORMATS:
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            pass
    if base_date:
        try:
            base = datetime.fromisoformat(str(base_date).strip())
        except ValueError as exc:
            raise ValueError(f"采样日期无法识别：{base_date}（请使用 YYYY-MM-DD）") from exc
        for fmt in _TIME_FORMATS:
            try:
                parsed = datetime.strptime(text, fmt)
            except ValueError:
                continue
            return datetime.combine(base.date(), parsed.time())
    raise ValueError(f"时间格式无法识别：{text}（请使用 YYYY-MM-DD HH:MM 或 HH:MM）")


def format_time(value: datetime) -> str:
    return value.strftime(STAMP)


def minutes_between(start: datetime, end: datetime) -> float:
    return (end - start).total_seconds() / 60


def merge_ranges(ranges: list[tuple[datetime, datetime]]) -> list[tuple[datetime, datetime]]:
    """把相交或首尾相接的区间合并，得到规范化的并集。"""
    ordered = sorted((start, end) for start, end in ranges if start < end)
    merged: list[tuple[datetime, datetime]] = []
    for start, end in ordered:
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged


def intersect(
    left: tuple[datetime, datetime], right: tuple[datetime, datetime]
) -> tuple[datetime, datetime] | None:
    start = max(left[0], right[0])
    end = min(left[1], right[1])
    return (start, end) if start < end else None


def subtract(
    base: tuple[datetime, datetime], cuts: list[tuple[datetime, datetime]]
) -> list[tuple[datetime, datetime]]:
    """返回 base 中未被 cuts 覆盖的区间。"""
    remaining = [base]
    for cut_start, cut_end in merge_ranges(cuts):
        pieces: list[tuple[datetime, datetime]] = []
        for start, end in remaining:
            if cut_end <= start or cut_start >= end:
                pieces.append((start, end))
                continue
            if start < cut_start:
                pieces.append((start, cut_start))
            if cut_end < end:
                pieces.append((cut_end, end))
        remaining = pieces
    return remaining


def boundaries(
    start: datetime, end: datetime, ranges: list[tuple[datetime, datetime]]
) -> list[datetime]:
    points = {start, end}
    for range_start, range_end in ranges:
        if start < range_start < end:
            points.add(range_start)
        if start < range_end < end:
            points.add(range_end)
    return sorted(points)


def elementary_ranges(
    start: datetime, end: datetime, ranges: list[tuple[datetime, datetime]]
) -> list[tuple[datetime, datetime]]:
    """在给定区间内按所有边界切成互不重叠的小段。"""
    points = boundaries(start, end, ranges)
    return list(zip(points, points[1:]))


def total_minutes(ranges: list[tuple[datetime, datetime]]) -> float:
    return sum(minutes_between(start, end) for start, end in ranges)


def covered_minutes(
    interval: tuple[datetime, datetime], ranges: list[tuple[datetime, datetime]]
) -> float:
    return total_minutes([part for part in (
        intersect(interval, r) for r in ranges) if part])
