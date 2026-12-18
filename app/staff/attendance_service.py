from collections import defaultdict
from datetime import date, datetime, timedelta
import math
import re

from sqlalchemy.orm import joinedload

from app import db
from app.crypto import decrypt_value
from app.holidays import (
    get_holiday_dates,
    get_holiday_reason,
    get_holidays_in_month,
    is_holiday,
)
from app.models import (
    LearningRecord,
    LineAttendanceLog,
    StaffAttendance,
    Student,
    StudentAssignment,
    User,
)

# LINEテキストメッセージの厳密パターン: 「M/D 出席します」または「M/D 欠席します」のみ取得
# （半角/全角スラッシュ・空白の有無を許容し、通常の雑談メッセージの誤検出を防ぐ）
STRICT_ATTENDANCE_PATTERN = re.compile(
    r"^\s*(\d{1,2})\s*[/／]\s*(\d{1,2})\s*(出席します|欠席します)\s*$"
)


def get_sunday_of_week(d: date) -> date:
    """指定された日付が含まれる週（または当日）の日曜日を返す（月〜土なら次の日曜日、日曜なら当日）。"""
    days_to_add = 6 - d.weekday()
    return d + timedelta(days=days_to_add)


def get_sundays_in_month(
    year: int, month: int, include_holidays: bool = False
) -> list[date]:
    """
    指定された年・月に含まれる全ての日曜日（昇順）を返す。
    include_holidays=False（デフォルト）の場合、app/common/holidays.txt のお休み日を除外する。
    """
    first_day = date(year, month, 1)
    # 最初の曜日から最初の日曜日までの日数 (月=0..日=6)
    offset = (6 - first_day.weekday()) % 7
    cur = first_day + timedelta(days=offset)
    holidays = set() if include_holidays else get_holiday_dates()
    sundays = []
    while cur.month == month:
        if cur not in holidays:
            sundays.append(cur)
        cur += timedelta(days=7)
    return sundays


def _is_encrypted_token(val: str | None) -> bool:
    """Fernet暗号化トークン（未復号）のままかどうかを判定する。"""
    if not val:
        return False
    s = str(val).strip()
    return s.startswith("gAAAAA") and len(s) >= 80


def _safe_decrypt(val: str | None) -> str:
    """多重暗号化にも対応しつつ復号する。復号できない暗号文のままなら空文字を返す。"""
    if not val:
        return ""
    cur = str(val).strip()
    for _ in range(3):
        if not _is_encrypted_token(cur):
            break
        nxt = decrypt_value(cur)
        if not nxt or nxt == cur:
            break
        cur = nxt.strip()
    if _is_encrypted_token(cur):
        return ""
    return cur


def get_staff_display_name(user: User, surname_only: bool = False) -> str:
    """暗号化カラムを考慮してスタッフの表示名を取得する（復号不可時は users.name へフォールバック）。"""
    if not user:
        return "─"

    profile = getattr(user, "staff_profile", None)
    last_name = ""
    first_name = ""
    if profile:
        last_name = _safe_decrypt(profile.last_name_kanji)
        first_name = _safe_decrypt(profile.first_name_kanji)

    if last_name:
        if surname_only:
            return last_name
        return f"{last_name} {first_name}".strip()

    name = _safe_decrypt(user.name)
    if surname_only and name:
        if " " in name:
            return name.split()[0]
        if "　" in name:
            return name.split("　")[0]
    return name or f"スタッフ#{user.id}"


def parse_attendance_from_text(
    text: str, reference_date: date | None = None
) -> tuple[str | None, date]:
    """
    LINEグループのテキストメッセージから「M/D 出席します」「M/D 欠席します」のみを厳密に抽出する。
    それ以外の通常メッセージは status=None として無視する。

    Returns:
        (status, target_sunday):
            - status: 'present', 'absent', or None
            - target_sunday: 対象の日曜日 (date)
    """
    ref = reference_date or datetime.now().date()
    normalized = (text or "").strip()

    m = STRICT_ATTENDANCE_PATTERN.match(normalized)
    if not m:
        return None, get_sunday_of_week(ref)

    month, day = int(m.group(1)), int(m.group(2))
    action = m.group(3)
    status = "present" if action == "出席します" else "absent"

    year = ref.year
    try:
        candidate = date(year, month, day)
        # 6ヶ月以上過去なら翌年とみなす（例: 12月に「1/10 出席します」と書いた場合）
        if (ref - candidate).days > 180:
            candidate = date(year + 1, month, day)
    except ValueError:
        return None, get_sunday_of_week(ref)

    target_sunday = get_sunday_of_week(candidate)
    return status, target_sunday


# 出欠管理・担当割当の対象外とする管理用アカウント名（空白除去して比較）
EXCLUDED_ATTENDANCE_NAMES = {
    "管理者太郎",
    "管理者次郎",
}

# 生徒担当割ふりの対象外とするスタッフ（姓・氏名に含まれる場合に対象外）
EXCLUDED_ASSIGNMENT_NAMES = (
    "大湯",
    "仙部",
    "後藤",
    "田辺",
)

# スタッフ1人あたりの最大担当生徒数（5人以上にならないように上限4名）
MAX_STUDENTS_PER_STAFF = 4

# 教室テーブル構成（Table 1〜9 の9テーブル × 各テーブル2スタッフ = 最大18グループ、超過分はReception）
CLASSROOM_TABLE_COUNT = 9
STAFF_PER_TABLE = 2


def is_excluded_from_attendance(user: User) -> bool:
    """出欠管理・生徒担当割当の対象外アカウントかどうかを判定する。"""
    if not user:
        return True
    candidates = [
        user.name or "",
        get_staff_display_name(user, surname_only=False),
    ]
    for c in candidates:
        normalized = re.sub(r"[\s　]+", "", c)
        if normalized in EXCLUDED_ATTENDANCE_NAMES:
            return True
    return False


def is_excluded_from_assignment(user: User) -> bool:
    """生徒担当割ふりの対象外スタッフ（大湯さん・仙部さん等）かどうかを判定する。"""
    if not user or is_excluded_from_attendance(user):
        return True
    candidates = [
        user.name or "",
        get_staff_display_name(user, surname_only=False),
        get_staff_display_name(user, surname_only=True),
    ]
    for c in candidates:
        normalized = re.sub(r"[\s　]+", "", c)
        for excluded in EXCLUDED_ASSIGNMENT_NAMES:
            if excluded in normalized:
                return True
    return False


def find_staff_by_line_identity(
    line_user_id: str | None, display_name: str | None = None
) -> User | None:
    """
    LINEの userId または表示名からスタッフ(User)を特定する。
    名前一致で見つかり、line_user_id が未設定であれば自動で紐付けを保存する。
    """
    active_users = [
        u
        for u in (
            User.query.options(joinedload(User.staff_profile))
            .filter(User.is_deleted.is_(False))
            .all()
        )
        if not is_excluded_from_attendance(u)
    ]

    # 1. line_user_id で完全一致検索
    if line_user_id:
        for u in active_users:
            if u.line_user_id and u.line_user_id.strip() == line_user_id.strip():
                return u

    # 2. LINE表示名でフォールバック検索（空白除去して比較）
    if display_name:
        clean_dn = re.sub(r"[\s　]+", "", display_name).lower()
        for u in active_users:
            candidates = [
                u.line_user_id or "",
                u.name or "",
                get_staff_display_name(u, surname_only=False),
                get_staff_display_name(u, surname_only=True),
            ]
            for c in candidates:
                clean_c = re.sub(r"[\s　]+", "", c).lower()
                if clean_c and (clean_c == clean_dn or clean_c in clean_dn):
                    if line_user_id and not u.line_user_id:
                        u.line_user_id = line_user_id
                        db.session.commit()
                    return u

    return None


def upsert_staff_attendance(
    staff_id: int,
    lesson_date: date,
    status: str,
    source: str = "manual",
    raw_message: str | None = None,
    normalize_to_sunday: bool = True,
) -> StaffAttendance | None:
    """指定スタッフ・指定日の出欠レコードを作成または更新する（お休み日は対象外として無視）。"""
    if normalize_to_sunday:
        lesson_date = get_sunday_of_week(lesson_date)
    if is_holiday(lesson_date):
        return None
    if status not in ("present", "absent", "unknown"):
        status = "unknown"

    rec = StaffAttendance.query.filter_by(
        staff_id=staff_id, lesson_date=lesson_date
    ).first()
    if rec:
        rec.status = status
        rec.source = source
        if raw_message is not None:
            rec.raw_message = raw_message
        rec.updated_at = datetime.utcnow()
    else:
        rec = StaffAttendance(
            staff_id=staff_id,
            lesson_date=lesson_date,
            status=status,
            source=source,
            raw_message=raw_message,
        )
        db.session.add(rec)

    db.session.commit()
    return rec


def sync_unmatched_line_attendance(target_date: date | None = None) -> dict:
    """
    未同期の LineAttendanceLog（受信時にスタッフ未紐付けだったLINE発言等）を再照合し、
    一致したスタッフの出欠を staff_attendances へ反映する。
    """
    from app.line_messaging import _log_line, get_line_group_member_display_name

    query = LineAttendanceLog.query.filter_by(synced=False).order_by(
        LineAttendanceLog.received_at.asc()
    )
    if target_date is not None:
        query = query.filter_by(lesson_date=get_sunday_of_week(target_date))

    pending_logs = query.all()
    _log_line(
        f"Syncing unmatched LineAttendanceLog: pending_count={len(pending_logs)}, target_date={target_date}"
    )
    synced_count = 0
    still_unmatched = 0

    for log in pending_logs:
        display_name = log.display_name
        if not display_name and log.group_id and log.line_user_id:
            display_name = get_line_group_member_display_name(
                log.group_id, log.line_user_id
            )
            if display_name:
                log.display_name = display_name

        staff_user = find_staff_by_line_identity(
            line_user_id=log.line_user_id, display_name=display_name
        )
        if staff_user:
            upsert_staff_attendance(
                staff_id=staff_user.id,
                lesson_date=log.lesson_date,
                status=log.status,
                source=log.source,
                raw_message=log.raw_message,
            )
            log.matched_staff_id = staff_user.id
            log.synced = True
            synced_count += 1
            _log_line(
                f"Sync MATCHED: log_id={log.id} -> staff_id={staff_user.id} ({get_staff_display_name(staff_user)}), "
                f"date={log.lesson_date}, status={log.status}"
            )
        else:
            still_unmatched += 1
            _log_line(
                f"Sync UNMATCHED: log_id={log.id}, line_user_id={log.line_user_id}, "
                f"display_name={display_name!r}, date={log.lesson_date}, status={log.status}",
                level="warning",
            )

    if pending_logs:
        db.session.commit()

    return {
        "checked": len(pending_logs),
        "synced": synced_count,
        "unmatched": still_unmatched,
    }


def _build_staff_name_matcher(staff_users: list[User]) -> tuple[dict[int, str], list[tuple[User, list[str]]]]:
    """
    LINE投票の投票者名（漢字フルネーム・姓・かな・過去のLINE表示名）を
    スタッフ(User)に高精度で照合するための候補リストを構築する。
    """
    # 過去の LineAttendanceLog で紐付け済みの LINE表示名（例: 'RYO', 'onoda tsuneo'）も活用
    alias_by_staff_id: dict[int, set[str]] = defaultdict(set)
    matched_logs = (
        LineAttendanceLog.query.filter(
            LineAttendanceLog.matched_staff_id.isnot(None),
            LineAttendanceLog.display_name.isnot(None),
        )
        .all()
    )
    for lg in matched_logs:
        if lg.display_name:
            alias_by_staff_id[lg.matched_staff_id].add(lg.display_name.strip())

    name_map: dict[int, str] = {}
    matcher_entries: list[tuple[User, list[str]]] = []

    for u in staff_users:
        full_name = get_staff_display_name(u, surname_only=False)
        short_name = get_staff_display_name(u, surname_only=True)
        name_map[u.id] = full_name

        raw_candidates = [
            full_name,
            short_name,
            u.name or "",
        ]
        profile = getattr(u, "staff_profile", None)
        if profile:
            lk = _safe_decrypt(profile.last_name_kana)
            fk = _safe_decrypt(profile.first_name_kana)
            if lk:
                raw_candidates.append(lk)
                if fk:
                    raw_candidates.append(f"{lk}{fk}")
        raw_candidates.extend(alias_by_staff_id.get(u.id, set()))

        normalized_keys = []
        seen = set()
        for c in raw_candidates:
            key = re.sub(r"[\s　・,、]+", "", str(c)).lower()
            if key and key not in seen:
                seen.add(key)
                normalized_keys.append(key)

        matcher_entries.append((u, normalized_keys))

    return name_map, matcher_entries


def _match_poll_voter_name(
    raw_voter: str, matcher_entries: list[tuple[User, list[str]]]
) -> User | None:
    """LINE投票の1名分の表示名から最も一致度の高いスタッフ(User)を返す。"""
    clean = re.sub(r"[\s　・,、]+", "", raw_voter).lower()
    if not clean:
        return None

    # 1. 完全一致を最優先
    for u, keys in matcher_entries:
        if clean in keys:
            return u

    # 2. 部分一致（2文字以上のキーが投票者名に含まれる、または逆）
    best_user = None
    best_len = 0
    for u, keys in matcher_entries:
        for k in keys:
            if len(k) >= 2 and (k in clean or clean in k):
                if len(k) > best_len:
                    best_len = len(k)
                    best_user = u
    return best_user


def parse_line_poll_text(
    raw_text: str, year: int, month: int
) -> dict:
    """
    LINE標準の「投票」からコピーした1ヶ月分のテキストを解析し、
    各日曜日ごとの出席スタッフ一覧（一致済み・未一致）を返す。

    対応する入力例:
        12/6（日）
        長谷川幸雄
        鈴木花子
        12/13（日）: 佐藤陽子、小林千賀子
    """
    month_sundays = get_sundays_in_month(year, month)
    valid_sundays_set = set(month_sundays)

    staff_users = [
        u
        for u in (
            User.query.options(joinedload(User.staff_profile))
            .filter(User.is_deleted.is_(False))
            .order_by(User.id.asc())
            .all()
        )
        if not is_excluded_from_attendance(u)
    ]
    staff_name_map, matcher_entries = _build_staff_name_matcher(staff_users)

    # 日付見出し検出: 「12/6」「12／6」「12月6日」「2026-12-06」等（後ろに : 名前一覧が続いてもOK）
    date_header_re = re.compile(
        r"^(?:[\[\(【●■・\s]*)?(?:(\d{4})[/／\-年])?(\d{1,2})\s*[/／月\-]\s*(\d{1,2})日?(?:\s*[（(][日月火水木金土][）)])?(?:[\]\)】]*)?(?:\s*\d+\s*票)?\s*[:：]?\s*(.*)$"
    )

    voters_by_date: dict[date, list[str]] = {d: [] for d in month_sundays}
    current_sunday: date | None = None

    for raw_line in (raw_text or "").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        # LINE投票コピー時のノイズ行（「◯票」「投票済み」だけの行等）をスキップ
        if re.match(r"^(\d+\s*票|投票済み|回答済み|未回答|詳細|閉じる)$", line):
            continue

        m = date_header_re.match(line)
        if m:
            y_str, m_str, d_str, rest = m.group(1), m.group(2), m.group(3), m.group(4)
            try:
                cand_date = date(int(y_str) if y_str else year, int(m_str), int(d_str))
                sunday_date = get_sunday_of_week(cand_date)
            except ValueError:
                sunday_date = None

            if sunday_date and sunday_date in valid_sundays_set:
                current_sunday = sunday_date
                # 同じ行の後ろに「: 田中、鈴木」のように名前があれば分解して追加
                rest_clean = rest.strip()
                if rest_clean and not re.match(r"^(\d+\s*票|\(\d+\))$", rest_clean):
                    for part in re.split(r"[,、，/／]+", rest_clean):
                        p = part.strip(" ・-•\t")
                        if p:
                            voters_by_date[current_sunday].append(p)
                continue

        if current_sunday is not None:
            # 1行に複数名がカンマ/読点区切りで入っている場合も対応
            for part in re.split(r"[,、，]+", line):
                p = part.strip(" ・-•\t")
                # 末尾の「(1票)」などを軽く除去
                p = re.sub(r"\s*[（(]\d+票?[）)]$", "", p).strip()
                if p:
                    voters_by_date[current_sunday].append(p)

    # 照合処理
    parsed_by_date = []
    unmatched_names_set: dict[str, list[str]] = defaultdict(list)

    for d in month_sundays:
        matched_ids = []
        matched_seen = set()
        unmatched_for_day = []
        for voter in voters_by_date[d]:
            user = _match_poll_voter_name(voter, matcher_entries)
            if user:
                if user.id not in matched_seen:
                    matched_seen.add(user.id)
                    matched_ids.append(
                        {
                            "staff_id": user.id,
                            "staff_name": staff_name_map[user.id],
                            "raw_name": voter,
                        }
                    )
            else:
                unmatched_for_day.append(voter)
                d_iso = d.strftime("%Y-%m-%d")
                if d_iso not in unmatched_names_set[voter]:
                    unmatched_names_set[voter].append(d_iso)

        parsed_by_date.append(
            {
                "date": d,
                "iso": d.strftime("%Y-%m-%d"),
                "label": f"{d.month}月{d.day}日（日）",
                "matched": matched_ids,
                "unmatched": unmatched_for_day,
            }
        )

    return {
        "year": year,
        "month": month,
        "month_sundays": month_sundays,
        "parsed_by_date": parsed_by_date,
        "unmatched_voters": [
            {"raw_name": k, "dates": v} for k, v in unmatched_names_set.items()
        ],
        "staff_options": [
            {"id": u.id, "name": staff_name_map[u.id]} for u in staff_users
        ],
    }


def apply_line_poll_attendance(
    year: int,
    month: int,
    present_by_date_iso: dict[str, list[int]],
    mark_non_voters_absent: bool = True,
) -> dict:
    """
    確認済みのLINE投票結果（1ヶ月分）を staff_attendances へ一括反映する。
    投票が1件以上ある日曜日について、投票者を 'present'、
    mark_non_voters_absent=True の場合は未投票スタッフを 'absent' として登録する。
    """
    month_sundays = get_sundays_in_month(year, month)
    staff_users = [
        u
        for u in (
            User.query.options(joinedload(User.staff_profile))
            .filter(User.is_deleted.is_(False))
            .all()
        )
        if not is_excluded_from_attendance(u)
    ]
    all_staff_ids = [u.id for u in staff_users]

    updated_days = 0
    present_total = 0
    absent_total = 0

    for d in month_sundays:
        iso = d.strftime("%Y-%m-%d")
        present_ids = set(present_by_date_iso.get(iso, []))
        if not present_ids:
            continue

        updated_days += 1
        for sid in all_staff_ids:
            if sid in present_ids:
                upsert_staff_attendance(
                    staff_id=sid,
                    lesson_date=d,
                    status="present",
                    source="line_poll",
                    raw_message="LINE投票より取込",
                )
                present_total += 1
            elif mark_non_voters_absent:
                upsert_staff_attendance(
                    staff_id=sid,
                    lesson_date=d,
                    status="absent",
                    source="line_poll",
                    raw_message="LINE投票（未投票→欠席）",
                )
                absent_total += 1

    return {
        "updated_days": updated_days,
        "present_total": present_total,
        "absent_total": absent_total,
    }


def get_active_attendance_staff() -> list[User]:
    """出欠管理対象の全アクティブスタッフを昇順で返す。"""
    return [
        u
        for u in (
            User.query.options(joinedload(User.staff_profile))
            .filter(User.is_deleted.is_(False))
            .order_by(User.id.asc())
            .all()
        )
        if not is_excluded_from_attendance(u)
    ]


def build_poll_summary(poll) -> dict:
    """
    AttendancePoll の対象日程に対するスタッフ別の回答状況と日別集計を返す。
    holidays.txt に記載されたお休み日は自動的に除外する。
    """
    weekday_ja = ["月", "火", "水", "木", "金", "土", "日"]
    holidays = get_holiday_dates()
    poll_dates = [d for d in poll.get_dates() if d not in holidays]
    staff_users = get_active_attendance_staff()

    attendance_rows = (
        StaffAttendance.query.filter(StaffAttendance.lesson_date.in_(poll_dates)).all()
        if poll_dates
        else []
    )
    att_map: dict[tuple[int, date], StaffAttendance] = {
        (row.staff_id, row.lesson_date): row for row in attendance_rows
    }

    staff_rows = []
    staff_responses_map: dict[str, dict[str, str]] = {}
    answered_staff_count = 0
    unanswered_staff_names = []

    date_present: dict[date, list[str]] = {d: [] for d in poll_dates}
    date_absent: dict[date, list[str]] = {d: [] for d in poll_dates}
    date_unknown: dict[date, list[str]] = {d: [] for d in poll_dates}

    for u in staff_users:
        full_name = get_staff_display_name(u, surname_only=False)
        short_name = get_staff_display_name(u, surname_only=True)
        by_date: dict[str, str] = {}
        answered_for_staff = 0

        for d in poll_dates:
            iso = d.strftime("%Y-%m-%d")
            att = att_map.get((u.id, d))
            st = att.status if att else "unknown"
            by_date[iso] = st
            if st == "present":
                date_present[d].append(full_name)
                answered_for_staff += 1
            elif st == "absent":
                date_absent[d].append(full_name)
                answered_for_staff += 1
            else:
                date_unknown[d].append(full_name)

        is_answered = answered_for_staff > 0
        if is_answered:
            answered_staff_count += 1
        else:
            unanswered_staff_names.append(full_name)

        staff_responses_map[str(u.id)] = by_date
        staff_rows.append(
            {
                "staff_id": u.id,
                "name": full_name,
                "short_name": short_name,
                "answered_count": answered_for_staff,
                "is_answered": is_answered,
                "by_date": by_date,
            }
        )

    dates_summary = []
    for d in poll_dates:
        iso = d.strftime("%Y-%m-%d")
        wd = weekday_ja[d.weekday()]
        dates_summary.append(
            {
                "date": d,
                "iso": iso,
                "weekday": wd,
                "label": f"{d.month}月{d.day}日（{wd}）",
                "short_label": f"{d.month}/{d.day}({wd})",
                "present_list": date_present[d],
                "absent_list": date_absent[d],
                "unknown_list": date_unknown[d],
                "present_count": len(date_present[d]),
                "absent_count": len(date_absent[d]),
                "unknown_count": len(date_unknown[d]),
            }
        )

    return {
        "dates": dates_summary,
        "staff_rows": staff_rows,
        "staff_responses_map": staff_responses_map,
        "total_staff": len(staff_users),
        "answered_staff_count": answered_staff_count,
        "unanswered_staff_names": unanswered_staff_names,
    }


def save_poll_vote(
    poll,
    staff_id: int,
    responses_by_iso: dict[str, str],
    line_user_id: str | None = None,
) -> int:
    """
    Web / LIFF 投票フォームからの回答を staff_attendances へ保存する。
    """
    active_ids = {u.id: u for u in get_active_attendance_staff()}
    staff_user = active_ids.get(staff_id)
    if not staff_user:
        return 0

    # LIFF経由で LINE userId が取得できた場合、未設定なら自動で紐付け
    if line_user_id and not staff_user.line_user_id:
        clean_lid = line_user_id.strip()
        if clean_lid:
            existing_owner = User.query.filter_by(line_user_id=clean_lid).first()
            if not existing_owner:
                staff_user.line_user_id = clean_lid
                db.session.commit()

    holidays = get_holiday_dates()
    updated = 0
    for d in poll.get_dates():
        if d in holidays:
            continue
        iso = d.strftime("%Y-%m-%d")
        st = responses_by_iso.get(iso)
        if st in ("present", "absent", "unknown"):
            upsert_staff_attendance(
                staff_id=staff_id,
                lesson_date=d,
                status=st,
                source="line_poll",
                raw_message=f"LINE投票: {poll.title}",
                normalize_to_sunday=False,
            )
            updated += 1
    return updated


def get_assignment_students_for_date(target_date: date) -> list[Student]:
    """
    担当割ふり対象の生徒一覧を取得する。
    対象日から2ヶ月（60日）以内に学習記録がある生徒のみに絞り込む。
    """
    threshold_date = target_date - timedelta(days=60)
    recent_ids = {
        r[0]
        for r in db.session.query(LearningRecord.student_id)
        .filter(
            LearningRecord.lesson_date >= threshold_date,
            LearningRecord.lesson_date <= target_date,
        )
        .all()
    }
    if not recent_ids:
        return []

    return (
        Student.query.filter(Student.id.in_(recent_ids))
        .order_by(Student.display_order.asc().nulls_last(), Student.name_kana.asc())
        .all()
    )


def build_staff_attendance_and_assignments(target_date: date) -> dict:
    """
    指定日曜日のスタッフ出欠一覧と、欠席スタッフの生徒を「過去に担当した別スタッフ」へ
    自動再割当した結果をまとめて生成して返す。
    """
    target_date = get_sunday_of_week(target_date)

    # 1. 全アクティブスタッフを取得（出欠対象外の管理用アカウントは除外）
    staff_users = [
        u
        for u in (
            User.query.options(joinedload(User.staff_profile))
            .filter(User.is_deleted.is_(False))
            .order_by(User.id.asc())
            .all()
        )
        if not is_excluded_from_attendance(u)
    ]
    staff_by_id = {u.id: u for u in staff_users}
    staff_name_map = {u.id: get_staff_display_name(u, surname_only=False) for u in staff_users}
    staff_short_name_map = {u.id: get_staff_display_name(u, surname_only=True) for u in staff_users}

    # 2. 対象月の全日曜日と出欠レコードを一括取得（1ヶ月分マトリクス用）
    month_sundays = get_sundays_in_month(target_date.year, target_date.month)
    month_attendance_rows = StaffAttendance.query.filter(
        StaffAttendance.lesson_date.in_(month_sundays)
    ).all()

    attendance_by_staff_date: dict[tuple[int, date], StaffAttendance] = {
        (row.staff_id, row.lesson_date): row for row in month_attendance_rows
    }
    attendance_by_staff = {
        row.staff_id: row
        for row in month_attendance_rows
        if row.lesson_date == target_date
    }

    present_ids = set()
    absent_ids = set()
    unknown_ids = set()

    monthly_date_counts = {
        d: {"present": 0, "absent": 0, "unknown": 0} for d in month_sundays
    }

    staff_attendance_list = []
    for u in staff_users:
        att = attendance_by_staff.get(u.id)
        st = att.status if att else "unknown"
        if st == "present":
            present_ids.add(u.id)
        elif st == "absent":
            absent_ids.add(u.id)
        else:
            unknown_ids.add(u.id)

        by_date = {}
        for d in month_sundays:
            d_att = attendance_by_staff_date.get((u.id, d))
            d_st = d_att.status if d_att else "unknown"
            monthly_date_counts[d][d_st] += 1
            by_date[d] = {
                "status": d_st,
                "source": d_att.source if d_att else None,
                "raw_message": d_att.raw_message if d_att else None,
                "updated_at": d_att.updated_at if d_att else None,
            }

        staff_attendance_list.append(
            {
                "staff_id": u.id,
                "name": staff_name_map[u.id],
                "short_name": staff_short_name_map[u.id],
                "role": u.role,
                "has_line_id": bool(u.line_user_id),
                "status": st,
                "source": att.source if att else None,
                "raw_message": att.raw_message if att else None,
                "updated_at": att.updated_at if att else None,
                "by_date": by_date,
            }
        )

    # 3. 対象生徒（2ヶ月以内に参加した生徒のみ）と過去の学習記録（担当履歴）を取得
    prev_sunday = target_date - timedelta(days=7)
    students = get_assignment_students_for_date(target_date)
    student_ids = [s.id for s in students]

    records = (
        LearningRecord.query.filter(
            LearningRecord.student_id.in_(student_ids),
            LearningRecord.lesson_date <= target_date,
        )
        .order_by(LearningRecord.lesson_date.desc(), LearningRecord.id.desc())
        .all()
        if student_ids
        else []
    )

    # 生徒ごとの担当履歴を集計:
    # - last_staff_id: 直近の担当スタッフID
    # - last_lesson_date: 直近のレッスン日
    # - attended_prev_sunday: 前週日曜日（例: 12/6なら11/29）に参加したか
    # - past_staff_stats: {staff_id: {"count": n, "last_date": date}}
    student_last_staff: dict[int, tuple[int, date]] = {}
    student_last_any_date: dict[int, date] = {}
    student_attended_prev_sunday: set[int] = set()
    student_past_stats: dict[int, dict[int, dict]] = defaultdict(dict)

    for rec in records:
        sid = rec.student_id
        if rec.lesson_date == prev_sunday:
            student_attended_prev_sunday.add(sid)
        if sid not in student_last_any_date and rec.lesson_date:
            student_last_any_date[sid] = rec.lesson_date

        if rec.staff_id not in staff_by_id:
            continue
        if sid not in student_last_staff:
            student_last_staff[sid] = (rec.staff_id, rec.lesson_date)

        stat = student_past_stats[sid].get(rec.staff_id)
        if stat is None:
            student_past_stats[sid][rec.staff_id] = {
                "count": 1,
                "last_date": rec.lesson_date,
            }
        else:
            stat["count"] += 1
            if rec.lesson_date and (
                stat["last_date"] is None or rec.lesson_date > stat["last_date"]
            ):
                stat["last_date"] = rec.lesson_date

    # 前週日曜日（例: 12/6 なら 11/29）に参加した生徒を最優先に並べ替え、
    # その後は直近参加日が新しい順 → display_order → カナ順で4名上限枠を優先割当する
    students.sort(
        key=lambda s: (
            0 if s.id in student_attended_prev_sunday else 1,
            -(
                student_last_any_date[s.id].toordinal()
                if s.id in student_last_any_date
                else 0
            ),
            s.display_order if s.display_order is not None else 999999,
            s.name_kana or "",
        )
    )

    # 4. 手動保存済みの割当（オーバーライド）を取得
    saved_overrides = {
        a.student_id: a
        for a in StudentAssignment.query.filter_by(lesson_date=target_date).all()
    }

    # 担当割ふり対象外スタッフ（大湯さん・仙部さん等）を特定
    excluded_assignment_ids = {
        u.id for u in staff_users if is_excluded_from_assignment(u)
    }
    assignable_present_ids = present_ids - excluded_assignment_ids

    # スタッフ1人あたりの動的上限: ceil(2ヶ月以内生徒数 / 出席スタッフ数)、ただし絶対上限4名
    if assignable_present_ids and students:
        dynamic_cap = min(
            MAX_STUDENTS_PER_STAFF,
            max(1, math.ceil(len(students) / len(assignable_present_ids))),
        )
    else:
        dynamic_cap = MAX_STUDENTS_PER_STAFF

    # 5. 担当負荷バランス計算用カウント
    assigned_load: dict[int, int] = defaultdict(int)
    preliminary_assignments: dict[int, dict] = {}

    # 各生徒の基本情報・過去担当候補リストを初期化
    for s in students:
        last_info = student_last_staff.get(s.id)
        last_staff_id = last_info[0] if last_info else None
        last_lesson_date = last_info[1] if last_info else None
        last_staff_status = (
            "absent"
            if last_staff_id in absent_ids
            else ("present" if last_staff_id in present_ids else "unknown")
        )
        attended_prev = s.id in student_attended_prev_sunday

        # 過去担当スタッフ一覧（割当対象外を除く、直近担当日→担当回数順）
        all_past_staff = [
            {
                "staff_id": st_id,
                "name": staff_name_map[st_id],
                "short_name": staff_short_name_map[st_id],
                "count": info["count"],
                "last_date": info["last_date"],
                "status": (
                    "absent"
                    if st_id in absent_ids
                    else ("present" if st_id in present_ids else "unknown")
                ),
            }
            for st_id, info in student_past_stats.get(s.id, {}).items()
            if st_id not in excluded_assignment_ids
        ]
        all_past_staff.sort(
            key=lambda x: (
                x["last_date"] or date.min,
                x["count"],
            ),
            reverse=True,
        )
        past_other_staff = [
            p for p in all_past_staff if p["staff_id"] != last_staff_id
        ]

        preliminary_assignments[s.id] = {
            "student": s,
            "attended_prev_sunday": attended_prev,
            "last_staff_id": last_staff_id,
            "last_staff_name": staff_name_map.get(last_staff_id, "─") if last_staff_id else "─",
            "last_lesson_date": last_lesson_date,
            "last_staff_status": last_staff_status if last_staff_id else "none",
            "all_past_staff": all_past_staff,
            "past_other_staff": past_other_staff,
            "assigned_staff_id": None,
            "assigned_staff_name": "未割当",
            "reassigned": False,
            "is_manual": False,
            "reason": "",
        }

    # Pass 0: 手動オーバーライドを最優先で確定
    for s in students:
        entry = preliminary_assignments[s.id]
        override = saved_overrides.get(s.id)
        if (
            override
            and override.assigned_staff_id in staff_by_id
            and override.assigned_staff_id not in absent_ids
            and override.assigned_staff_id not in excluded_assignment_ids
        ):
            assigned_id = override.assigned_staff_id
            assigned_load[assigned_id] += 1
            entry["assigned_staff_id"] = assigned_id
            entry["assigned_staff_name"] = staff_name_map[assigned_id]
            entry["reassigned"] = assigned_id != entry["last_staff_id"]
            entry["is_manual"] = True
            entry["reason"] = override.reason or "手動設定"

    # ルール1: 先週（前週日曜日）来た生徒は、先週担当スタッフが出席かつ上限未満ならそのまま継続
    for s in students:
        entry = preliminary_assignments[s.id]
        if entry["assigned_staff_id"] is not None:
            continue
        last_sid = entry["last_staff_id"]
        if not last_sid or last_sid in absent_ids or last_sid in excluded_assignment_ids:
            continue

        # 出席スタッフが登録されている場合は「出席」のみ対象、まだ誰も出欠未登録なら未回答も許容
        is_eligible_prev = (
            (last_sid in assignable_present_ids)
            if assignable_present_ids
            else True
        )
        if (
            entry["attended_prev_sunday"]
            and is_eligible_prev
            and assigned_load[last_sid] < dynamic_cap
        ):
            assigned_load[last_sid] += 1
            entry["assigned_staff_id"] = last_sid
            entry["assigned_staff_name"] = staff_name_map[last_sid]
            entry["reassigned"] = False
            entry["reason"] = (
                "先週担当継続"
                if last_sid in present_ids
                else "先週担当継続（出欠未回答）"
            )

    # ルール2: 先週担当がない（先週未参加・先週担当が欠席/上限到達）場合、
    #          過去に担当したことがあるスタッフへ人数が平等になるよう（最少人数優先）割当
    reassigned_count = 0
    unassigned_absent_count = 0

    for s in students:
        entry = preliminary_assignments[s.id]
        if entry["assigned_staff_id"] is not None:
            continue

        past_candidates = entry["all_past_staff"]

        # 優先A: 過去担当かつ「出席」かつ上限未満（担当人数が最少の人を優先 → 直近/回数）
        present_past = [
            c
            for c in past_candidates
            if c["status"] == "present" and assigned_load[c["staff_id"]] < dynamic_cap
        ]
        # 優先B: 出席者がまだ誰も登録されていない場合のフォールバック（欠席以外の過去担当）
        non_absent_past = (
            [
                c
                for c in past_candidates
                if c["status"] != "absent"
                and assigned_load[c["staff_id"]] < dynamic_cap
            ]
            if not assignable_present_ids
            else []
        )

        chosen_id = None
        reason = ""

        if present_past:
            present_past.sort(
                key=lambda c: (
                    assigned_load[c["staff_id"]],
                    -(c["last_date"].toordinal() if c["last_date"] else 0),
                    -c["count"],
                )
            )
            chosen_id = present_past[0]["staff_id"]
            if chosen_id == entry["last_staff_id"]:
                reason = f"過去担当継続（過去{present_past[0]['count']}回・出席）"
            else:
                reason = f"過去担当から自動割当（過去{present_past[0]['count']}回・出席）"
        elif non_absent_past:
            non_absent_past.sort(
                key=lambda c: (
                    assigned_load[c["staff_id"]],
                    -(c["last_date"].toordinal() if c["last_date"] else 0),
                    -c["count"],
                )
            )
            chosen_id = non_absent_past[0]["staff_id"]
            if chosen_id == entry["last_staff_id"]:
                reason = "前回担当（出欠未回答）"
            else:
                reason = f"過去担当から自動割当（過去{non_absent_past[0]['count']}回・出欠未回答）"

        if chosen_id is not None:
            assigned_load[chosen_id] += 1
            entry["assigned_staff_id"] = chosen_id
            entry["assigned_staff_name"] = staff_name_map[chosen_id]
            entry["reassigned"] = chosen_id != entry["last_staff_id"]
            entry["reason"] = reason
            if entry["reassigned"]:
                reassigned_count += 1

    # ルール3: 過去担当に空きがない残りの生徒を、出席スタッフ間で平等（最少人数順・上限以内）に割当
    for s in students:
        entry = preliminary_assignments[s.id]
        if entry["assigned_staff_id"] is not None:
            continue

        available_present_under_cap = [
            sid
            for sid in assignable_present_ids
            if assigned_load[sid] < dynamic_cap
        ]
        if available_present_under_cap:
            best_present_id = min(
                available_present_under_cap, key=lambda sid: (assigned_load[sid], sid)
            )
            assigned_load[best_present_id] += 1
            entry["assigned_staff_id"] = best_present_id
            entry["assigned_staff_name"] = staff_name_map[best_present_id]
            entry["reassigned"] = best_present_id != entry["last_staff_id"]
            entry["reason"] = f"出席スタッフへ均等割当（上限{dynamic_cap}名）"
            if entry["reassigned"]:
                reassigned_count += 1
        else:
            entry["reason"] = f"割当可能なスタッフなし（上限{dynamic_cap}名・要手動確認）"
            unassigned_absent_count += 1

    assignments = [preliminary_assignments[s.id] for s in students]

    # 7. スタッフごとに生徒をグループ化（出席スタッフ→未回答スタッフ順、未割当は一番下に表示）
    grouped_map: dict[int | None, list[dict]] = defaultdict(list)
    for item in assignments:
        grouped_map[item["assigned_staff_id"]].append(item)

    staff_groups = []

    status_rank = {"present": 0, "unknown": 1, "absent": 2}
    assigned_staff_ids = [sid for sid in grouped_map.keys() if sid is not None]
    assigned_staff_ids.sort(
        key=lambda sid: (
            status_rank.get(
                "present"
                if sid in present_ids
                else ("absent" if sid in absent_ids else "unknown"),
                1,
            ),
            -len(grouped_map[sid]),
            staff_name_map.get(sid, ""),
        )
    )

    for sid in assigned_staff_ids:
        items = grouped_map[sid]
        st_status = (
            "present"
            if sid in present_ids
            else ("absent" if sid in absent_ids else "unknown")
        )
        staff_groups.append(
            {
                "staff_id": sid,
                "staff_name": staff_name_map[sid],
                "status": st_status,
                "students": items,
                "student_count": len(items),
                "max_cap": dynamic_cap,
                "has_reassigned": any(i["reassigned"] for i in items),
            }
        )

    if grouped_map.get(None):
        staff_groups.append(
            {
                "staff_id": None,
                "staff_name": "未割当（要手動確認）",
                "status": "unassigned",
                "students": grouped_map[None],
                "student_count": len(grouped_map[None]),
                "max_cap": dynamic_cap,
                "has_reassigned": True,
            }
        )

    # 8. 教室テーブル配置（Table 1〜9：各テーブル左右にスタッフ2名、超過分はReceptionへ）
    assigned_only_groups = [g for g in staff_groups if g["staff_id"] is not None]
    unassigned_group = next((g for g in staff_groups if g["staff_id"] is None), None)

    max_table_slots = CLASSROOM_TABLE_COUNT * STAFF_PER_TABLE
    main_groups = assigned_only_groups[:max_table_slots]
    reception_groups = assigned_only_groups[max_table_slots:]

    classroom_tables = []
    for idx in range(CLASSROOM_TABLE_COUNT):
        left_idx = idx * STAFF_PER_TABLE
        right_idx = left_idx + 1
        classroom_tables.append(
            {
                "table_no": idx + 1,
                "left": main_groups[left_idx] if left_idx < len(main_groups) else None,
                "right": main_groups[right_idx] if right_idx < len(main_groups) else None,
            }
        )

    return {
        "target_date": target_date,
        "is_holiday_date": is_holiday(target_date),
        "holiday_reason": get_holiday_reason(target_date),
        "month_holidays": get_holidays_in_month(target_date.year, target_date.month),
        "month_sundays": month_sundays,
        "monthly_date_counts": monthly_date_counts,
        "staff_attendance_list": staff_attendance_list,
        "assignments": assignments,
        "staff_groups": staff_groups,
        "classroom_tables": classroom_tables,
        "reception_groups": reception_groups,
        "unassigned_group": unassigned_group,
        "max_students_per_staff": dynamic_cap,
        "summary": {
            "total_staff": len(staff_users),
            "present_count": len(present_ids),
            "absent_count": len(absent_ids),
            "unknown_count": len(unknown_ids),
            "reassigned_count": reassigned_count,
            "unassigned_absent_count": unassigned_absent_count,
            "total_students": len(students),
        },
        "available_staff_options": [
            {
                "id": u.id,
                "name": staff_name_map[u.id],
                "status": (
                    "present"
                    if u.id in present_ids
                    else ("absent" if u.id in absent_ids else "unknown")
                ),
            }
            for u in staff_users
            if u.id not in excluded_assignment_ids
        ],
    }
