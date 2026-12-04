import os
import threading
import time
from app import create_app, db
from app.models import User

# 環境変数 'FLASK_ENV' から設定を読み込む（デフォルトは 'development'）
env = os.environ.get("FLASK_ENV", "development")
app = create_app(env)


def _start_local_line_sync_worker(flask_app, interval_minutes: int):
    """ローカル開発時のみ、指定間隔でLINE出欠の未同期ログを定期Syncするバックグラウンドスレッド。"""
    if interval_minutes <= 0:
        return

    def _loop():
        from app.staff.attendance_service import sync_unmatched_line_attendance

        while True:
            time.sleep(interval_minutes * 60)
            try:
                with flask_app.app_context():
                    res = sync_unmatched_line_attendance()
                    flask_app.logger.info(
                        f"[Local Cron] LINE attendance sync completed: {res}"
                    )
            except Exception as e:
                flask_app.logger.warning(f"[Local Cron] LINE sync error: {e}")

    t = threading.Thread(target=_loop, daemon=True, name="local-line-sync")
    t.start()
    flask_app.logger.info(
        f"[Local Cron] Started LINE attendance auto-sync every {interval_minutes} min."
    )


if __name__ == "__main__":
    # 開発環境の場合はデバッグモードを有効にし、ホットリロード（自動再起動）を有効化
    is_debug = env == "development"

    if is_debug:
        # ローカル環境（HTTP）でのOAuth認証を許可する設定
        os.environ["OAUTHLIB_INSECURE_TRANSPORT"] = "1"

    with app.app_context():
        db.create_all()  # テーブルがなければ作成

        # テスト用アドミンユーザーがいなければ作成
        if not User.query.filter_by(username="admin@example.com").first():
            admin = User(username="admin@example.com", role="admin", name="管理者 太郎")
            admin.set_password("password123")  # パスワードをハッシュ化
            db.session.add(admin)
            db.session.commit()

    # デバッグモードのリローダー子プロセス（または非デバッグ時）でのみ1回起動
    if not is_debug or os.environ.get("WERKZEUG_RUN_MAIN") == "true":
        interval_min = int(os.environ.get("LOCAL_SYNC_INTERVAL_MINUTES", "0") or "0")
        _start_local_line_sync_worker(app, interval_min)

    # アプリケーションの起動
    # 外部ホスト（スマホなど）からアクセスさせたい場合は host='0.0.0.0' に変更してください
    app.run(host="127.0.0.1", port=5000, debug=is_debug)
