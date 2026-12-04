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
