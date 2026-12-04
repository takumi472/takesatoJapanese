import os
from dotenv import load_dotenv

# .envファイルが存在する場合のみ読み込みます（ローカル環境用）
#
# Vercel環境ではファイルが存在しなくてもエラーにならず、無視されます
load_dotenv()


class Config:
    SECRET_KEY = os.getenv("SECRET_KEY", "default-fallback-key")

    # IPアドレスでのテスト時にセッションが消えるのを防ぐ設定
    SESSION_COOKIE_NAME = "takesato_jp_session"
    SESSION_COOKIE_SECURE = True
    SESSION_COOKIE_HTTPONLY = True
    SESSION_COOKIE_SAMESITE = "Lax"

    # データベースURLの取得
    # SQLAlchemy 1.4+ では 'postgres://' を受け付けないため、置換処理を入れるのが安全です
    DATABASE_URL = os.getenv("DATABASE_URL")
    if DATABASE_URL and DATABASE_URL.startswith("postgres://"):
        DATABASE_URL = DATABASE_URL.replace("postgres://", "postgresql://", 1)
    SQLALCHEMY_DATABASE_URI = DATABASE_URL

    MAIL_SERVER = os.getenv("MAIL_SERVER")
    MAIL_PORT = int(os.getenv("MAIL_PORT", 587))
    MAIL_USERNAME = os.getenv("MAIL_USERNAME")
    MAIL_PASSWORD = os.getenv("MAIL_PASSWORD")
    CLOUDINARY_CLOUD_NAME = os.getenv("CLOUDINARY_CLOUD_NAME")

    # LINE Messaging API (グループ通知用)
    LINE_CHANNEL_ACCESS_TOKEN = os.getenv("LINE_CHANNEL_ACCESS_TOKEN")
    LINE_CHANNEL_SECRET = os.getenv("LINE_CHANNEL_SECRET")
    LINE_GROUP_ID = os.getenv("LINE_GROUP_ID")
    APP_BASE_URL = os.getenv("APP_BASE_URL")
