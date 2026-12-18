import os
import json
from functools import lru_cache
from datetime import datetime
from flask import Blueprint, render_template, request, redirect, url_for, flash, current_app
from flask_login import current_user, login_required
from app.models import db, User, Staff
from app.crypto import decrypt_value
from app.limiter import limiter
from werkzeug.security import generate_password_hash
import cloudinary
import cloudinary.uploader
from email.message import EmailMessage
from sqlalchemy.orm import joinedload

staff_bp = Blueprint("staff", __name__)

# --- 定数定義 ---
ALLOWED_EXTENSIONS = {"png", "jpg", "jpeg", "gif"}
CLOUDINARY_STAFF_FOLDER = "staffs"
CLOUDINARY_EAGER_TRANSFORMATION = [
    {
        "crop": "thumb",  # 顔がきれいに収まるサムネイルモード
        "gravity": "face",  # AIによる顔認識（高精度なら "adv_face"）
        "zoom": 0.7,  # 顔を大きくする（数字が小さいほどドアップ）
        "width": 200,  # 最終的な横幅
        "height": 200,  # 最終的な縦幅
        "fetch_format": "auto",  # PWA・スマホ用に自動軽量化
        "quality": "auto",  # 画質を自動最適化
    }
]


@lru_cache(maxsize=None)
def get_region_data():
    """地域データをJSONファイルから読み込み、キャッシュする"""
    current_dir = os.path.dirname(os.path.abspath(__file__))
    path = os.path.join(current_dir, "..", "common", "region_data.json")
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


# MOTHER_LANGUAGEはstaff/routes.pyでは使われていないため、キャッシュ関数は不要


# --- ヘルパー関数 ---
def allowed_file(filename):
    """ファイル名が許可された拡張子を持つかチェックする"""
    return "." in filename and filename.rsplit(".", 1)[1].lower() in ALLOWED_EXTENSIONS


def _upload_face_photo(file):
    """
    顔写真をCloudinaryにアップロードし、そのURLを返す。
    許可されていないファイル形式の場合はNoneを返す。
    """
    if file and file.filename != "":
        if allowed_file(file.filename):
            try:
                from app.storage import is_gcs_enabled, upload_file_to_gcs

                if is_gcs_enabled():
                    return upload_file_to_gcs(
                        file, folder=CLOUDINARY_STAFF_FOLDER, is_image=True
                    )
                upload_result = cloudinary.uploader.upload(
                    file,
                    folder=CLOUDINARY_STAFF_FOLDER,
                    eager=CLOUDINARY_EAGER_TRANSFORMATION,
                )
                # eager変換が適用されたURLを取得
                return upload_result.get("eager")[0].get("secure_url")
            except Exception as e:
                current_app.logger.error(
                    f"Cloudinary upload failed: {e}", exc_info=True
                )
                flash("顔写真のアップロード中にエラーが発生しました。", "danger")
                return None
        else:
            flash(
                f"許可されていないファイル形式です。({', '.join(ALLOWED_EXTENSIONS)} のみ)",
                "danger",
            )
            return None
    return None


def _parse_date_or_none(date_str):
    """日付文字列をdatetime.dateオブジェクトにパースする。無効な場合はNoneを返す。"""
    if date_str:
        try:
            return datetime.strptime(date_str, "%Y-%m-%d").date()
        except ValueError:
            current_app.logger.warning(f"Invalid date format received: {date_str}")
            return None
    return None


def _is_encrypted_token(val) -> bool:
    if not val:
        return False
    s = str(val).strip()
    return s.startswith("gAAAAA") and len(s) >= 80


def _safe_decrypt_field(val) -> str:
    """多重暗号化にも対応して復号する。鍵不一致等で復号不能な暗号文のままなら空文字を返す。"""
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
    return "" if _is_encrypted_token(cur) else cur


def _decrypt_staff_fields(staff):
    """Staffモデルの暗号化フィールドを確実に復号するヘルパー（復号不能時はUserの平文項目へフォールバック）"""
    if not staff:
        return staff

    last_kanji = _safe_decrypt_field(staff.last_name_kanji)
    first_kanji = _safe_decrypt_field(staff.first_name_kanji)

    # 復号できなかった場合は users.name（平文）から姓・名へフォールバック
    if not last_kanji and not first_kanji and getattr(staff, "user", None) and staff.user.name:
        raw_user_name = _safe_decrypt_field(staff.user.name)
        parts = raw_user_name.replace("　", " ").split(None, 1)
        if len(parts) == 2:
            last_kanji, first_kanji = parts[0], parts[1]
        elif len(parts) == 1:
            last_kanji, first_kanji = parts[0], ""

    staff.last_name_kanji = last_kanji
    staff.first_name_kanji = first_kanji
    staff.last_name_kana = _safe_decrypt_field(staff.last_name_kana)
    staff.first_name_kana = _safe_decrypt_field(staff.first_name_kana)

    decrypted_email = _safe_decrypt_field(staff.email)
    if not decrypted_email and getattr(staff, "user", None) and staff.user.username:
        decrypted_email = staff.user.username
    staff.email = decrypted_email

    staff.post_code = _safe_decrypt_field(staff.post_code)
    staff.address = _safe_decrypt_field(staff.address)
    staff.tel_main = _safe_decrypt_field(staff.tel_main)
    staff.tel_sub = _safe_decrypt_field(staff.tel_sub)
    return staff


# --- ルート定義 ---
@staff_bp.route("/create", methods=["GET", "POST"])
@login_required
def create_staff():
    # 管理者権限チェック
    if current_user.role != "admin":
        flash("スタッフを登録する権限がありません。", "danger")
        return redirect(url_for("staff.staff_list"))

    if request.method == "POST":
        email = request.form.get("email")
        line_user_id = request.form.get("line_user_id")
        plain_password = request.form.get("password")

        is_admin = current_user.role == "admin"

        # --- バリデーション ---
        # 管理者の場合はメールとパスワードのみ必須。それ以外は従来通り。
        required_fields_missing = False
        if not email or not plain_password:
            required_fields_missing = True

        if required_fields_missing:
            flash("メールアドレスとパスワードは必須入力です。", "danger")
            return render_template("staff/edit.html", staff=None, is_admin=is_admin)

        # ユーザー名（メールアドレス）の重複チェック
        if User.query.filter_by(username=email).first():
            flash(
                "このGmailアドレスは既にシステムアカウントとして登録されています。",
                "danger",
            )
            return render_template("staff/edit.html", staff=None, is_admin=is_admin)

        last_name = request.form.get("last_name_kanji", "").strip()
        first_name = request.form.get("first_name_kanji", "").strip()

        # フルネームの生成
        full_name = f"{last_name} {first_name}".strip()
        if not full_name and email:
            full_name = email.split("@")[0]

        # 顔写真のアップロード
        face_photo_path = _upload_face_photo(request.files.get("face_photo"))
        if (
            face_photo_path is None
            and "face_photo" in request.files
            and request.files["face_photo"].filename != ""
        ):
            # アップロードに失敗したが、ファイルが選択されていた場合
            return render_template("staff/edit.html", staff=None, is_admin=is_admin)

        try:
            # 1. ユーザーアカウント作成
            new_user = User(
                username=email,
                line_user_id=line_user_id,
                role="staff",
                name=full_name,
                password_hash=generate_password_hash(plain_password),
            )
            db.session.add(new_user)
            db.session.flush()  # new_user.id を確定させる

            # 2. スタッフプロフィール作成 (確定した face_photo_path を登録)
            new_staff = Staff(
                user_id=new_user.id,
                email=email,
                face_photo_path=face_photo_path,  # ★ データベースにファイル名を保存
                last_name_kanji=last_name or "",
                first_name_kanji=first_name or "",
                last_name_kana=request.form.get("last_name_kana") or "",
                first_name_kana=request.form.get("first_name_kana") or "",
                post_code=request.form.get("post_code") or "",
                address=request.form.get("address") or "",
                tel_main=request.form.get("tel_main") or "",
                tel_sub=request.form.get("tel_sub"),
                exp_jp=request.form.get("exp_jp"),
                exp_other=request.form.get("exp_other"),
                hobbies=request.form.get("hobbies") or "",
                skills=request.form.get("skills"),
                qualifications=request.form.get("qualifications"),
            )

            new_staff.submission_date = _parse_date_or_none(
                request.form.get("submission_date")
            )

            db.session.add(new_staff)
            db.session.commit()

            flash(f"{full_name} さんのスタッフ登録が完了しました。", "success")

            # # ==========================================
            # # 3. メール送信処理
            # # ==========================================
            # try:
            #     sender_email = os.getenv("MAIL_USERNAME")
            #     sender_password = os.getenv("MAIL_PASSWORD")
            #     smtp_server = os.getenv("MAIL_SERVER")
            #     smtp_port = os.getenv("MAIL_PORT")

            #     if not all([sender_email, sender_password, smtp_server, smtp_port]):
            #         current_app.logger.warning(
            #             "Email configuration is incomplete. Skipping email sending."
            #         )
            #         flash(
            #             "スタッフ登録は完了しましたが、メール設定が不完全なため通知メールは送信されませんでした。",
            #             "warning",
            #         )
            #     else:
            #         # EmailMessageを使って件名と本文を設定
            #         msg = EmailMessage()
            #         msg["Subject"] = "武里日本語教室 スタッフ登録完了のお知らせ"
            #         msg["From"] = sender_email
            #         msg["To"] = email
            #         msg.set_content(f"""{full_name}様

            # 武里日本語教室のスタッフ登録が完了しました。
            # 以下の情報でログインできます。

            # ログインID (メールアドレス): {email}
            # 初期パスワード: {plain_password}
            # Lineグループ：https://line.me/ti/g/8YXH2Hqac2

            # ログイン後、パスワードの変更をお勧めします。

            # よろしくお願いいたします。
            # 武里日本語教室 運営事務局
            # """)

            #         # Mac環境のSSL証明書エラーをスキップするための設定
            #         context = ssl._create_unverified_context()

            #         # ポート587 (TLS/STARTTLS) と ポート465 (SSL) で接続方式を切り替える
            #         if str(smtp_port) == "587":
            #             with smtplib.SMTP(smtp_server, smtp_port) as server:
            #                 server.starttls(context=context)  # unverified_contextを適用
            #                 server.login(sender_email, sender_password)
            #                 server.send_message(msg)  # send_messageに変更
            #         else:
            #             with smtplib.SMTP_SSL(
            #                 smtp_server, smtp_port, context=context
            #             ) as server:
            #                 server.login(sender_email, sender_password)
            #                 server.send_message(msg)

            #         flash("スタッフ登録完了の通知メールを送信しました。", "info")
            # except Exception as mail_e:
            #     current_app.logger.error(
            #         f"Failed to send registration email to {email}: {mail_e}",
            #         exc_info=True,
            #     )
            #     flash(
            #         "スタッフ登録は完了しましたが、通知メールの送信に失敗しました。",
            #         "warning",
            #     )

            # 処理がすべて終わったら一覧画面へリダイレクト
            return redirect(url_for("staff.staff_list"))

        except Exception as e:
            db.session.rollback()
            current_app.logger.error(f"Error creating staff: {e}", exc_info=True)
            flash(f"登録中にエラーが発生しました: {str(e)}", "danger")

    return render_template(
        "staff/edit.html", staff=None, is_admin=current_user.role == "admin"
    )


# スタッフ情報の編集（写真の差し替え変更に対応）
@staff_bp.route("/<int:id>/edit", methods=["GET", "POST"])
@login_required
def edit_staff(id):
    staff = Staff.query.get_or_404(id)
    user = User.query.get_or_404(staff.user_id)

    # 権限チェック: 管理者でない、かつ自身のスタッフ情報でない場合は編集不可
    if current_user.role != "admin" and current_user.id != staff.user_id:
        flash("他のユーザーの情報を編集する権限がありません。")
        return redirect(url_for("staff.staff_list"))  # 適切なリダイレクト先

    if request.method == "POST":
        # 顔写真のアップロード（既存のパスを上書き）
        new_face_photo_path = _upload_face_photo(request.files.get("face_photo"))
        if new_face_photo_path is not None:
            staff.face_photo_path = new_face_photo_path
        elif (
            "face_photo" in request.files and request.files["face_photo"].filename != ""
        ):
            # アップロードに失敗したが、ファイルが選択されていた場合
            return render_template("staff/edit.html", staff=staff)

        try:
            staff.last_name_kanji = request.form.get("last_name_kanji")
            staff.first_name_kanji = request.form.get("first_name_kanji")
            staff.last_name_kana = request.form.get("last_name_kana")
            staff.first_name_kana = request.form.get("first_name_kana")
            staff.post_code = request.form.get("post_code")
            staff.address = request.form.get("address")
            staff.tel_main = request.form.get("tel_main")
            staff.tel_sub = request.form.get("tel_sub")
            staff.exp_jp = request.form.get("exp_jp")
            staff.exp_other = request.form.get("exp_other")
            staff.hobbies = request.form.get("hobbies")
            staff.skills = request.form.get("skills")
            staff.qualifications = request.form.get("qualifications")

            staff.submission_date = _parse_date_or_none(
                request.form.get("submission_date")
            )

            db.session.commit()
            flash("スタッフ情報を更新しました。", "success")
            return redirect(url_for("staff.staff_list"))
        except Exception as e:
            db.session.rollback()
            current_app.logger.error(f"Error updating staff {id}: {e}", exc_info=True)
            flash(f"更新中にエラーが発生しました: {str(e)}", "danger")

    _decrypt_staff_fields(staff)
    return render_template("staff/edit.html", staff=staff, user=user)


@staff_bp.route("/")
@login_required
def staff_list():
    # N+1問題対策: joinedload を使って関連するUserオブジェクトも一度に取得
    all_staff = (
        Staff.query.join(User)
        .filter(User.is_deleted.is_(False))
        .options(joinedload(Staff.user))
        .order_by(Staff.id.asc())
        .all()
    )

    region_data = get_region_data()
    for staff in all_staff:
        # 暗号化フィールドを確実に復号
        _decrypt_staff_fields(staff)

        # DB内の staff.address は変更せず、表示専用の display_address 属性に格納
        staff.display_address = staff.address or "未登録"
        if not staff.address:
            continue

        found = False
        # 1. 住所に都道府県名が含まれる場合はその都道府県内を優先探索（高速化）
        for region, prefs in region_data.items():
            for pref, cities in prefs.items():
                if pref in staff.address:
                    for city in cities:
                        if city in staff.address:
                            staff.display_address = f"{pref}{city}"
                            found = True
                            break
                if found:
                    break
            if found:
                break

        # 2. 都道府県名が記載されていない場合は全体から探索
        if not found:
            for region, prefs in region_data.items():
                for pref, cities in prefs.items():
                    for city in cities:
                        if city in staff.address:
                            staff.display_address = f"{pref}{city}"
                            found = True
                            break
                    if found:
                        break
                if found:
                    break

    return render_template(
        "staff/list.html", staff_list=all_staff, current_user=current_user
    )


@staff_bp.route("/<int:id>/delete", methods=["POST"])
@login_required
def delete_staff(id):
    # 管理者権限チェック（管理者のみ削除可能にする場合）
    if current_user.role != "admin":
        flash("スタッフを削除する権限がありません。", "danger")
        return redirect(url_for("staff.staff_list"))

    staff = Staff.query.get_or_404(id)
    user = User.query.get_or_404(staff.user_id)

    try:
        # 論理削除フラグを立てる（物理削除 db.session.delete() は使わない）
        user.is_deleted = True
        db.session.commit()
        flash(f"{user.name} さんのアカウントを削除しました。", "success")

    except Exception as e:
        db.session.rollback()
        current_app.logger.error(f"Error deleting staff {id}: {e}", exc_info=True)
        flash(f"削除中にエラーが発生しました: {str(e)}", "danger")

    return redirect(url_for("staff.staff_list"))


def _parse_target_sunday(date_str: str | None):
    from app.staff.attendance_service import get_sunday_of_week

    if date_str:
        try:
            return get_sunday_of_week(datetime.strptime(date_str, "%Y-%m-%d").date())
        except ValueError:
            pass
    return get_sunday_of_week(datetime.now().date())


@staff_bp.route("/attendance")
@login_required
def staff_attendance():
    """スタッフ出欠一覧（1ヶ月分マトリクス）＆ 欠席スタッフの生徒自動再割当ページ"""
    from app.line_messaging import is_line_configured
    from app.staff.attendance_service import (
        build_staff_attendance_and_assignments,
        get_sundays_in_month,
    )

    month_str = request.args.get("month")
    date_str = request.args.get("date")

    if month_str and not date_str:
        try:
            year_val, month_val = map(int, month_str.split("-"))
            month_sundays_tmp = get_sundays_in_month(year_val, month_val)
            if month_sundays_tmp:
                target_date = month_sundays_tmp[0]
            else:
                all_sundays = get_sundays_in_month(
                    year_val, month_val, include_holidays=True
                )
                target_date = all_sundays[0] if all_sundays else _parse_target_sunday(None)
        except Exception:
            target_date = _parse_target_sunday(None)
    else:
        target_date = _parse_target_sunday(date_str)
        if not date_str:
            from app.holidays import is_holiday, step_non_holiday_sunday

            if is_holiday(target_date):
                target_date = step_non_holiday_sunday(target_date, direction=1)

    data = build_staff_attendance_and_assignments(target_date)

    # 前月・翌月（YYYY-MM）を計算
    if target_date.month == 1:
        prev_month = f"{target_date.year - 1}-12"
    else:
        prev_month = f"{target_date.year}-{target_date.month - 1:02d}"

    if target_date.month == 12:
        next_month = f"{target_date.year + 1}-01"
    else:
        next_month = f"{target_date.year}-{target_date.month + 1:02d}"

    current_month = f"{target_date.year}-{target_date.month:02d}"

    from app.models import LineAttendanceLog

    unsynced_line_count = LineAttendanceLog.query.filter_by(synced=False).count()

    return render_template(
        "staff/attendance.html",
        target_date=target_date,
        current_month=current_month,
        prev_month=prev_month,
        next_month=next_month,
        month_sundays=data["month_sundays"],
        month_holidays=data["month_holidays"],
        is_holiday_date=data["is_holiday_date"],
        holiday_reason=data["holiday_reason"],
        monthly_date_counts=data["monthly_date_counts"],
        staff_attendance_list=data["staff_attendance_list"],
        assignments=data["assignments"],
        summary=data["summary"],
        available_staff_options=data["available_staff_options"],
        line_configured=is_line_configured(),
        unsynced_line_count=unsynced_line_count,
    )


@staff_bp.route("/attendance/update", methods=["POST"])
@login_required
def update_staff_attendance():
    """スタッフの出欠ステータスを手動更新する"""
    from app.staff.attendance_service import upsert_staff_attendance

    target_date = _parse_target_sunday(request.form.get("date"))
    return_date = _parse_target_sunday(
        request.form.get("return_date") or request.form.get("date")
    )
    staff_id = request.form.get("staff_id", type=int)
    status = request.form.get("status", "unknown")

    if not staff_id or status not in ("present", "absent", "unknown"):
        flash("出欠の更新パラメータが不正です。", "danger")
        return redirect(
            url_for("staff.staff_attendance", date=return_date.strftime("%Y-%m-%d"))
        )

    # 一般スタッフは自分自身のみ変更可、管理者は全員変更可
    if current_user.role != "admin" and current_user.id != staff_id:
        flash("他のスタッフの出欠を変更する権限がありません。", "danger")
        return redirect(
            url_for("staff.staff_attendance", date=return_date.strftime("%Y-%m-%d"))
        )

    from app.holidays import is_holiday

    if is_holiday(target_date):
        flash(
            f"{target_date.month}月{target_date.day}日はお休み（holidays.txt）のため出欠対象外です。",
            "warning",
        )
        return redirect(
            url_for("staff.staff_attendance", date=return_date.strftime("%Y-%m-%d"))
        )

    upsert_staff_attendance(
        staff_id=staff_id,
        lesson_date=target_date,
        status=status,
        source="manual",
    )
    status_ja = {"present": "出席", "absent": "欠席", "unknown": "未回答"}[status]
    flash(
        f"{target_date.month}月{target_date.day}日の出欠を「{status_ja}」に更新しました。",
        "success",
    )
    return redirect(
        url_for("staff.staff_attendance", date=return_date.strftime("%Y-%m-%d"))
    )


@staff_bp.route("/assignments")
@login_required
def student_assignments():
    """生徒自動担当割ふりページ（欠席スタッフの生徒を過去担当へ自動再割当）"""
    from app.holidays import is_holiday, step_non_holiday_sunday
    from app.line_messaging import is_line_configured
    from app.staff.attendance_service import build_staff_attendance_and_assignments

    date_str = request.args.get("date")
    target_date = _parse_target_sunday(date_str)
    if not date_str and is_holiday(target_date):
        target_date = step_non_holiday_sunday(target_date, direction=1)
    data = build_staff_attendance_and_assignments(target_date)

    prev_sunday = step_non_holiday_sunday(target_date, direction=-1)
    next_sunday = step_non_holiday_sunday(target_date, direction=1)

    return render_template(
        "staff/assignments.html",
        target_date=target_date,
        prev_sunday=prev_sunday,
        next_sunday=next_sunday,
        is_holiday_date=data["is_holiday_date"],
        holiday_reason=data["holiday_reason"],
        month_sundays=data["month_sundays"],
        assignments=data["assignments"],
        staff_groups=data["staff_groups"],
        classroom_tables=data["classroom_tables"],
        reception_groups=data["reception_groups"],
        unassigned_group=data["unassigned_group"],
        max_students_per_staff=data["max_students_per_staff"],
        summary=data["summary"],
        available_staff_options=data["available_staff_options"],
        line_configured=is_line_configured(),
    )


@staff_bp.route("/attendance/assign", methods=["POST"])
@login_required
def update_student_assignment():
    """生徒の担当スタッフ割当を手動保存・または自動割当にリセットする"""
    from app.models import StudentAssignment

    if current_user.role != "admin":
        flash("担当割当を変更する権限がありません。", "danger")
        return redirect(url_for("staff.student_assignments"))

    target_date = _parse_target_sunday(request.form.get("date"))
    student_id = request.form.get("student_id", type=int)
    assigned_staff_id_raw = request.form.get("assigned_staff_id", "").strip()

    if not student_id:
        flash("生徒が指定されていません。", "danger")
        return redirect(
            url_for("staff.student_assignments", date=target_date.strftime("%Y-%m-%d"))
        )

    existing = StudentAssignment.query.filter_by(
        student_id=student_id, lesson_date=target_date
    ).first()

    if not assigned_staff_id_raw or assigned_staff_id_raw == "auto":
        if existing:
            db.session.delete(existing)
            db.session.commit()
        flash("自動割当にリセットしました。", "info")
    else:
        assigned_staff_id = int(assigned_staff_id_raw)
        if existing:
            existing.assigned_staff_id = assigned_staff_id
            existing.reason = "手動設定"
            existing.updated_at = datetime.utcnow()
        else:
            db.session.add(
                StudentAssignment(
                    student_id=student_id,
                    lesson_date=target_date,
                    assigned_staff_id=assigned_staff_id,
                    reason="手動設定",
                )
            )
        db.session.commit()
        flash("担当スタッフを手動設定しました。", "success")

    return redirect(
        url_for("staff.student_assignments", date=target_date.strftime("%Y-%m-%d"))
    )



@staff_bp.route("/attendance/import-poll", methods=["GET", "POST"])
@login_required
def import_line_poll():
    """LINE標準「投票」の結果（1ヶ月分）をコピー＆ペーストで一括取り込みする画面"""
    from collections import defaultdict
    from app.staff.attendance_service import (
        apply_line_poll_attendance,
        get_sundays_in_month,
        parse_line_poll_text,
    )

    if current_user.role != "admin":
        flash("LINE投票を取り込む権限がありません。", "danger")
        return redirect(url_for("staff.staff_attendance"))

    month_str = (
        request.form.get("month")
        or request.args.get("month")
        or datetime.now().strftime("%Y-%m")
    )
    try:
        year_val, month_val = map(int, month_str.split("-"))
    except Exception:
        now_d = datetime.now().date()
        year_val, month_val = now_d.year, now_d.month
        month_str = f"{year_val}-{month_val:02d}"

    month_sundays = get_sundays_in_month(year_val, month_val)
    poll_template_text = "\n".join(
        [f"{d.month}月{d.day}日（日）" for d in month_sundays]
    )

    raw_text = request.form.get("raw_text", "")
    mark_non_voters_absent = request.form.get("mark_non_voters_absent", "1") == "1"
    action = request.form.get("action", "")
    preview_data = None

    if request.method == "POST":
        if action == "preview":
            preview_data = parse_line_poll_text(raw_text, year_val, month_val)
        elif action == "apply":
            preview_data = parse_line_poll_text(raw_text, year_val, month_val)
            present_by_date: dict[str, list[int]] = defaultdict(list)

            # 1. 自動一致したスタッフを追加
            for day_info in preview_data["parsed_by_date"]:
                iso = day_info["iso"]
                for m in day_info["matched"]:
                    present_by_date[iso].append(m["staff_id"])

            # 2. 未一致の投票者について、管理者がプルダウンで手動紐付けした分を追加
            for idx, um in enumerate(preview_data["unmatched_voters"]):
                mapped_id_raw = request.form.get(f"unmatched_map_{idx}", "").strip()
                if mapped_id_raw.isdigit():
                    mapped_id = int(mapped_id_raw)
                    for iso in um["dates"]:
                        present_by_date[iso].append(mapped_id)

            res = apply_line_poll_attendance(
                year=year_val,
                month=month_val,
                present_by_date_iso=dict(present_by_date),
                mark_non_voters_absent=mark_non_voters_absent,
            )
            flash(
                f"{year_val}年{month_val}月のLINE投票を取り込みました（対象{res['updated_days']}日 / 出席:{res['present_total']}件・欠席:{res['absent_total']}件）。",
                "success",
            )
            return redirect(url_for("staff.staff_attendance", month=month_str))

    return render_template(
        "staff/import_poll.html",
        current_month=month_str,
        year=year_val,
        month=month_val,
        month_sundays=month_sundays,
        poll_template_text=poll_template_text,
        raw_text=raw_text,
        mark_non_voters_absent=mark_non_voters_absent,
        preview_data=preview_data,
    )


@staff_bp.route("/attendance/sync-line", methods=["POST"])
@login_required
def sync_line_attendance():
    """未紐付けのLINE出欠ログを手動で再同期する"""
    from app.staff.attendance_service import sync_unmatched_line_attendance

    if current_user.role != "admin":
        flash("同期を実行する権限がありません。", "danger")
        return redirect(url_for("staff.staff_attendance"))

    target_date = _parse_target_sunday(request.form.get("date"))
    res = sync_unmatched_line_attendance()
    flash(
        f"LINE出欠を同期しました（確認: {res['checked']}件 / 反映: {res['synced']}件 / 未紐付け残: {res['unmatched']}件）。",
        "info",
    )
    return redirect(
        url_for("staff.staff_attendance", date=target_date.strftime("%Y-%m-%d"))
    )


@staff_bp.route("/attendance/send-check", methods=["POST"])
@login_required
def send_line_attendance_check():
    """LINEグループへ出欠確認ボタン（Flex Message）を送信する"""
    from app.line_messaging import send_attendance_check_to_line_group

    if current_user.role != "admin":
        flash("LINEグループへ送信する権限がありません。", "danger")
        return redirect(url_for("staff.staff_attendance"))

    target_date = _parse_target_sunday(request.form.get("date"))
    ok, status = send_attendance_check_to_line_group(target_date)
    if ok:
        flash("LINEグループに出欠確認メッセージを送信しました。", "success")
    elif status == "not_configured":
        flash(
            "LINE通知の環境変数（LINE_CHANNEL_ACCESS_TOKEN / LINE_GROUP_ID）が未設定です。",
            "warning",
        )
    else:
        flash(f"LINE送信に失敗しました: {status}", "danger")

    return redirect(
        url_for("staff.staff_attendance", date=target_date.strftime("%Y-%m-%d"))
    )


@staff_bp.route("/attendance/share-assignments", methods=["POST"])
@login_required
def share_line_assignments():
    """現在の担当割当（欠席に伴う自動再割当含む）をLINEグループへ共有する"""
    from app.line_messaging import send_assignment_summary_to_line_group
    from app.staff.attendance_service import build_staff_attendance_and_assignments

    if current_user.role != "admin":
        flash("LINEグループへ共有する権限がありません。", "danger")
        return redirect(url_for("staff.student_assignments"))

    target_date = _parse_target_sunday(request.form.get("date"))
    data = build_staff_attendance_and_assignments(target_date)
    ok, status = send_assignment_summary_to_line_group(target_date, data)
    if ok:
        flash("担当割当一覧をLINEグループに共有しました。", "success")
    elif status == "not_configured":
        flash(
            "LINE通知の環境変数（LINE_CHANNEL_ACCESS_TOKEN / LINE_GROUP_ID）が未設定です。",
            "warning",
        )
    else:
        flash(f"LINE共有に失敗しました: {status}", "danger")

    return redirect(
        url_for("staff.student_assignments", date=target_date.strftime("%Y-%m-%d"))
    )


# ==========================================
# LINE 出欠投票（Web / LIFF フォーム作成・送信・集計）
# ==========================================
@staff_bp.route("/polls", methods=["GET", "POST"])
@login_required
def attendance_polls():
    """管理者向け: 1ヶ月分（または任意日程）のLINE出欠投票の作成・管理画面"""
    import secrets
    from app.models import AttendancePoll
    from app.line_messaging import (
        build_poll_public_url,
        is_line_configured,
        send_poll_to_line_group,
    )
    from app.staff.attendance_service import (
        build_poll_summary,
        get_sundays_in_month,
    )

    if current_user.role != "admin":
        flash("出欠投票を作成する権限がありません。", "danger")
        return redirect(url_for("staff.staff_attendance"))

    month_str = (
        request.form.get("month")
        or request.args.get("month")
        or datetime.now().strftime("%Y-%m")
    )
    try:
        year_val, month_val = map(int, month_str.split("-"))
    except Exception:
        now_d = datetime.now().date()
        year_val, month_val = now_d.year, now_d.month
        month_str = f"{year_val}-{month_val:02d}"

    month_sundays = get_sundays_in_month(year_val, month_val)

    if request.method == "POST":
        title = (request.form.get("title") or "").strip()
        if not title:
            title = f"{year_val}年{month_val}月 スタッフ出欠投票"
        description = (request.form.get("description") or "").strip() or None
        deadline = _parse_date_or_none(request.form.get("deadline"))

        selected_dates = set()
        for d_str in request.form.getlist("dates"):
            parsed = _parse_date_or_none(d_str.strip())
            if parsed:
                selected_dates.add(parsed)

        # 任意の追加日程（カンマ・改行区切り、または追加日付入力）
        for extra_str in request.form.getlist("extra_dates"):
            parsed = _parse_date_or_none(extra_str.strip())
            if parsed:
                selected_dates.add(parsed)

        # holidays.txt に記載されたお休み日を除外
        from app.holidays import get_holiday_dates

        holiday_dates = get_holiday_dates()
        excluded_holidays = sorted(d for d in selected_dates if d in holiday_dates)
        selected_dates = {d for d in selected_dates if d not in holiday_dates}

        if excluded_holidays:
            ex_labels = "・".join(f"{d.month}/{d.day}" for d in excluded_holidays)
            flash(
                f"お休み設定（holidays.txt）の日程（{ex_labels}）は投票対象から除外しました。",
                "info",
            )

        if not selected_dates:
            flash("対象日程を1日以上選択してください（お休み日以外）。", "danger")
            return redirect(url_for("staff.attendance_polls", month=month_str))

        sorted_dates_iso = [d.strftime("%Y-%m-%d") for d in sorted(selected_dates)]
        first_date = sorted(selected_dates)[0]

        poll = AttendancePoll(
            token=secrets.token_urlsafe(18),
            title=title,
            description=description,
            target_year=first_date.year,
            target_month=first_date.month,
            dates_json=json.dumps(sorted_dates_iso),
            deadline=deadline,
            is_closed=False,
            created_by=current_user.id,
        )
        db.session.add(poll)
        db.session.commit()

        send_now = request.form.get("send_to_line") == "1"
        if send_now:
            poll_url = build_poll_public_url(
                poll.token, fallback_base_url=request.url_root
            )
            ok, status = send_poll_to_line_group(poll, poll_url, is_reminder=False)
            if ok:
                poll.sent_to_line_at = datetime.utcnow()
                db.session.commit()
                flash(
                    f"投票「{poll.title}」を作成し、LINEグループへ送信しました。",
                    "success",
                )
            elif status == "not_configured":
                flash(
                    f"投票「{poll.title}」を作成しました（LINE通知の環境変数が未設定のため未送信）。",
                    "warning",
                )
            else:
                flash(
                    f"投票「{poll.title}」を作成しましたが、LINE送信に失敗しました: {status}",
                    "warning",
                )
        else:
            flash(f"投票「{poll.title}」を作成しました。", "success")

        return redirect(url_for("staff.attendance_polls", month=month_str))

    polls = AttendancePoll.query.order_by(AttendancePoll.created_at.desc()).all()
    poll_items = []
    for p in polls:
        summary = build_poll_summary(p)
        poll_items.append(
            {
                "poll": p,
                "dates": summary["dates"],
                "answered_count": summary["answered_staff_count"],
                "total_staff": summary["total_staff"],
                "public_url": build_poll_public_url(
                    p.token, fallback_base_url=request.url_root
                ),
            }
        )

    # 前月・翌月
    prev_month = (
        f"{year_val - 1}-12" if month_val == 1 else f"{year_val}-{month_val - 1:02d}"
    )
    next_month = (
        f"{year_val + 1}-01" if month_val == 12 else f"{year_val}-{month_val + 1:02d}"
    )

    from app.holidays import get_holidays_in_month

    return render_template(
        "staff/polls.html",
        current_month=month_str,
        prev_month=prev_month,
        next_month=next_month,
        year=year_val,
        month=month_val,
        month_sundays=month_sundays,
        month_holidays=get_holidays_in_month(year_val, month_val),
        default_title=f"{year_val}年{month_val}月 スタッフ出欠投票",
        poll_items=poll_items,
        line_configured=is_line_configured(),
        liff_configured=bool((os.environ.get("LINE_LIFF_ID") or "").strip()),
    )


@staff_bp.route("/polls/<int:poll_id>/send-line", methods=["POST"])
@login_required
def send_attendance_poll_to_line(poll_id):
    """作成済みの出欠投票をLINEグループへ送信（またはリマインド再送）する"""
    from app.models import AttendancePoll
    from app.line_messaging import build_poll_public_url, send_poll_to_line_group

    if current_user.role != "admin":
        flash("LINEグループへ送信する権限がありません。", "danger")
        return redirect(url_for("staff.staff_attendance"))

    poll = AttendancePoll.query.get_or_404(poll_id)
    is_reminder = bool(poll.sent_to_line_at)
    poll_url = build_poll_public_url(poll.token, fallback_base_url=request.url_root)
    ok, status = send_poll_to_line_group(poll, poll_url, is_reminder=is_reminder)

    if ok:
        poll.sent_to_line_at = datetime.utcnow()
        db.session.commit()
        label = "リマインド送信" if is_reminder else "送信"
        flash(f"「{poll.title}」をLINEグループへ{label}しました。", "success")
    elif status == "not_configured":
        flash(
            "LINE通知の環境変数（LINE_CHANNEL_ACCESS_TOKEN / LINE_GROUP_ID）が未設定です。",
            "warning",
        )
    else:
        flash(f"LINE送信に失敗しました: {status}", "danger")

    return redirect(
        url_for(
            "staff.attendance_polls",
            month=f"{poll.target_year}-{poll.target_month:02d}",
        )
    )


@staff_bp.route("/polls/<int:poll_id>/toggle-close", methods=["POST"])
@login_required
def toggle_attendance_poll_close(poll_id):
    """出欠投票の締切 / 再開を切り替える"""
    from app.models import AttendancePoll

    if current_user.role != "admin":
        flash("投票を変更する権限がありません。", "danger")
        return redirect(url_for("staff.staff_attendance"))

    poll = AttendancePoll.query.get_or_404(poll_id)
    poll.is_closed = not poll.is_closed
    db.session.commit()
    state_label = "締切" if poll.is_closed else "受付再開"
    flash(f"「{poll.title}」を{state_label}にしました。", "info")
    return redirect(
        url_for(
            "staff.attendance_polls",
            month=f"{poll.target_year}-{poll.target_month:02d}",
        )
    )


@staff_bp.route("/polls/<int:poll_id>/delete", methods=["POST"])
@login_required
def delete_attendance_poll(poll_id):
    """出欠投票を削除する（登録済みの出欠データは保持）"""
    from app.models import AttendancePoll

    if current_user.role != "admin":
        flash("投票を削除する権限がありません。", "danger")
        return redirect(url_for("staff.staff_attendance"))

    poll = AttendancePoll.query.get_or_404(poll_id)
    month_str = f"{poll.target_year}-{poll.target_month:02d}"
    title = poll.title
    db.session.delete(poll)
    db.session.commit()
    flash(f"投票「{title}」を削除しました（反映済みの出欠表データは保持されています）。", "info")
    return redirect(url_for("staff.attendance_polls", month=month_str))


@staff_bp.route("/polls/liff", methods=["GET"])
def liff_attendance_poll_entry():
    """LIFF エントリーポイント: poll パラメータまたは最新受付中の投票へリダイレクトする"""
    from urllib.parse import parse_qs
    from app.models import AttendancePoll

    token = (request.args.get("poll") or "").strip()
    if not token:
        liff_state = (request.args.get("liff.state") or "").strip()
        if liff_state:
            qs = parse_qs(liff_state.lstrip("?/"))
            token = (qs.get("poll") or [""])[0].strip()

    if token:
        return redirect(url_for("staff.vote_attendance_poll", token=token))

    latest_open = (
        AttendancePoll.query.filter_by(is_closed=False)
        .order_by(AttendancePoll.created_at.desc())
        .first()
    )
    if latest_open:
        return redirect(url_for("staff.vote_attendance_poll", token=latest_open.token))

    flash("現在受付中の出欠投票はありません。", "info")
    return redirect(url_for("auth.login"))


@staff_bp.route("/polls/<token>", methods=["GET", "POST"])
@limiter.limit("20 per minute", methods=["POST"])
def vote_attendance_poll(token):
    """スタッフ・管理者向け: LINEから開く出欠投票回答＆リアルタイム集計ページ"""
    from app.models import AttendancePoll
    from app.staff.attendance_service import build_poll_summary, save_poll_vote

    poll = AttendancePoll.query.filter_by(token=token).first_or_404()

    if request.method == "POST":
        if poll.is_closed:
            flash("この投票は締め切られています。", "warning")
            return redirect(url_for("staff.vote_attendance_poll", token=token))

        staff_id = request.form.get("staff_id", type=int)
        line_user_id = (request.form.get("line_user_id") or "").strip() or None

        if not staff_id:
            flash("お名前（スタッフ名）を選択してください。", "danger")
            return redirect(url_for("staff.vote_attendance_poll", token=token))

        responses_by_iso = {}
        for d in poll.get_dates():
            iso = d.strftime("%Y-%m-%d")
            val = request.form.get(f"status_{iso}", "").strip()
            if val in ("present", "absent", "unknown"):
                responses_by_iso[iso] = val

        updated = save_poll_vote(
            poll=poll,
            staff_id=staff_id,
            responses_by_iso=responses_by_iso,
            line_user_id=line_user_id,
        )
        if updated > 0:
            flash("出欠の回答を保存しました。ご協力ありがとうございます！", "success")
        else:
            flash("回答の保存に失敗しました。スタッフ選択を確認してください。", "danger")

        return redirect(
            url_for("staff.vote_attendance_poll", token=token, staff_id=staff_id, saved=1)
        )

    summary = build_poll_summary(poll)
    valid_staff_ids = {row["staff_id"] for row in summary["staff_rows"]}

    preselected_staff_id = request.args.get("staff_id", type=int)
    if preselected_staff_id not in valid_staff_ids:
        preselected_staff_id = None
    if (
        preselected_staff_id is None
        and current_user.is_authenticated
        and current_user.id in valid_staff_ids
    ):
        preselected_staff_id = current_user.id

    liff_id = (os.environ.get("LINE_LIFF_ID") or "").strip()

    return render_template(
        "staff/poll_vote.html",
        poll=poll,
        summary=summary,
        preselected_staff_id=preselected_staff_id,
        saved=request.args.get("saved") == "1",
        liff_id=liff_id,
        is_admin=current_user.is_authenticated and current_user.role == "admin",
        poll_month=f"{poll.target_year}-{poll.target_month:02d}",
    )


@staff_bp.route("/polls/<token>/resolve-liff", methods=["POST"])
@limiter.limit("30 per minute", methods=["POST"])
def resolve_liff_staff(token):
    """LIFF SDKで取得した LINE userId / displayName からスタッフを自動特定するAPI"""
    from flask import jsonify
    from app.models import AttendancePoll
    from app.staff.attendance_service import (
        find_staff_by_line_identity,
        get_staff_display_name,
    )

    AttendancePoll.query.filter_by(token=token).first_or_404()
    data = request.get_json(silent=True) or {}
    line_user_id = (data.get("line_user_id") or "").strip() or None
    display_name = (data.get("display_name") or "").strip() or None

    user = find_staff_by_line_identity(
        line_user_id=line_user_id, display_name=display_name
    )
    if not user:
        return jsonify({"matched": False}), 200

    return (
        jsonify(
            {
                "matched": True,
                "staff_id": user.id,
                "staff_name": get_staff_display_name(user, surname_only=False),
            }
        ),
        200,
    )
