from flask import (
    Blueprint,
    render_template,
    request,
    redirect,
    url_for,
    flash,
    current_app,
)
from datetime import date, datetime
from flask_login import current_user, login_required

# 必要なモデルとDBをインポート
from app import db
from app.models import Student, Staff, LearningRecord

# ブループリントの定義
record_bp = Blueprint("record", __name__)


def get_textbook_choices():
    """
    発注画面（TEXTBOOK_ITEMS）と同じテキスト教材の一覧を返す。
    「注文部数」を除去した綺麗な教材名リスト。
    """
    from app.textbook.routes import TEXTBOOK_ITEMS

    choices = ["テキスト 利用せず"]
    for item in TEXTBOOK_ITEMS:
        label = item.get("label", "").replace("注文部数", "").strip()
        if label and label not in choices:
            choices.append(label)
    return choices


@record_bp.route("/create", methods=["GET", "POST"])
@login_required
def create_record():
    # URLパラメータから student_id を受け取る（例: /create?student_id=1）
    # 管理者かどうかを判定
    is_admin = current_user.role == "admin"
    student_id = request.args.get("student_id")

    if request.method == "POST":
        try:
            # 管理者の場合は指定された staff_id (User.id)、スタッフ本人の場合は current_user.id
            staff_id_raw = request.form.get("staff_id")
            if is_admin and staff_id_raw and staff_id_raw.strip().isdigit():
                staff_id = int(staff_id_raw)
            else:
                staff_id = current_user.id

            student_id_raw = request.form.get("student_id")
            student_id = (
                int(student_id_raw)
                if student_id_raw and student_id_raw.strip() != ""
                else None
            )
            date_str = request.form.get("lesson_date")
            progress = request.form.get("textbook_progress")
            content = request.form.get("today_learning_content")

            # 日付変換
            lesson_date = (
                datetime.strptime(date_str, "%Y-%m-%d").date()
                if date_str
                else datetime.utcnow().date()
            )

            # 学習記録の保存
            new_record = LearningRecord(
                student_id=student_id,
                staff_id=staff_id,
                lesson_date=lesson_date,
                textbook_progress=progress,
                today_learning_content=content,
            )

            db.session.add(new_record)
            db.session.commit()

            flash("学習記録を保存しました。", "success")
            return redirect(url_for("student.student_list"))

        except Exception as e:
            db.session.rollback()
            flash(f"保存中にエラーが発生しました: {str(e)}", "danger")

    # フォーム表示用のデータ準備
    # 管理者なら全員を表示、そうでなければ自分だけを表示
    from sqlalchemy.orm import joinedload
    from app.staff.routes import _decrypt_staff_fields

    if is_admin:
        staff_list = Staff.query.options(joinedload(Staff.user)).all()
    else:
        staff_list = (
            Staff.query.options(joinedload(Staff.user))
            .filter(Staff.user_id == current_user.id)
            .all()
        )
    for st in staff_list:
        _decrypt_staff_fields(st)

    # パフォーマンス改善提案:
    # 生徒数が非常に多い場合、全件取得は非効率になる可能性があります。
    # 将来的には、Ajaxによる検索機能やID直接入力など、UIの変更を検討すると良いでしょう。
    students = Student.query.order_by(Student.name_kana).all()

    return render_template(
        "record/create.html",
        students=students,
        staff_list=staff_list,
        selected_student_id=int(student_id) if student_id else None,
        today=date.today().isoformat(),  # 今日の日付を渡す
        is_admin=is_admin,
        textbook_choices=get_textbook_choices(),
    )


@record_bp.route("/list/<int:student_id>")
@login_required
def record_list(student_id):
    # 生徒情報と、その生徒に紐づく全学習記録を取得
    from sqlalchemy.orm import joinedload

    student = Student.query.get_or_404(student_id)
    records = (
        LearningRecord.query.options(joinedload(LearningRecord.writer_staff))
        .filter_by(student_id=student_id)
        .order_by(LearningRecord.lesson_date.desc())
        .all()
    )

    return render_template("record/list.html", student=student, records=records)


@record_bp.route("/<int:record_id>/edit", methods=["GET", "POST"])
@login_required
def edit_record(record_id):
    record = LearningRecord.query.get_or_404(record_id)

    # 権限チェック: LearningRecord.staff_id は users.id を格納しているため current_user.id と照合
    if current_user.role != "admin" and current_user.id != record.staff_id:
        flash("この学習記録を編集する権限がありません。", "danger")
        return redirect(url_for("record.record_list", student_id=record.student_id))

    if request.method == "POST":
        try:
            record.textbook_progress = request.form.get("textbook_progress")
            record.today_learning_content = request.form.get("today_learning_content")

            # 日付のバリデーション
            date_str = request.form.get("lesson_date")
            if not date_str:
                flash("日付を入力してください。", "danger")
                return redirect(url_for("record.edit_record", record_id=record_id))
            record.lesson_date = datetime.strptime(date_str, "%Y-%m-%d").date()

            db.session.commit()
            flash("学習記録を更新しました。", "success")
            return redirect(url_for("record.record_list", student_id=record.student_id))
        except ValueError:  # 日付パースエラー
            db.session.rollback()
            current_app.logger.error(
                f"Date parsing error in edit_record {record_id}: {request.form.get('lesson_date')}",
                exc_info=True,
            )
            flash("日付の形式が正しくありません。", "danger")
            return redirect(url_for("record.edit_record", record_id=record_id))
        except Exception as e:
            db.session.rollback()
            current_app.logger.error(
                f"Error updating learning record {record_id}: {e}", exc_info=True
            )
            flash(f"更新エラー: {str(e)}", "danger")

    return render_template(
        "record/edit.html",
        record=record,
        textbook_choices=get_textbook_choices(),
    )


def _normalize_textbook_name(raw_val: str | None) -> str | None:
    """学習記録の textbook_progress から有効なテキスト名を返す（空や「利用せず」は None）。"""
    if not raw_val:
        return None
    cleaned = str(raw_val).strip()
    if not cleaned:
        return None
    if cleaned in ("テキスト 利用せず", "テキスト利用せず", "なし", "無し", "-", "─"):
        return None
    return cleaned


@record_bp.route("/overview")
@login_required
def learning_overview():
    """
    スタッフごとに生徒をグループ分けした学習記録リスト。
    生徒を選択すると「最後の学習記録」と「完了したテキスト一覧」を表示する。
    """
    from collections import defaultdict
    from sqlalchemy.orm import joinedload
    from app.models import User
    from app.staff.attendance_service import get_staff_display_name

    students = (
        Student.query.order_by(
            Student.display_order.asc().nulls_last(), Student.name_kana.asc()
        ).all()
    )
    records = (
        LearningRecord.query.options(
            joinedload(LearningRecord.writer_staff).joinedload(User.staff_profile)
        )
        .order_by(LearningRecord.lesson_date.desc(), LearningRecord.id.desc())
        .all()
    )

    records_by_student: dict[int, list[LearningRecord]] = defaultdict(list)
    for rec in records:
        records_by_student[rec.student_id].append(rec)

    staff_groups_map: dict[int | None, dict] = {}
    student_details: dict[str, dict] = {}

    for s in students:
        s_records = records_by_student.get(s.id, [])
        latest = s_records[0] if s_records else None

        if latest and latest.writer_staff:
            staff_id = latest.writer_staff.id
            staff_name = get_staff_display_name(latest.writer_staff, surname_only=False)
            staff_photo_path = (
                latest.writer_staff.staff_profile.face_photo_path
                if latest.writer_staff.staff_profile
                and latest.writer_staff.staff_profile.face_photo_path
                else ""
            )
        else:
            staff_id = None
            staff_name = "学習記録なし（未担当）"
            staff_photo_path = ""

        # テキスト履歴を時系列（古い順）で集計
        # 最新記録で使用中のテキストを「現在学習中」、それ以前に使用していた別テキストを「完了したテキスト」とする
        textbook_stats: dict[str, dict] = {}
        for r in reversed(s_records):
            tb = _normalize_textbook_name(r.textbook_progress)
            if not tb:
                continue
            d_str = r.lesson_date.strftime("%Y/%m/%d") if r.lesson_date else ""
            if tb not in textbook_stats:
                textbook_stats[tb] = {
                    "name": tb,
                    "count": 1,
                    "first_date": d_str,
                    "last_date": d_str,
                }
            else:
                textbook_stats[tb]["count"] += 1
                if d_str:
                    textbook_stats[tb]["last_date"] = d_str

        latest_tb = _normalize_textbook_name(latest.textbook_progress) if latest else None
        current_textbook = textbook_stats.get(latest_tb) if latest_tb else None
        completed_textbooks = [
            info for name, info in textbook_stats.items() if name != latest_tb
        ]

        latest_record_dict = None
        if latest:
            latest_writer = (
                get_staff_display_name(latest.writer_staff, surname_only=False)
                if latest.writer_staff
                else "不明"
            )
            latest_record_dict = {
                "id": latest.id,
                "lesson_date": (
                    latest.lesson_date.strftime("%Y年%m月%d日")
                    if latest.lesson_date
                    else ""
                ),
                "lesson_date_short": (
                    latest.lesson_date.strftime("%Y/%m/%d")
                    if latest.lesson_date
                    else ""
                ),
                "lesson_date_sort": (
                    latest.lesson_date.toordinal() if latest.lesson_date else 0
                ),
                "textbook_progress": latest.textbook_progress or "テキスト 利用せず",
                "content": latest.today_learning_content or "",
                "staff_name": latest_writer,
                "can_edit": (
                    current_user.role == "admin" or current_user.id == latest.staff_id
                ),
                "edit_url": url_for("record.edit_record", record_id=latest.id),
            }

        detail_obj = {
            "id": s.id,
            "name": s.name_kana,
            "country": s.country_of_origin or "",
            "jlpt_level": s.jlpt_level or "",
            "face_photo_path": s.face_photo_path or "",
            "staff_id": staff_id,
            "staff_name": staff_name,
            "staff_photo_path": staff_photo_path,
            "total_records": len(s_records),
            "latest_record": latest_record_dict,
            "current_textbook": current_textbook,
            "completed_textbooks": completed_textbooks,
            "all_records_url": url_for("record.record_list", student_id=s.id),
            "create_record_url": url_for("record.create_record", student_id=s.id),
        }
        student_details[str(s.id)] = detail_obj

        if staff_id not in staff_groups_map:
            staff_groups_map[staff_id] = {
                "staff_id": staff_id,
                "staff_name": staff_name,
                "staff_photo_path": staff_photo_path,
                "is_current_user": (staff_id == current_user.id),
                "students": [],
            }
        staff_groups_map[staff_id]["students"].append(detail_obj)

    # グループ内の生徒は最新レッスン日降順 → 名前順
    for grp in staff_groups_map.values():
        grp["students"].sort(
            key=lambda x: (
                -(x["latest_record"]["lesson_date_sort"] if x["latest_record"] else 0),
                x["name"],
            )
        )

    # スタッフグループ順: ログイン中のスタッフを最上位 → 担当スタッフ（五十音/名前順） → 未担当を最後
    staff_groups = sorted(
        staff_groups_map.values(),
        key=lambda g: (
            0 if g["is_current_user"] else (2 if g["staff_id"] is None else 1),
            g["staff_name"],
        ),
    )

    selected_student_id = request.args.get("student_id", type=int)
    if selected_student_id is None or str(selected_student_id) not in student_details:
        selected_student_id = None
        for grp in staff_groups:
            if grp["students"]:
                selected_student_id = grp["students"][0]["id"]
                break

    return render_template(
        "record/overview.html",
        staff_groups=staff_groups,
        student_details=student_details,
        selected_student_id=selected_student_id,
        total_students=len(students),
        total_staff_groups=sum(1 for g in staff_groups if g["staff_id"] is not None),
    )
