from urllib.parse import urlparse
from flask import request, abort, current_app, session
import hmac
import secrets


def get_csrf_token():
    """セッション固有の暗号学的に安全なCSRFトークンを取得・生成"""
    if "_csrf_token" not in session:
        session["_csrf_token"] = secrets.token_hex(32)
    return session["_csrf_token"]


def _has_valid_csrf_token() -> bool:
    """フォームまたは X-CSRF-Token ヘッダーのトークンがセッションと一致するか検証"""
    expected = session.get("_csrf_token")
    if not expected:
        return False
    provided = (
        request.headers.get("X-CSRF-Token")
        or request.form.get("csrf_token")
        or ""
    ).strip()
    if not provided:
        return False
    return hmac.compare_digest(expected, provided)


def init_csrf_protection(app):
    """
    堅牢な多層CSRF保護をアプリケーションに設定:
    1. Origin / Referer ヘッダーの Same-Origin 検証（全POST/PUT/PATCH/DELETEに対する防御）
    2. Origin・Referer の両方が欠落している場合は CSRFトークン検証を必須化（素通り防止）
    3. Jinja2テンプレート用 csrf_token() の提供
    """
    app.jinja_env.globals["csrf_token"] = get_csrf_token

    @app.before_request
    def verify_same_origin_csrf():
        # 安全なHTTP読み取りメソッドは検証をスキップ
        if request.method in ("GET", "HEAD", "OPTIONS", "TRACE"):
            return None

        # LINEログイン等の外部OAuthコールバック・Webhook・定期実行Cron・特定除外パス
        exempt_prefixes = [
            "/login/line/callback",
            "/line/webhook",
            "/line/cron/",
        ]
        for prefix in exempt_prefixes:
            if request.path.startswith(prefix):
                return None

        # 1. Origin ヘッダーの検証（モダンブラウザがPOST送信時に必ず付与）
        origin = request.headers.get("Origin")
        if origin:
            origin_host = urlparse(origin).netloc
            if origin_host and origin_host != request.host:
                current_app.logger.warning(
                    f"CSRF Blocked: Origin mismatch. Origin: {origin_host}, Host: {request.host}, Path: {request.path}"
                )
                abort(403, description="クロスサイトリクエストが検出されたため拒否されました (CSRF Protection)。")
            return None

        # 2. Referer ヘッダーの検証（Originが無い場合のフォールバック）
        referer = request.headers.get("Referer")
        if referer:
            referer_host = urlparse(referer).netloc
            if referer_host and referer_host != request.host:
                current_app.logger.warning(
                    f"CSRF Blocked: Referer mismatch. Referer: {referer_host}, Host: {request.host}, Path: {request.path}"
                )
                abort(403, description="クロスサイトリクエストが検出されたため拒否されました (CSRF Protection)。")
            return None

        # 3. Origin / Referer の両方が欠落している場合:
        #    有効な CSRF トークンがある場合のみ許可し、それ以外は拒否（素通り防止）
        if _has_valid_csrf_token():
            return None

        # テスト環境（app.config["TESTING"]=True）かつ明示的にCSRF強制テストでない場合は互換維持
        if current_app.config.get("TESTING") and not current_app.config.get("ENFORCE_CSRF_IN_TESTS"):
            return None

        current_app.logger.warning(
            f"CSRF Blocked: Missing Origin, Referer, and valid CSRF token. Path: {request.path}"
        )
        abort(403, description="リクエスト元の検証に失敗しました (CSRF Protection)。")
