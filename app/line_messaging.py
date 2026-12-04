import base64
import hashlib
import hmac
import os
import requests
from flask import Blueprint, current_app, jsonify, request

LINE_PUSH_API_URL = "https://api.line.me/v2/bot/message/push"
LINE_BROADCAST_API_URL = "https://api.line.me/v2/bot/message/broadcast"
LINE_REPLY_API_URL = "https://api.line.me/v2/bot/message/reply"
LINE_MAX_TEXT_LENGTH = 5000

line_bp = Blueprint("line", __name__, url_prefix="/line")


def is_line_configured() -> bool:
    """LINEグループ通知に必要な環境変数が設定されているか確認する。"""
    return bool(
        os.environ.get("LINE_CHANNEL_ACCESS_TOKEN")
        and os.environ.get("LINE_GROUP_ID")
    )


def is_line_group_configured() -> bool:
    """後方互換エイリアス。"""
    return is_line_configured()


def send_line_broadcast_message(text: str) -> tuple[bool, str]:
    """
    LINE Messaging API (Broadcast Message) を使ってチャネル（友だち全員）にテキストを送信する。

    Returns:
        (success, status_code_or_message):
            - (True, "sent") on success
            - (False, "not_configured") if LINE_CHANNEL_ACCESS_TOKEN is missing
            - (False, error_detail) on failure
    """
    access_token = os.environ.get("LINE_CHANNEL_ACCESS_TOKEN")

    if not access_token:
        current_app.logger.warning(
            "LINE broadcast notification skipped: LINE_CHANNEL_ACCESS_TOKEN is not set."
        )
        return False, "not_configured"

    # LINE Messaging API のテキスト上限 (5000文字) を超えないように安全に丸める
    if len(text) > LINE_MAX_TEXT_LENGTH:
        text = text[: LINE_MAX_TEXT_LENGTH - 1] + "…"

    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {access_token}",
    }
    payload = {
        "messages": [
            {
                "type": "text",
                "text": text,
            }
        ],
    }

    try:
        resp = requests.post(
            LINE_BROADCAST_API_URL,
            headers=headers,
            json=payload,
            timeout=10,
        )
        if resp.status_code == 200:
            current_app.logger.info("Successfully sent LINE broadcast notification.")
            return True, "sent"

        error_msg = f"LINE API returned {resp.status_code}: {resp.text}"
        current_app.logger.error(error_msg)
        return False, error_msg
    except requests.RequestException as e:
        error_msg = f"LINE API request failed: {e}"
        current_app.logger.error(error_msg, exc_info=True)
        return False, error_msg


def send_line_group_message(text: str) -> tuple[bool, str]:
    """
    LINE Messaging API (Push Message) を使って指定されたLINEグループにテキストを送信する。
    """
    access_token = os.environ.get("LINE_CHANNEL_ACCESS_TOKEN")
    group_id = os.environ.get("LINE_GROUP_ID")

    if not access_token or not group_id:
        current_app.logger.warning(
            "LINE group notification skipped: LINE_CHANNEL_ACCESS_TOKEN or LINE_GROUP_ID is not set."
        )
        return False, "not_configured"

    if len(text) > LINE_MAX_TEXT_LENGTH:
        text = text[: LINE_MAX_TEXT_LENGTH - 1] + "…"

    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {access_token}",
    }
    payload = {
        "to": group_id,
        "messages": [
            {
                "type": "text",
                "text": text,
            }
        ],
    }

    try:
        resp = requests.post(
            LINE_PUSH_API_URL,
            headers=headers,
            json=payload,
            timeout=10,
        )
        if resp.status_code == 200:
            current_app.logger.info("Successfully sent LINE group notification.")
            return True, "sent"

        error_msg = f"LINE API returned {resp.status_code}: {resp.text}"
        current_app.logger.error(error_msg)
        return False, error_msg
    except requests.RequestException as e:
        error_msg = f"LINE API request failed: {e}"
        current_app.logger.error(error_msg, exc_info=True)
        return False, error_msg


def build_meeting_announcement_text(
    meeting,
    detail_url: str,
    created_by_name: str | None = None,
) -> str:
    """新規議事録登録時のLINEグループ通知メッセージを生成する。"""
    date_str = (
        meeting.date.strftime("%Y年%m月%d日")
        if hasattr(meeting.date, "strftime")
        else str(meeting.date)
    )

    lines = [
        "📋 新しい議事録が登録されました",
        "",
        f"■ タイトル: {meeting.title}",
        f"■ 実施日: {date_str}",
    ]

    if created_by_name:
        lines.append(f"■ 作成者: {created_by_name}")

    attachment_count = len(meeting.attachments) if meeting.attachments else 0
    if attachment_count > 0:
        lines.append(f"■ 添付資料: {attachment_count}件")

    content_clean = (meeting.content or "").strip()
    if content_clean:
        preview_limit = 150
        preview = (
            content_clean[:preview_limit] + "…"
            if len(content_clean) > preview_limit
            else content_clean
        )
        lines.extend(["", "【概要】", preview])

    lines.extend(["", "▼ 詳細はこちら", detail_url])
    return "\n".join(lines)


def announce_new_meeting(
    meeting,
    detail_url: str,
    created_by_name: str | None = None,
) -> tuple[bool, str]:
    """新規会議記録をLINEグループへ通知する。"""
    message = build_meeting_announcement_text(
        meeting=meeting,
        detail_url=detail_url,
        created_by_name=created_by_name,
    )
    return send_line_group_message(message)


def _verify_line_signature(body: bytes, signature: str, channel_secret: str) -> bool:
    """LINE Webhookの X-Line-Signature を検証する。"""
    digest = hmac.new(
        channel_secret.encode("utf-8"),
        body,
        hashlib.sha256,
    ).digest()
    expected = base64.b64encode(digest).decode("utf-8")
    return hmac.compare_digest(expected, signature)


@line_bp.route("/webhook", methods=["POST"])
def line_webhook():
    """
    LINE Messaging API Webhook エンドポイント。
    BotをLINEグループに招待した際に groupId をサーバーログへ出力する用途にも利用できます。
    """
    channel_secret = os.environ.get("LINE_CHANNEL_SECRET")
    raw_body = request.get_data()

    if channel_secret:
        signature = request.headers.get("X-Line-Signature", "")
        if not signature or not _verify_line_signature(raw_body, signature, channel_secret):
            current_app.logger.warning("LINE webhook rejected: invalid X-Line-Signature")
            return jsonify({"status": "error", "message": "Invalid signature"}), 403

    payload = request.get_json(silent=True) or {}
    events = payload.get("events", [])
    for event in events:
        event_type = event.get("type")
        source = event.get("source", {})
        group_id = source.get("groupId")
        if group_id:
            msg = f"LINE Webhook event='{event_type}' received from groupId={group_id}"
            current_app.logger.warning(msg)
            print(msg, flush=True)

    return jsonify({"status": "ok"}), 200
