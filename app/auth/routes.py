import hmac
import os
import secrets
from flask import (
    Blueprint,
    render_template,
    request,
    redirect,
    url_for,
    flash,
    current_app,
    session,
)
import requests
from flask_login import login_user, logout_user, login_required, current_user
from sqlalchemy import func
from urllib.parse import urlparse
from datetime import datetime, timedelta
from app import db
from app.limiter import limiter
from app.models import User, Student, Staff, Meeting, LearningRecord, TextbookOrder
from authlib.integrations.flask_client import OAuth

auth_bp = Blueprint("auth", __name__)
oauth = OAuth()

# LINEの設定（エラーを回避するため、エンドポイントを明示的に指定）

# LINEの設定
line = oauth.register(
    name="line",
    client_id=os.environ.get("LINE_CLIENT_ID"),
    client_secret=os.environ.get("LINE_CLIENT_SECRET"),
    server_metadata_url="https://access.line.me/.well-known/openid-configuration",
    client_kwargs={
        "scope": "openid profile email",
        "token_endpoint_auth_method": "client_secret_post",
    },
)


def get_weekly_stats(start_date):
    """Helper to fetch weekly unique counts for students and staff."""
    # Note: date_trunc is PostgreSQL specific.
    student_query = (
        db.session.query(
            func.date_trunc("week", LearningRecord.lesson_date).label("week"),
            func.count(LearningRecord.student_id.distinct()).label("count"),
        )
        .filter(LearningRecord.lesson_date >= start_date)
        .group_by("week")
    )

    staff_query = (
        db.session.query(
            func.date_trunc("week", LearningRecord.lesson_date).label("week"),
            func.count(LearningRecord.staff_id.distinct()).label("count"),
        )
        .filter(LearningRecord.lesson_date >= start_date)
        .group_by("week")
    )

    return student_query.all(), staff_query.all()


@auth_bp.record_once
def on_load(state):
    oauth.init_app(state.app)


def load_news():
    """app/common/news.txt からお知らせを上から順番に読み込む"""
    news_path = os.path.join(current_app.root_path, "common", "news.txt")
    news_list = []
    if not os.path.exists(news_path):
        return news_list

    with open(news_path, "r", encoding="utf-8") as f:
        for raw_line in f:
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            parts = [p.strip() for p in line.split("|", 3)]
            image_url = ""
            if len(parts) == 4:
                date_str, badge, text, image_url = parts
            elif len(parts) == 3:
                date_str, badge, text = parts
            elif len(parts) == 2:
                date_str, text = parts
                badge = "お知らせ"
            else:
                date_str = ""
                badge = "お知らせ"
                text = parts[0]

            news_list.append(
                {
                    "date": date_str,
                    "badge": badge,
                    "text": text,
                    "image": image_url,
                }
            )
    return news_list


@auth_bp.route("/")
@auth_bp.route("/index")
def serve_index():
    return render_template("site/index.html", news_list=load_news())


@auth_bp.route("/about")
def serve_about():
    return render_template("site/about.html")


@auth_bp.route("/schedule")
def serve_schedule():
    return render_template("site/schedule.html")


@auth_bp.route("/volunteer")
def serve_volunteer():
    return render_template("site/volunteer.html")


@auth_bp.route("/students")
def serve_students():
    return render_template("site/students.html")


@auth_bp.route("/events")
def serve_events():
    return render_template("site/events.html")


@auth_bp.route("/services")
def serve_services():
    return render_template("site/services.html")


@auth_bp.route("/contact")
def serve_contact():
    return render_template("site/contact.html")


@auth_bp.route("/login", methods=["GET", "POST"])
@limiter.limit("5 per minute", methods=["POST"])
def login():
    # 既にログイン済みの場合は、ダッシュボードへリダイレクト
    if current_user.is_authenticated:
        return redirect(url_for("auth.dashboard"))

    if request.method == "POST":
        username = request.form.get("username")
        password = request.form.get("password")

        # ユーザーの取得（論理削除済みアカウントはログイン不可）
        user = User.query.filter_by(username=username, is_deleted=False).first()

        # ユーザーが存在し、パスワードが一致するか確認
        if user and user.check_password(password):
            login_user(user, remember=True)  # セッション開始

            # 安全なリダイレクト先の確認（オープンリダイレクト防止）
            next_page = request.args.get("next")
            if (
                not next_page
                or not next_page.startswith("/")
                or next_page.startswith("//")
                or "\\" in next_page
                or urlparse(next_page).netloc != ""
            ):
                next_page = url_for("auth.dashboard")
            return redirect(next_page)
        else:
            flash("ユーザー名またはパスワードが正しくありません。", "danger")

    return render_template("auth/login.html")


@auth_bp.route("/login/line")
def login_line():
    """LINEの認証画面へリダイレクト（OAuth CSRF防止用のstateを生成・保持）"""
    oauth_state = secrets.token_urlsafe(32)
    session["line_oauth_state"] = oauth_state
    redirect_uri = url_for("auth.line_callback", _external=True)
    return line.authorize_redirect(redirect_uri, state=oauth_state)


@auth_bp.route("/login/line/callback")
def line_callback():
    """LINEから戻ってきた後の処理"""
    current_app.logger.info("=== LINE Login Callback Started ===")

    # 1. URLパラメータから 'code' と 'state' を取得し、OAuth CSRF state を厳密検証
    code = request.args.get("code")
    state = request.args.get("state")
    error = request.args.get("error")
    expected_state = session.pop("line_oauth_state", None)

    if error:
        current_app.logger.error(f"LINE Login Error Parameter from URL: {error}")
        flash(f"LINEログインに失敗しました。 {error}", "danger")
        return redirect(url_for("auth.login"))

    if not expected_state or not state or not hmac.compare_digest(expected_state, state):
        current_app.logger.warning(
            "LINE Login REJECTED: OAuth state mismatch or missing."
        )
        flash("認証セッションが無効または期限切れです。もう一度ログインしてください。", "danger")
        return redirect(url_for("auth.login"))

    if not code:
        current_app.logger.error(
            "LINE Login Error: Missing 'code' parameter in redirect URI."
        )
        flash("認証コードが取得できませんでした。", "danger")
        return redirect(url_for("auth.login"))

    userinfo = None
    try:
        # 2. LINEのトークンエンドポイントへ直接POSTリクエストを送る（タイムアウト設定あり）
        token_url = "https://api.line.me/oauth2/v2.1/token"
        redirect_uri = url_for("auth.line_callback", _external=True)

        headers = {"Content-Type": "application/x-www-form-urlencoded"}
        data = {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": redirect_uri,
            "client_id": os.environ.get("LINE_CLIENT_ID"),
            "client_secret": os.environ.get("LINE_CLIENT_SECRET"),
        }

        token_response = requests.post(token_url, headers=headers, data=data, timeout=10)
        current_app.logger.info(
            f"Token API Response Status Code: {token_response.status_code}"
        )

        if token_response.status_code != 200:
            raise Exception(f"トークン交換に失敗しました (HTTP {token_response.status_code})")

        token_data = token_response.json()
        id_token = token_data.get("id_token")

        if not id_token:
            raise Exception("応答にIDトークンが含まれていません。")

        # 3. LINEの公式検証エンドポイントを使って安全にユーザーデータをデコード
        verify_url = "https://api.line.me/oauth2/v2.1/verify"
        verify_data = {
            "id_token": id_token,
            "client_id": os.environ.get("LINE_CLIENT_ID"),
        }

        verify_response = requests.post(verify_url, data=verify_data, timeout=10)
        current_app.logger.info(
            f"Verification API Response Status Code: {verify_response.status_code}"
        )

        if verify_response.status_code != 200:
            raise Exception(
                f"LINEサーバーによるトークン検証エラー (HTTP {verify_response.status_code})"
            )

        userinfo = verify_response.json()
        current_app.logger.info("LINE id_token verification successful.")

    except Exception as e:
        current_app.logger.error(f"LINE Login Exception during token flow: {str(e)}")
        flash("LINE認証処理中にエラーが発生しました。もう一度お試しください。", "danger")
        return redirect(url_for("auth.login"))

    # 4. ユーザー識別子 (sub) のチェック（ログへ個人プロファイル全文は出力しない）
    line_id = userinfo.get("sub")
    line_name = userinfo.get("name")

    if not line_id and not line_name:
        current_app.logger.error(
            "LINE Login Error: Both 'sub' and 'name' fields missing from verified userinfo response."
        )
        flash("LINEからユーザー識別情報を取得できませんでした。", "danger")
        return redirect(url_for("auth.login"))

    # 5. データベース照合処理（論理削除済みアカウントは除外）
    # 優先度1: 永続的かつ一意な sub (line_id) で検索
    user = None
    if line_id:
        user = User.query.filter_by(line_user_id=line_id, is_deleted=False).first()

    # 優先度2: 登録時に表示名(line_name)が手動入力されたレガシーユーザーの後方互換検索
    if not user and line_name:
        user = User.query.filter_by(line_user_id=line_name, is_deleted=False).first()
        # 初回ログイン時に安全な不変ID (line_id) へ自動アップグレード
        if user and line_id:
            try:
                user.line_user_id = line_id
                db.session.commit()
                current_app.logger.info(
                    f"Successfully upgraded user {user.username} line_user_id to immutable sub: {line_id}"
                )
            except Exception as commit_err:
                db.session.rollback()
                current_app.logger.warning(
                    f"Failed to auto-upgrade line_user_id: {commit_err}"
                )

    if user:
        current_app.logger.info(
            f"Match found in DB. Local User ID: {user.id}, Username: {user.username}"
        )
        login_user(user, remember=True)

        display_name = getattr(user, "name", None) or getattr(
            user, "username", "ユーザー"
        )
        flash(f"{display_name} としてログインしました（LINE連携）", "success")

        current_app.logger.info(
            f"User {user.username} successfully authenticated via LINE. Redirecting to dashboard."
        )
        return redirect(url_for("auth.dashboard"))
    else:
        current_app.annotate_logging = True  # Optional indicator
        current_app.logger.warning(
            "LINE Login Warning: No active DB user matched the verified LINE account."
        )
        flash(
            "このLINEアカウントはシステムに登録されていません。管理者にお問い合わせください。",
            "warning",
        )
        return redirect(url_for("auth.login"))


@auth_bp.route("/dashboard")
@login_required
def dashboard():
    # Summary counts
    stats = {
        "student_count": Student.query.count(),
        "staff_count": Staff.query.count(),
        "meeting_count": Meeting.query.count(),
        "textbook_order_count": TextbookOrder.query.count(),
        "learning_record_count": LearningRecord.query.count(),
    }

    latest_meetings = Meeting.query.order_by(Meeting.date.desc()).limit(3).all()
    start_date = datetime.now() - timedelta(weeks=8)

    # Fetch statistics using the helper
    student_data, staff_data = get_weekly_stats(start_date)

    # Consolidate weeks and map data
    all_weeks = sorted({r.week for r in student_data} | {r.week for r in staff_data})
    labels = [(w + timedelta(days=6)).strftime("%Y年%m月%d日") for w in all_weeks]
    student_map = {r.week: r.count for r in student_data}
    staff_map = {r.week: r.count for r in staff_data}

    # --- パフォーマンス改善: DB側で集計 ---
    # 以前の実装: students = Student.query.all() で全件取得してからPythonでループ処理
    # 改善後: DBのgroup_byとcountを使い、必要な集計結果のみを取得
    def get_counts(column):
        """指定されたカラムの非NULL値の数をグループ化して取得するヘルパー関数"""
        return (
            db.session.query(column, func.count(column))
            .filter(column.isnot(None))
            .group_by(column)
            .all()
        )

    # 属性データの集計
    how_knew_counts = dict(get_counts(Student.how_knew_class))
    jlpt_counts = dict(get_counts(Student.jlpt_level))
    country_counts = dict(get_counts(Student.country_of_origin))

    # 居住地はNULLの場合 '不明' として扱いたいので、個別に処理
    area_results = (
        db.session.query(
            func.coalesce(Student.residential_area, "不明"),
            func.count(Student.id),
        )
        .group_by(func.coalesce(Student.residential_area, "不明"))
        .all()
    )
    area_counts = dict(area_results)

    return render_template(
        "dashboard.html",
        **stats,
        latest_meetings=latest_meetings,
        labels=labels,
        student_counts=[student_map.get(w, 0) for w in all_weeks],
        staff_counts=[staff_map.get(w, 0) for w in all_weeks],
        # --- 新規追加するグラフ用変数 ---
        how_knew_labels=list(how_knew_counts.keys()),
        how_knew_data=list(how_knew_counts.values()),
        jlpt_labels=list(jlpt_counts.keys()),
        jlpt_data=list(jlpt_counts.values()),
        area_labels=list(area_counts.keys()),
        area_data=list(area_counts.values()),
        country_labels=list(country_counts.keys()),
        country_data=list(country_counts.values()),
    )


@auth_bp.route("/manual")
@login_required
def manual():
    """Display the application manual page."""
    return render_template("manual.html")


@auth_bp.route("/logout")
@login_required
def logout():
    logout_user()  # セッション破棄
    flash("ログアウトしました。", "info")
    return redirect(url_for("auth.login"))


@auth_bp.route("/forgot-password", methods=["GET", "POST"])
@limiter.limit("5 per minute", methods=["POST"])
def forgot_password():
    is_admin = current_user.is_authenticated and current_user.role in ["admin", "管理者"]

    if request.method == "POST":
        # 管理者のみ操作可能
        if not is_admin:
            flash("パスワードのリセットは管理者のみ実行できます。管理者としてログインしてください。", "danger")
            return redirect(url_for("auth.login"))

        username = (request.form.get("username") or "").strip()
        new_password = (request.form.get("new_password") or "").strip()

        if not username or not new_password:
            flash("ユーザー名と新しいパスワードの両方を入力してください。", "warning")
            return redirect(url_for("auth.forgot_password"))

        if len(new_password) < 6:
            flash("パスワードは6文字以上で入力してください。", "warning")
            return redirect(url_for("auth.forgot_password"))

        user = User.query.filter_by(username=username).first()

        if not user:
            flash("入力されたユーザー名は登録されていません。", "warning")
            return redirect(url_for("auth.forgot_password"))

        try:
            user.set_password(new_password)
            db.session.commit()
            flash(f"{user.name}さんのパスワードを正常にリセットしました。", "success")
            return redirect(url_for("auth.dashboard" if is_admin else "auth.login"))
        except Exception as e:
            db.session.rollback()
            current_app.logger.error(f"Error resetting password for {username}: {e}")
            flash("パスワードのリセット中にエラーが発生しました。", "danger")

    return render_template("auth/forgot_password.html", is_admin=is_admin)
