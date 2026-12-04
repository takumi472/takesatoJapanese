import os
import re
import unicodedata
from datetime import datetime

from flask import (
    Blueprint,
    render_template,
    request,
    redirect,
    url_for,
    flash,
    current_app,
)
from flask_login import current_user, login_required
import cloudinary
import cloudinary.uploader

from app import db
from app.models import Meeting, Attachment
from app.line_messaging import announce_new_meeting, is_line_configured
from werkzeug.exceptions import RequestEntityTooLarge

# ブループリントの定義
meeting_bp = Blueprint("meeting", __name__, url_prefix="/meeting")

PDF_EXTENSION = ".pdf"
MAX_FILENAME_LENGTH = 255

# Get folder prefix from environment to support multiple sites easily
# Example: 'takesato' or 'school_b'
FOLDER_PREFIX = os.environ.get("CLOUDINARY_FOLDER_PREFIX", "general")


def _sanitize_display_filename(raw_filename: str) -> str:
    """
    日本語を含む元のファイル名を保持しつつ、パストラバーサルや制御文字を除去する。
    macOSのNFD（濁点分離）もNFCに正規化する。
    """
    # Windows/POSIX両方のパス区切りを除去してファイル名部分のみ取得
    name = raw_filename.replace("\\", "/").split("/")[-1]
    # Unicode正規化 (NFC) ＆ 制御文字除去
    name = unicodedata.normalize("NFC", name)
    name = re.sub(r"[\x00-\x1f\x7f]", "", name).strip()

    if not name or name in (".", ".."):
        return f"document_{datetime.now().strftime('%Y%m%d%H%M%S')}.pdf"

    if len(name) > MAX_FILENAME_LENGTH:
        root, ext = os.path.splitext(name)
        name = root[: MAX_FILENAME_LENGTH - len(ext)] + ext

    return name


@meeting_bp.route("/")
@login_required
def meeting_list():
    """List all meetings ordered by date."""
    meetings = Meeting.query.order_by(Meeting.date.desc()).all()
    return render_template("meeting/list.html", meetings=meetings)


@meeting_bp.route("/create", methods=["GET", "POST"])
@login_required
def create_meeting():
    """Handle the creation of a new meeting record."""
    if request.method == "POST":
        try:
            # 日付文字列をパースして Date オブジェクトに変換
            date_str = request.form.get("date")
            meeting_date = (
                datetime.strptime(date_str, "%Y-%m-%d").date()
                if date_str
                else datetime.now().date()
            )

            new_m = Meeting(
                title=request.form["title"],
                date=meeting_date,
                content=request.form["content"],
                created_by=current_user.id,
            )
            # まず親レコード（Meeting）をセッションに追加して追跡対象にする
            db.session.add(new_m)

            files = request.files.getlist("pdf_files")
            for file in files:
                if (
                    file
                    and file.filename
                    and file.filename.lower().endswith(PDF_EXTENSION)
                ):
                    # 日本語を含む元のファイル名を維持しつつ安全にサニタイズ
                    original_name = _sanitize_display_filename(file.filename)

                    # Cloudinaryにファイルをアップロード
                    # folderパラメータでCloudinary上のフォルダを指定できます
                    # サイトごとのプレフィックスを使用して整理
                    upload_result = cloudinary.uploader.upload(
                        file,
                        folder=f"{FOLDER_PREFIX}/meeting_attachments",
                        resource_type="auto",
                    )
                    save_name = upload_result["secure_url"]  # CloudinaryのURLを保存

                    # 添付ファイル情報をDBに追加
                    new_attach = Attachment(
                        filename=save_name, original_name=original_name, meeting=new_m
                    )
                    db.session.add(new_attach)

            # 1回のみのコミットで全ての関連レコードをアトミックに保存
            db.session.commit()

            # LINEグループへの通知処理（チェックボックスがON、または未指定時デフォルトON）
            notify_line_present = request.form.get("notify_line_present") == "1"
            should_notify = (
                request.form.get("notify_line") == "1"
                if notify_line_present
                else True
            )

            if should_notify:
                base_url = os.environ.get("APP_BASE_URL", "").rstrip("/")
                if base_url:
                    detail_url = (
                        f"{base_url}{url_for('meeting.detail_meeting', id=new_m.id)}"
                    )
                else:
                    detail_url = url_for(
                        "meeting.detail_meeting", id=new_m.id, _external=True
                    )

                ok, status = announce_new_meeting(
                    meeting=new_m,
                    detail_url=detail_url,
                    created_by_name=getattr(current_user, "name", None),
                )
                if ok:
                    flash("会議記録を登録し、LINEグループに通知しました。", "success")
                elif status == "not_configured":
                    flash("会議記録を登録しました。", "success")
                else:
                    flash("会議記録を登録しました。", "success")
                    flash(
                        "LINEグループへの通知に失敗しました。設定を確認してください。",
                        "warning",
                    )
            else:
                flash("会議記録を登録しました。", "success")

            return redirect(url_for("meeting.meeting_list"))
        except RequestEntityTooLarge:
            db.session.rollback()
            max_mb = current_app.config.get("MAX_CONTENT_LENGTH", 50 * 1024 * 1024) // (
                1024 * 1024
            )
            current_app.logger.warning(
                f"Meeting creation rejected: upload exceeded {max_mb}MB limit"
            )
            flash(
                f"添付ファイルの合計サイズが大きすぎます（上限: {max_mb}MB）。ファイルサイズを小さくして再度お試しください。",
                "danger",
            )
        except Exception as e:
            db.session.rollback()
            current_app.logger.error(f"Error creating meeting: {e}", exc_info=True)
            flash(f"登録中にエラーが発生しました: {str(e)}", "danger")

    return render_template(
        "meeting/form.html",
        line_configured=is_line_configured(),
    )


@meeting_bp.route("/<int:id>")
@login_required
def detail_meeting(id):
    """Show meeting details."""
    meeting = Meeting.query.get_or_404(id)
    return render_template("meeting/detail.html", meeting=meeting)


@meeting_bp.route("/<int:id>/edit", methods=["GET", "POST"])
@login_required
def edit_meeting(id):
    """Edit an existing meeting record."""
    # Consider using a decorator for role-based access control if this check becomes common
    if current_user.role != "admin":
        flash("編集権限がありません。", "danger")
        return redirect(url_for("meeting.detail_meeting", id=id))

    meeting = Meeting.query.get_or_404(id)
    if request.method == "POST":
        try:
            date_str = request.form.get("date")
            if date_str:
                meeting.date = datetime.strptime(date_str, "%Y-%m-%d").date()
            meeting.title = request.form["title"]
            meeting.content = request.form["content"]

            # 既存の添付ファイルの削除処理
            delete_ids = request.form.getlist("delete_attachments")
            for aid in delete_ids:
                attachment = Attachment.query.get(int(aid))
                if attachment and attachment.meeting_id == meeting.id:
                    # Cloudinaryからファイルを削除
                    try:
                        # URLからpublic_idを抽出 (例: .../takesato_meeting_attachments/xxxx.pdf)
                        filename_with_ext = attachment.filename.split("/")[-1]
                        public_id_no_ext = os.path.splitext(filename_with_ext)[0]
                        full_public_id = (
                            f"{FOLDER_PREFIX}/meeting_attachments/{public_id_no_ext}"
                        )
                        # PDFなどのリソースは通常 'image' として扱われます
                        cloudinary.uploader.destroy(full_public_id)
                    except Exception as ce:
                        current_app.logger.warning(
                            f"Cloudinary deletion failed for {attachment.filename}: {ce}"
                        )

                    db.session.delete(attachment)

            # 編集時も新規添付ファイルがあればCloudinaryにアップロード
            files = request.files.getlist("pdf_files")
            for file in files:
                if (
                    file
                    and file.filename
                    and file.filename.lower().endswith(PDF_EXTENSION)
                ):
                    # 日本語を含む元のファイル名を維持しつつ安全にサニタイズ
                    original_name = _sanitize_display_filename(file.filename)
                    upload_result = cloudinary.uploader.upload(
                        file,
                        folder=f"{FOLDER_PREFIX}/meeting_attachments",
                        resource_type="auto",
                    )
                    save_name = upload_result["secure_url"]
                    new_attach = Attachment(
                        filename=save_name, original_name=original_name, meeting=meeting
                    )
                    db.session.add(new_attach)

            db.session.commit()
            flash("会議記録を更新しました。", "success")
            return redirect(url_for("meeting.detail_meeting", id=id))
        except RequestEntityTooLarge:
            db.session.rollback()
            max_mb = current_app.config.get("MAX_CONTENT_LENGTH", 50 * 1024 * 1024) // (
                1024 * 1024
            )
            current_app.logger.warning(
                f"Meeting update {id} rejected: upload exceeded {max_mb}MB limit"
            )
            flash(
                f"添付ファイルの合計サイズが大きすぎます（上限: {max_mb}MB）。ファイルサイズを小さくして再度お試しください。",
                "danger",
            )
        except Exception as e:
            db.session.rollback()
            current_app.logger.error(f"Error updating meeting {id}: {e}", exc_info=True)
            flash(f"更新中にエラーが発生しました: {str(e)}", "danger")

    return render_template("meeting/form.html", meeting=meeting)
