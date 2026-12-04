from collections import defaultdict
from datetime import date, datetime, timedelta
import re

from sqlalchemy.orm import joinedload

from app import db
from app.crypto import decrypt_value
from app.models import (
    LearningRecord,
    LineAttendanceLog,
    StaffAttendance,
    Student,
    StudentAssignment,
    User,
)

# 欠席キーワード（「不参加」「参加できません」など出席語を含む表現を先に判定する）
ABSENT_KEYWORDS = (
    "欠席",
    "不参加",
    "参加できません",
    "参加できない",
    "出席できません",
    "出席できない",
    "行けません",
    "いけません",
    "お休み",
    "休み",
    "やすみ",
    "欠勤",
    "absent",
    "×",
    "✕",
    "✖",
)

# 出席キーワード
PRESENT_KEYWORDS = (
    "出席",
    "参加します",
    "参加できます",
    "参加",
    "行きます",
    "いきます",
    "出ます",
    "でます",
    "present",
    "○",
    "〇",
    "◯",
)


def get_sunday_of_week(d: date) -> date:
    """指定された日付が含まれる週（または当日）の日曜日を返す（月〜土なら次の日曜日、日曜なら当日）。"""
    days_to_add = 6 - d.weekday()
    return d + timedelta(days=days_to_add)


def get_sundays_in_month(year: int, month: int) -> list[date]:
    """指定された年・月に含まれる全ての日曜日（昇順）を返す。"""
    first_day = date(year, month, 1)
    # 最初の曜日から最初の日曜日までの日数 (月=0..日=6)
    offset = (6 - first_day.weekday()) % 7
    cur = first_day + timedelta(days=offset)
    sundays = []
    while cur.month == month:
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
    LINEグループのテキストメッセージから出欠ステータスと対象日曜日を抽出する。

    Returns:
        (status, target_sunday):
            - status: 'present', 'absent', or None (出欠に関するメッセージでない場合)
            - target_sunday: 対象の日曜日 (date)
    """
    ref = reference_date or datetime.now().date()
    normalized = (text or "").strip()
    lower_text = normalized.lower()

    status = None
    for kw in ABSENT_KEYWORDS:
        if kw in lower_text:
            status = "absent"
            break

    if status is None:
        for kw in PRESENT_KEYWORDS:
            if kw in lower_text:
                status = "present"
                break

    # メッセージ内に明示的な日付 (例: 2026/12/6, 12/6, 12／6, 12月6日) があれば解析
    parsed_date = None
    m_full = re.search(r"(\d{4})[/／\-年](\d{1,2})[/／\-月](\d{1,2})日?", normalized)
    if m_full:
        try:
            parsed_date = date(
                int(m_full.group(1)), int(m_full.group(2)), int(m_full.group(3))
            )
        except ValueError:
            parsed_date = None
    else:
        m_md = re.search(r"(\d{1,2})[/／月](\d{1,2})日?", normalized)
        if m_md:
            month, day = int(m_md.group(1)), int(m_md.group(2))
            year = ref.year
            try:
                candidate = date(year, month, day)
                # 6ヶ月以上過去なら翌年とみなす（例: 12月に「1/10」と書いた場合）
                if (ref - candidate).days > 180:
                    candidate = date(year + 1, month, day)
                parsed_date = candidate
            except ValueError:
                parsed_date = None

    target_sunday = get_sunday_of_week(parsed_date or ref)
    return status, target_sunday


# 出欠管理・担当割当の対象外とする管理用アカウント名（空白除去して比較）
EXCLUDED_ATTENDANCE_NAMES = {
    "管理者太郎",
    "管理者次郎",
}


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
) -> StaffAttendance:
    """指定スタッフ・指定日曜日の出欠レコードを作成または更新する。"""
    lesson_date = get_sunday_of_week(lesson_date)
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


def get_active_students_for_date(target_date: date) -> list[Student]:
    """出席管理ページと同様のルールで対象生徒一覧を取得する。"""
    threshold_date = target_date - timedelta(days=60)
    recent_ids = {
        r[0]
        for r in db.session.query(LearningRecord.student_id)
        .filter(LearningRecord.lesson_date >= threshold_date)
        .all()
    }
    priority_ids = {s.id for s in Student.query.filter_by(is_priority=True).all()}
    ordered_ids = {s.id for s in Student.query.filter(Student.display_order > 0).all()}

    target_ids = recent_ids | priority_ids | ordered_ids
    if not target_ids:
        target_ids = {s.id for s in Student.query.all()}

    return (
        Student.query.filter(Student.id.in_(target_ids))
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

    # 3. 対象生徒と過去の学習記録（担当履歴）を取得
    students = get_active_students_for_date(target_date)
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
    # - past_staff_stats: {staff_id: {"count": n, "last_date": date}}
    student_last_staff: dict[int, tuple[int, date]] = {}
    student_past_stats: dict[int, dict[int, dict]] = defaultdict(dict)

    for rec in records:
        if rec.staff_id not in staff_by_id:
            continue
        sid = rec.student_id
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

    # 4. 手動保存済みの割当（オーバーライド）を取得
    saved_overrides = {
        a.student_id: a
        for a in StudentAssignment.query.filter_by(lesson_date=target_date).all()
    }

    # 5. 担当負荷バランス計算用カウント（まず確定している担当をカウント）
    assigned_load: dict[int, int] = defaultdict(int)
    preliminary_assignments: dict[int, dict] = {}

    for s in students:
        last_info = student_last_staff.get(s.id)
        last_staff_id = last_info[0] if last_info else None
        last_lesson_date = last_info[1] if last_info else None
        last_staff_status = (
            "absent"
            if last_staff_id in absent_ids
            else ("present" if last_staff_id in present_ids else "unknown")
        )

        # 過去担当スタッフ一覧（前回担当を除く、直近担当日→担当回数順）
        past_other_staff = [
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
            if st_id != last_staff_id
        ]
        past_other_staff.sort(
            key=lambda x: (
                x["last_date"] or date.min,
                x["count"],
            ),
            reverse=True,
        )

        override = saved_overrides.get(s.id)
        if (
            override
            and override.assigned_staff_id in staff_by_id
            and override.assigned_staff_id not in absent_ids
        ):
            assigned_id = override.assigned_staff_id
            assigned_load[assigned_id] += 1
            preliminary_assignments[s.id] = {
                "student": s,
                "last_staff_id": last_staff_id,
                "last_staff_name": staff_name_map.get(last_staff_id, "─") if last_staff_id else "─",
                "last_lesson_date": last_lesson_date,
                "last_staff_status": last_staff_status if last_staff_id else "none",
                "past_other_staff": past_other_staff,
                "assigned_staff_id": assigned_id,
                "assigned_staff_name": staff_name_map[assigned_id],
                "reassigned": assigned_id != last_staff_id,
                "is_manual": True,
                "reason": override.reason or "手動設定",
            }
        elif last_staff_id and last_staff_id not in absent_ids:
            # 前回担当が欠席ではない → そのまま継続
            assigned_load[last_staff_id] += 1
            reason = "前回担当" if last_staff_id in present_ids else "前回担当（出欠未回答）"
            preliminary_assignments[s.id] = {
                "student": s,
                "last_staff_id": last_staff_id,
                "last_staff_name": staff_name_map[last_staff_id],
                "last_lesson_date": last_lesson_date,
                "last_staff_status": last_staff_status,
                "past_other_staff": past_other_staff,
                "assigned_staff_id": last_staff_id,
                "assigned_staff_name": staff_name_map[last_staff_id],
                "reassigned": False,
                "is_manual": False,
                "reason": reason,
            }
        else:
            # 再割当が必要（前回担当が欠席、または過去記録なし）
            preliminary_assignments[s.id] = {
                "student": s,
                "last_staff_id": last_staff_id,
                "last_staff_name": staff_name_map.get(last_staff_id, "─") if last_staff_id else "─",
                "last_lesson_date": last_lesson_date,
                "last_staff_status": last_staff_status if last_staff_id else "none",
                "past_other_staff": past_other_staff,
                "assigned_staff_id": None,
                "assigned_staff_name": "未割当",
                "reassigned": False,
                "is_manual": False,
                "reason": "過去記録なし" if not last_staff_id else "",
            }

    # 6. 前回担当が欠席の生徒を、過去に担当した別スタッフ優先で自動再割当
    reassigned_count = 0
    unassigned_absent_count = 0

    for s in students:
        entry = preliminary_assignments[s.id]
        if entry["assigned_staff_id"] is not None or not entry["last_staff_id"]:
            continue

        past_candidates = entry["past_other_staff"]

        # 優先順位1: 過去にこの生徒を担当し、かつ今回「出席」のスタッフ（担当生徒数が少ない順→最近/回数優先）
        present_past = [c for c in past_candidates if c["status"] == "present"]
        # 優先順位2: 過去にこの生徒を担当し、かつ欠席ではない（未回答）スタッフ
        non_absent_past = [c for c in past_candidates if c["status"] != "absent"]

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
            reason = f"過去担当から自動再割当（過去{present_past[0]['count']}回・出席）"
        elif non_absent_past:
            non_absent_past.sort(
                key=lambda c: (
                    assigned_load[c["staff_id"]],
                    -(c["last_date"].toordinal() if c["last_date"] else 0),
                    -c["count"],
                )
            )
            chosen_id = non_absent_past[0]["staff_id"]
            reason = f"過去担当から自動再割当（過去{non_absent_past[0]['count']}回・出欠未回答）"
        elif present_ids:
            # 優先順位3: 過去担当に空きがない場合、今回出席スタッフの中から担当数が最少の人を割当
            best_present_id = min(present_ids, key=lambda sid: (assigned_load[sid], sid))
            chosen_id = best_present_id
            reason = "出席スタッフから自動再割当（過去担当なし）"
        else:
            reason = "割当可能なスタッフなし（要手動確認）"
            unassigned_absent_count += 1

        if chosen_id is not None:
            assigned_load[chosen_id] += 1
            entry["assigned_staff_id"] = chosen_id
            entry["assigned_staff_name"] = staff_name_map[chosen_id]
            entry["reassigned"] = True
            entry["reason"] = reason
            reassigned_count += 1
        else:
            entry["reason"] = reason

    assignments = [preliminary_assignments[s.id] for s in students]

    return {
        "target_date": target_date,
        "month_sundays": month_sundays,
        "monthly_date_counts": monthly_date_counts,
        "staff_attendance_list": staff_attendance_list,
        "assignments": assignments,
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
        ],
    }
