import os
import json
from functools import lru_cache
from datetime import datetime
from flask import Blueprint, render_template, request, redirect, url_for, flash, current_app
from flask_login import current_user, login_required
from app.models import db, User, Staff
from app.crypto import decrypt_value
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
    # 管理者権限チェック（必要であれば）
    # if current_user.role != 'admin':
    #     flash('スタッフを登録する権限がありません。', 'danger')
    #     return redirect(url_for('staff.staff_list')) # または適切なリダイレクト先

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
            target_date = month_sundays_tmp[0]
        except Exception:
            target_date = _parse_target_sunday(None)
    else:
        target_date = _parse_target_sunday(date_str)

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
    from datetime import timedelta
    from app.line_messaging import is_line_configured
    from app.staff.attendance_service import build_staff_attendance_and_assignments

    target_date = _parse_target_sunday(request.args.get("date"))
    data = build_staff_attendance_and_assignments(target_date)

    prev_sunday = target_date - timedelta(days=7)
    next_sunday = target_date + timedelta(days=7)

    return render_template(
        "staff/assignments.html",
        target_date=target_date,
        prev_sunday=prev_sunday,
        next_sunday=next_sunday,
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
