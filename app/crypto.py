import os
import base64
import hashlib
from datetime import date, datetime
from cryptography.fernet import Fernet, MultiFernet, InvalidToken
from sqlalchemy.types import TypeDecorator, String, Text

_encrypt_fernet_instance = None
_cached_encrypt_keys_tuple = None
_decrypt_fernet_instance = None
_cached_decrypt_keys_tuple = None

# 既存DBデータの復号・自動再暗号化（キーローテーション）専用フォールバック
# 新規暗号化には一切使用しない（DISABLE_LEGACY_DECRYPT_FALLBACK=true で無効化可能）
_LEGACY_DECRYPT_ONLY_KEYS = (
    "your-flask-secret-key-here",
    "dev-key-placeholder",
    "default-takesato-encryption-secret-key-salt",
)


def _derive_fernet_key(raw_str: str) -> bytes:
    """文字列からSHA-256を用いて32バイトのURLセーフBase64キーを導出"""
    digest = hashlib.sha256(raw_str.encode("utf-8")).digest()
    return base64.urlsafe_b64encode(digest)


def _collect_env_keys() -> list[str]:
    """環境変数から暗号化キー候補を優先順で収集する。"""
    candidates = []

    # 1. 専用の暗号化キー環境変数（最優先）
    env_staff = (os.environ.get("STAFF_ENCRYPTION_KEY") or "").strip()
    if env_staff:
        candidates.append(env_staff)

    # 2. FlaskのSECRET_KEY環境変数
    env_secret = (os.environ.get("SECRET_KEY") or "").strip()
    if env_secret:
        candidates.append(env_secret)

    # 3. 任意の旧キー（キーローテーション時の復号専用・環境変数でのみ指定可）
    legacy_raw = (os.environ.get("LEGACY_ENCRYPTION_KEYS") or "").strip()
    if legacy_raw:
        for item in legacy_raw.split(","):
            k = item.strip()
            if k:
                candidates.append(k)

    seen = set()
    unique_candidates = []
    for c in candidates:
        if c and c not in seen:
            seen.add(c)
            unique_candidates.append(c)

    if not unique_candidates:
        raise RuntimeError(
            "暗号化キーが未設定です。環境変数 STAFF_ENCRYPTION_KEY または SECRET_KEY を設定してください。"
        )
    return unique_candidates


def get_multi_fernet() -> MultiFernet:
    """
    暗号化用の MultiFernet インスタンスを返す（環境変数キーのみ使用）。
    """
    global _encrypt_fernet_instance, _cached_encrypt_keys_tuple

    unique_candidates = _collect_env_keys()
    current_tuple = tuple(unique_candidates)
    if _encrypt_fernet_instance is None or _cached_encrypt_keys_tuple != current_tuple:
        fernets = [Fernet(_derive_fernet_key(k)) for k in unique_candidates]
        _encrypt_fernet_instance = MultiFernet(fernets)
        _cached_encrypt_keys_tuple = current_tuple

    return _encrypt_fernet_instance


def get_decryption_multi_fernet() -> MultiFernet:
    """
    復号用の MultiFernet インスタンスを返す。
    環境変数キーを最優先で試し、既存DBレコードの移行互換として
    DISABLE_LEGACY_DECRYPT_FALLBACK が未設定の場合のみ旧キーも復号候補に含める。
    """
    global _decrypt_fernet_instance, _cached_decrypt_keys_tuple

    unique_candidates = _collect_env_keys()
    disable_legacy = (
        os.environ.get("DISABLE_LEGACY_DECRYPT_FALLBACK", "").strip().lower()
        in ("1", "true", "yes")
    )
    if not disable_legacy:
        seen = set(unique_candidates)
        for k in _LEGACY_DECRYPT_ONLY_KEYS:
            if k not in seen:
                seen.add(k)
                unique_candidates.append(k)

    current_tuple = tuple(unique_candidates)
    if _decrypt_fernet_instance is None or _cached_decrypt_keys_tuple != current_tuple:
        fernets = [Fernet(_derive_fernet_key(k)) for k in unique_candidates]
        _decrypt_fernet_instance = MultiFernet(fernets)
        _cached_decrypt_keys_tuple = current_tuple

    return _decrypt_fernet_instance


def get_fernet():
    """下位互換性のためのエイリアス"""
    return get_multi_fernet()


def _is_fernet_token(val: str) -> bool:
    return val.startswith("gAAAAA") and len(val) >= 80


def encrypt_value(value) -> str | None:
    """
    環境変数の最優先キー（STAFF_ENCRYPTION_KEY / SECRET_KEY）を使用して文字列を暗号化します。
    """
    if value is None:
        return None
    str_val = str(value)
    if str_val == "":
        return ""
    try:
        mf = get_multi_fernet()
        return mf.encrypt(str_val.encode("utf-8")).decode("utf-8")
    except Exception:
        return str_val


def decrypt_value(value) -> str | None:
    """
    環境変数キーおよび既存データ互換の旧キーを順に試して文字列を復号します。
    多重暗号化（最大3層）にも対応します。
    """
    if value is None:
        return None
    str_val = str(value)
    if str_val == "":
        return ""
    try:
        mf = get_decryption_multi_fernet()
        cur = str_val.strip()
        for _ in range(3):
            if not _is_fernet_token(cur):
                break
            try:
                nxt = mf.decrypt(cur.encode("utf-8")).decode("utf-8")
            except InvalidToken:
                break
            if not nxt or nxt == cur:
                break
            cur = nxt
        return cur
    except Exception:
        return str_val


class EncryptedString(TypeDecorator):
    """
    SQLAlchemy TypeDecorator that encrypts strings before saving to database
    and decrypts them on retrieval.
    """
    impl = String
    cache_ok = True

    def __init__(self, length=512, *args, **kwargs):
        super().__init__(length=length, *args, **kwargs)

    def process_bind_param(self, value, dialect):
        if value is None:
            return None
        return encrypt_value(value)

    def process_result_value(self, value, dialect):
        if value is None:
            return None
        return decrypt_value(value)


class EncryptedText(TypeDecorator):
    """
    SQLAlchemy TypeDecorator for longer text fields (TEXT type).
    """
    impl = Text
    cache_ok = True

    def process_bind_param(self, value, dialect):
        if value is None:
            return None
        return encrypt_value(value)

    def process_result_value(self, value, dialect):
        if value is None:
            return None
        return decrypt_value(value)


class EncryptedDate(TypeDecorator):
    """
    SQLAlchemy TypeDecorator that encrypts dates as ISO strings (YYYY-MM-DD),
    storing them as String(512), and returning datetime.date on retrieval.
    """
    impl = String(512)
    cache_ok = True

    def process_bind_param(self, value, dialect):
        if value is None:
            return None
        if isinstance(value, (date, datetime)):
            iso_str = value.strftime("%Y-%m-%d")
        else:
            iso_str = str(value).strip()
        if not iso_str:
            return None
        return encrypt_value(iso_str)

    def process_result_value(self, value, dialect):
        if value is None:
            return None
        if isinstance(value, datetime):
            return value.date()
        if isinstance(value, date):
            return value

        decrypted = decrypt_value(value)
        if not decrypted:
            return None
        try:
            return datetime.strptime(decrypted.strip(), "%Y-%m-%d").date()
        except Exception:
            try:
                return datetime.fromisoformat(decrypted.strip()).date()
            except Exception:
                return None


def migrate_existing_staff_records(session):
    """
    staffs テーブルをスキャンし、以下のレコードを現在の最優先キーで安全に暗号化・再暗号化する:
    1. 未暗号化（平文）のまま残っているフィールド
    2. 旧キーまたは多重暗号化されているフィールド（現在の最優先キー1層に自動ローテーション）
    """
    from sqlalchemy import text
    try:
        primary_fernet = Fernet(_derive_fernet_key(_collect_env_keys()[0]))
        rows = session.execute(
            text(
                "SELECT id, email, submission_date, last_name_kanji, first_name_kanji, "
                "last_name_kana, first_name_kana, post_code, address, tel_main, tel_sub "
                "FROM staffs"
            )
        ).fetchall()

        col_names = [
            "email", "submission_date", "last_name_kanji", "first_name_kanji",
            "last_name_kana", "first_name_kana", "post_code", "address",
            "tel_main", "tel_sub"
        ]

        for row in rows:
            staff_id = row[0]
            updates = {}
            for i, col in enumerate(col_names, start=1):
                val = row[i]
                if val is None:
                    continue
                str_val = str(val).strip()
                if not str_val:
                    continue

                if _is_fernet_token(str_val):
                    # 最優先キーで1回で復号でき、かつ中身が多重暗号化でなければそのまま
                    try:
                        once = primary_fernet.decrypt(str_val.encode("utf-8")).decode("utf-8")
                        if not _is_fernet_token(once):
                            continue
                    except InvalidToken:
                        pass

                    # 旧キーまたは多重暗号化されている場合は復号して最優先キーで再暗号化
                    plain = decrypt_value(str_val)
                    if plain and not _is_fernet_token(plain):
                        updates[col] = encrypt_value(plain)
                else:
                    # 平文レコードを暗号化
                    updates[col] = encrypt_value(str_val)

            if updates:
                set_clauses = [f"{k} = :{k}" for k in updates.keys()]
                sql = f"UPDATE staffs SET {', '.join(set_clauses)} WHERE id = :id"
                params = dict(updates)
                params["id"] = staff_id
                session.execute(text(sql), params)

        session.commit()
    except Exception:
        session.rollback()
