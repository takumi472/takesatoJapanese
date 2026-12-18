"""
app/common/holidays.txt からお休み（休講日）を読み込み、
生徒・スタッフの出欠対象から除外するための共通ユーティリティ。
"""
from datetime import date, timedelta
import os
import re


_DATE_LINE_RE = re.compile(
    r"^\s*(\d{4})\s*[-/.年]\s*(\d{1,2})\s*[-/.月]\s*(\d{1,2})日?(?:\s*[|｜]\s*(.*))?$"
)


def get_holidays_file_path() -> str:
    """app/common/holidays.txt の絶対パスを返す。"""
    base_dir = os.path.dirname(os.path.abspath(__file__))
    return os.path.join(base_dir, "common", "holidays.txt")


def get_holidays_map(file_path: str | None = None) -> dict[date, str]:
    """
    holidays.txt を読み込み、{date: 理由文字列} の辞書を返す。
    ファイルが存在しない場合は空辞書を返す。
    """
    path = file_path or get_holidays_file_path()
    holidays: dict[date, str] = {}
    if not os.path.exists(path):
        return holidays

    try:
        with open(path, "r", encoding="utf-8") as f:
            for raw_line in f:
                line = raw_line.strip()
                if not line or line.startswith("#"):
                    continue
                # 行途中コメント（#以降）を除去
                if "#" in line:
                    line = line.split("#", 1)[0].strip()
                if not line:
                    continue

                m = _DATE_LINE_RE.match(line)
                if not m:
                    continue
                year, month, day = int(m.group(1)), int(m.group(2)), int(m.group(3))
                reason = (m.group(4) or "").strip()
                try:
                    d = date(year, month, day)
                except ValueError:
                    continue
                holidays[d] = reason
    except OSError:
        return {}

    return holidays


def get_holiday_dates(file_path: str | None = None) -> set[date]:
    """お休み日付の set を返す。"""
    return set(get_holidays_map(file_path).keys())


def is_holiday(d: date, file_path: str | None = None) -> bool:
    """指定日がお休み（休講日）かどうかを返す。"""
    if not d:
        return False
    return d in get_holiday_dates(file_path)


def get_holiday_reason(d: date, file_path: str | None = None) -> str | None:
    """指定日がお休みの場合、その理由（未記載なら空文字）を返す。お休みでなければ None。"""
    if not d:
        return None
    hmap = get_holidays_map(file_path)
    if d not in hmap:
        return None
    return hmap[d]


def get_holidays_in_month(year: int, month: int, file_path: str | None = None) -> list[dict]:
    """指定年月に含まれるお休み（日付昇順）のリストを返す。"""
    hmap = get_holidays_map(file_path)
    items = []
    for d in sorted(hmap.keys()):
        if d.year == year and d.month == month:
            items.append(
                {
                    "date": d,
                    "iso": d.strftime("%Y-%m-%d"),
                    "label": f"{d.month}月{d.day}日",
                    "reason": hmap[d],
                }
            )
    return items


def step_non_holiday_sunday(
    base_sunday: date, direction: int = 1, file_path: str | None = None
) -> date:
    """
    基準日曜日から direction (+1: 次週 / -1: 前週) 方向へ進め、
    お休みでない最初の日曜日を返す（安全のため最大52週まで探索）。
    """
    holidays = get_holiday_dates(file_path)
    step = 7 if direction >= 0 else -7
    cur = base_sunday + timedelta(days=step)
    for _ in range(52):
        if cur not in holidays:
            return cur
        cur += timedelta(days=step)
    return base_sunday + timedelta(days=step)
