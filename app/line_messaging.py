import base64
from datetime import datetime
import hashlib
import hmac
import os
from urllib.parse import parse_qs
import requests
from flask import Blueprint, current_app, jsonify, request

LINE_PUSH_API_URL = "https://api.line.me/v2/bot/message/push"
LINE_BROADCAST_API_URL = "https://api.line.me/v2/bot/message/broadcast"
LINE_REPLY_API_URL = "https://api.line.me/v2/bot/message/reply"
LINE_WEBHOOK_ENDPOINT_API_URL = "https://api.line.me/v2/bot/channel/webhook/endpoint"
LINE_MAX_TEXT_LENGTH = 5000

line_bp = Blueprint("line", __name__, url_prefix="/line")


def get_configured_webhook_url() -> str | None:
    """
    環境変数から LINE Webhook URL を決定する。
    1. LINE_WEBHOOK_URL が明示設定されていればそれを使用
    2. 未設定なら APP_BASE_URL + '/line/webhook' を使用（https:// のみ）
    """
    explicit = (os.environ.get("LINE_WEBHOOK_URL") or "").strip()
    if explicit:
        return explicit
    base_url = (os.environ.get("APP_BASE_URL") or "").strip().rstrip("/")
    if base_url.startswith("https://"):
        return f"{base_url}/line/webhook"
    return None


def sync_line_webhook_url() -> tuple[bool, str]:
    """
    環境変数（LINE_WEBHOOK_URL または APP_BASE_URL）で指定されたURLを
    LINE Messaging API 経由で Webhook URL として自動反映する。
    """
    access_token = os.environ.get("LINE_CHANNEL_ACCESS_TOKEN")
    webhook_url = get_configured_webhook_url()

    if not access_token or not webhook_url:
        return False, "not_configured"

    try:
        resp = requests.put(
            LINE_WEBHOOK_ENDPOINT_API_URL,
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {access_token}",
            },
            json={"endpoint": webhook_url},
            timeout=10,
        )
        if resp.status_code == 200:
            current_app.logger.info(f"Synced LINE Webhook URL to: {webhook_url}")
            return True, webhook_url
        err = f"LINE Webhook sync failed ({resp.status_code}): {resp.text}"
        current_app.logger.warning(err)
        return False, err
    except requests.RequestException as e:
        err = f"LINE Webhook sync request failed: {e}"
        current_app.logger.warning(err)
        return False, err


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
        for att in meeting.attachments:
            if getattr(att, "original_name", None):
                lines.append(f"  ・{att.original_name}")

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


def send_line_group_messages(messages: list[dict]) -> tuple[bool, str]:
    """LINE Messaging API (Push Message) で任意のメッセージ配列をLINEグループへ送信する。"""
    access_token = os.environ.get("LINE_CHANNEL_ACCESS_TOKEN")
    group_id = os.environ.get("LINE_GROUP_ID")

    if not access_token or not group_id:
        current_app.logger.warning(
            "LINE group notification skipped: LINE_CHANNEL_ACCESS_TOKEN or LINE_GROUP_ID is not set."
        )
        return False, "not_configured"

    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {access_token}",
    }
    payload = {
        "to": group_id,
        "messages": messages,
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


def _log_line(message: str, level: str = "info") -> None:
    """Cloud Run / ローカル両方で確実にログ出力するヘルパー。"""
    prefix = f"[LINE] {message}"
    if level == "error":
        current_app.logger.error(prefix)
    elif level == "warning":
        current_app.logger.warning(prefix)
    else:
        current_app.logger.info(prefix)
    print(prefix, flush=True)


def get_line_group_member_display_name(group_id: str, user_id: str) -> str | None:
    """LINEグループメンバーのプロフィールから表示名を取得する。"""
    access_token = os.environ.get("LINE_CHANNEL_ACCESS_TOKEN")
    if not access_token or not group_id or not user_id:
        _log_line(
            f"Skip profile fetch: token_set={bool(access_token)}, group_id={group_id}, user_id={user_id}",
            level="warning",
        )
        return None
    url = f"https://api.line.me/v2/bot/group/{group_id}/member/{user_id}"
    try:
        resp = requests.get(
            url,
            headers={"Authorization": f"Bearer {access_token}"},
            timeout=5,
        )
        if resp.status_code == 200:
            name = resp.json().get("displayName")
            _log_line(f"Fetched LINE profile: user_id={user_id}, display_name={name!r}")
            return name
        _log_line(
            f"LINE profile fetch failed: status={resp.status_code}, body={resp.text[:200]}",
            level="warning",
        )
    except requests.RequestException as e:
        _log_line(f"Failed to fetch LINE group member profile: {e}", level="warning")
    return None


def send_attendance_check_to_line_group(target_date) -> tuple[bool, str]:
    """指定日曜日のスタッフ出欠確認（出席・欠席ボタン付きFlex Message）をLINEグループへ送信する。"""
    date_label = target_date.strftime("%Y年%m月%d日（日）")
    date_iso = target_date.strftime("%Y-%m-%d")

    flex_message = {
        "type": "flex",
        "altText": f"【出欠確認】{date_label} のスタッフ出欠をお知らせください",
        "contents": {
            "type": "bubble",
            "header": {
                "type": "box",
                "layout": "vertical",
                "backgroundColor": "#673ab7",
                "contents": [
                    {
                        "type": "text",
                        "text": "📅 スタッフ出欠確認",
                        "color": "#ffffff",
                        "weight": "bold",
                        "size": "md",
                    }
                ],
            },
            "body": {
                "type": "box",
                "layout": "vertical",
                "spacing": "sm",
                "contents": [
                    {
                        "type": "text",
                        "text": date_label,
                        "weight": "bold",
                        "size": "lg",
                        "color": "#333333",
                    },
                    {
                        "type": "text",
                        "text": f"下のボタンで出欠を回答してください。（手入力の場合は「{target_date.month}/{target_date.day} 出席します」「{target_date.month}/{target_date.day} 欠席します」の形式で送信してください）",
                        "wrap": True,
                        "size": "sm",
                        "color": "#555555",
                    },
                ],
            },
            "footer": {
                "type": "box",
                "layout": "horizontal",
                "spacing": "sm",
                "contents": [
                    {
                        "type": "button",
                        "style": "primary",
                        "color": "#198754",
                        "action": {
                            "type": "postback",
                            "label": "出席",
                            "data": f"attendance=present&date={date_iso}",
                            "displayText": f"{target_date.month}/{target_date.day} 出席します",
                        },
                    },
                    {
                        "type": "button",
                        "style": "primary",
                        "color": "#dc3545",
                        "action": {
                            "type": "postback",
                            "label": "欠席",
                            "data": f"attendance=absent&date={date_iso}",
                            "displayText": f"{target_date.month}/{target_date.day} 欠席します",
                        },
                    },
                ],
            },
        },
    }
    return send_line_group_messages([flex_message])


def build_poll_public_url(poll_token: str, fallback_base_url: str | None = None) -> str:
    """
    出欠投票ページの公開URLを生成する。
    LINE_LIFF_ID が設定されている場合は LIFF URL を返し、
    未設定の場合は APP_BASE_URL（またはリクエスト元URL）ベースの Web 投票URLを返す。
    """
    liff_id = (os.environ.get("LINE_LIFF_ID") or "").strip()
    if liff_id:
        return f"https://liff.line.me/{liff_id}?poll={poll_token}"

    base_url = (os.environ.get("APP_BASE_URL") or "").strip().rstrip("/")
    if not base_url and fallback_base_url:
        base_url = fallback_base_url.strip().rstrip("/")
    return f"{base_url}/staff/polls/{poll_token}"


def send_poll_to_line_group(
    poll,
    poll_url: str,
    is_reminder: bool = False,
) -> tuple[bool, str]:
    """
    システムで作成した1ヶ月分（または任意日程）の出欠投票リンクを
    Flex Message として LINE グループへ送信する。
    """
    from app.holidays import get_holiday_dates

    weekday_ja = ["月", "火", "水", "木", "金", "土", "日"]
    holidays = get_holiday_dates()
    poll_dates = [d for d in poll.get_dates() if d not in holidays]
    date_labels = [
        f"{d.month}/{d.day}({weekday_ja[d.weekday()]})" for d in poll_dates
    ]
    dates_text = "・".join(date_labels) if date_labels else "日程未設定"

    header_title = (
        "🔔 出欠投票リマインド" if is_reminder else "🗳️ スタッフ出欠投票のお知らせ"
    )
    header_color = "#f57c00" if is_reminder else "#673ab7"

    body_contents = [
        {
            "type": "text",
            "text": poll.title,
            "weight": "bold",
            "size": "lg",
            "color": "#222222",
            "wrap": True,
        },
        {
            "type": "box",
            "layout": "vertical",
            "margin": "md",
            "spacing": "xs",
            "contents": [
                {
                    "type": "text",
                    "text": f"対象日程（全{len(poll_dates)}日）",
                    "size": "xs",
                    "color": "#666666",
                    "weight": "bold",
                },
                {
                    "type": "text",
                    "text": dates_text,
                    "size": "sm",
                    "color": "#333333",
                    "wrap": True,
                },
            ],
        },
    ]

    if poll.deadline:
        dl = poll.deadline
        body_contents.append(
            {
                "type": "text",
                "text": f"回答期限: {dl.year}年{dl.month}月{dl.day}日({weekday_ja[dl.weekday()]})",
                "size": "xs",
                "color": "#d32f2f",
                "weight": "bold",
                "margin": "md",
            }
        )

    desc = (poll.description or "").strip()
    if desc:
        if len(desc) > 200:
            desc = desc[:199] + "…"
        body_contents.append(
            {
                "type": "text",
                "text": desc,
                "size": "sm",
                "color": "#555555",
                "wrap": True,
                "margin": "md",
            }
        )

    body_contents.append(
        {
            "type": "text",
            "text": "下のボタンから出席・欠席をまとめて回答できます（いつでも変更可能です）。",
            "size": "xs",
            "color": "#666666",
            "wrap": True,
            "margin": "md",
        }
    )

    flex_message = {
        "type": "flex",
        "altText": f"【出欠投票】{poll.title}（{dates_text}）",
        "contents": {
            "type": "bubble",
            "header": {
                "type": "box",
                "layout": "vertical",
                "backgroundColor": header_color,
                "contents": [
                    {
                        "type": "text",
                        "text": header_title,
                        "color": "#ffffff",
                        "weight": "bold",
                        "size": "md",
                    }
                ],
            },
            "body": {
                "type": "box",
                "layout": "vertical",
                "spacing": "sm",
                "contents": body_contents,
            },
            "footer": {
                "type": "box",
                "layout": "vertical",
                "spacing": "sm",
                "contents": [
                    {
                        "type": "button",
                        "style": "primary",
                        "color": "#06C755",
                        "action": {
                            "type": "uri",
                            "label": "投票に回答・結果を見る",
                            "uri": poll_url,
                        },
                    }
                ],
            },
        },
    }
    return send_line_group_messages([flex_message])


def send_assignment_summary_to_line_group(target_date, data: dict) -> tuple[bool, str]:
    """スタッフ出欠とスタッフ別の生徒担当割当（欠席時の自動再割当含む）をLINEグループへ共有する。"""
    date_label = target_date.strftime("%Y年%m月%d日（日）")
    summary = data["summary"]
    lines = [
        f"📋 {date_label} 担当割当のお知らせ",
        f"出席スタッフ: {summary['present_count']}名 / 欠席: {summary['absent_count']}名",
    ]

    for grp in data.get("staff_groups", []):
        if grp["staff_id"] is None:
            lines.extend(["", f"【未割当（要確認：{grp['student_count']}名）】"])
            for a in grp["students"]:
                lines.append(
                    f"・{a['student'].name_kana}（前回: {a['last_staff_name']}）"
                )
        else:
            lines.extend(["", f"■ {grp['staff_name']}（{grp['student_count']}名）"])
            for a in grp["students"]:
                if a["reassigned"]:
                    lines.append(
                        f"・{a['student'].name_kana} [再割当 / 前回: {a['last_staff_name']}]"
                    )
                else:
                    lines.append(f"・{a['student'].name_kana}")

    return send_line_group_message("\n".join(lines))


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
    1. グループイベントの groupId をログ出力
    2. LINEグループ内のテキストメッセージ（「出席」「欠席」「休み」等）や
       出欠確認ボタン（postback）からスタッフ出欠を自動収集し LineAttendanceLog へ格納
    """
    channel_secret = os.environ.get("LINE_CHANNEL_SECRET")
    raw_body = request.get_data()
    _log_line(
        f"Webhook received: content_length={len(raw_body)}, has_secret={bool(channel_secret)}"
    )

    if channel_secret:
        signature = request.headers.get("X-Line-Signature", "")
        if not signature or not _verify_line_signature(raw_body, signature, channel_secret):
            _log_line(
                f"Webhook REJECTED: invalid X-Line-Signature (present={bool(signature)})",
                level="warning",
            )
            return jsonify({"status": "error", "message": "Invalid signature"}), 403

    from app.staff.attendance_service import (
        find_staff_by_line_identity,
        get_sunday_of_week,
        parse_attendance_from_text,
        upsert_staff_attendance,
    )

    configured_group_id = (os.environ.get("LINE_GROUP_ID") or "").strip()
    payload = request.get_json(silent=True) or {}
    events = payload.get("events", [])
    _log_line(
        f"Webhook parsed: events_count={len(events)}, configured_group_id={configured_group_id or '(any)'}"
    )

    for idx, event in enumerate(events):
        event_type = event.get("type")
        source = event.get("source", {})
        source_type = source.get("type")
        group_id = source.get("groupId")
        user_id = source.get("userId")

        _log_line(
            f"Event[{idx}]: type={event_type}, source_type={source_type}, groupId={group_id}, userId={user_id}"
        )

        # 設定済みのグループIDがある場合は、そのグループからのイベントのみ出欠収集対象にする
        if configured_group_id and group_id and group_id != configured_group_id:
            _log_line(
                f"Event[{idx}] SKIPPED: groupId mismatch (received={group_id}, configured={configured_group_id})",
                level="warning",
            )
            continue

        status = None
        target_sunday = None
        att_source = None
        raw_text = None

        if event_type == "message" and event.get("message", {}).get("type") == "text":
            raw_text = event["message"].get("text", "")
            status, target_sunday = parse_attendance_from_text(raw_text)
            att_source = "line_message"
            _log_line(
                f"Event[{idx}] text parsed: text={raw_text!r} -> status={status}, target_sunday={target_sunday}"
            )
        elif event_type == "postback":
            pb_raw = event.get("postback", {}).get("data", "")
            pb_data = parse_qs(pb_raw)
            pb_status = (pb_data.get("attendance") or [None])[0]
            pb_date_str = (pb_data.get("date") or [None])[0]
            if pb_status in ("present", "absent"):
                status = pb_status
                att_source = "line_postback"
                raw_text = f"ボタン回答: {'出席' if status == 'present' else '欠席'}"
                if pb_date_str:
                    try:
                        target_sunday = get_sunday_of_week(
                            datetime.strptime(pb_date_str, "%Y-%m-%d").date()
                        )
                    except ValueError:
                        target_sunday = get_sunday_of_week(datetime.now().date())
                else:
                    target_sunday = get_sunday_of_week(datetime.now().date())
            _log_line(
                f"Event[{idx}] postback parsed: data={pb_raw!r} -> status={status}, target_sunday={target_sunday}"
            )
        else:
            _log_line(f"Event[{idx}] ignored (not text message or postback)")
            continue

        from app.holidays import is_holiday

        if not status or not target_sunday or not user_id:
            _log_line(
                f"Event[{idx}] skipped storage: status={status}, target_sunday={target_sunday}, user_id={user_id}"
            )
            continue

        if is_holiday(target_sunday):
            _log_line(
                f"Event[{idx}] skipped storage: target_sunday={target_sunday} is a holiday (holidays.txt)"
            )
            continue

        try:
            from app import db
            from app.models import LineAttendanceLog

            display_name = (
                get_line_group_member_display_name(group_id, user_id)
                if group_id
                else None
            )
            staff_user = find_staff_by_line_identity(
                line_user_id=user_id, display_name=display_name
            )

            log_entry = LineAttendanceLog(
                line_user_id=user_id,
                group_id=group_id,
                display_name=display_name,
                lesson_date=target_sunday,
                status=status,
                source=att_source or "line_message",
                raw_message=raw_text,
                matched_staff_id=staff_user.id if staff_user else None,
                synced=bool(staff_user),
            )
            db.session.add(log_entry)

            if staff_user:
                upsert_staff_attendance(
                    staff_id=staff_user.id,
                    lesson_date=target_sunday,
                    status=status,
                    source=att_source or "line_message",
                    raw_message=raw_text,
                )
                _log_line(
                    f"Event[{idx}] SAVED & SYNCED: log_id={log_entry.id}, staff_id={staff_user.id}, "
                    f"display_name={display_name!r}, date={target_sunday}, status={status}"
                )
            else:
                db.session.commit()
                _log_line(
                    f"Event[{idx}] SAVED (UNMATCHED): log_id={log_entry.id}, userId={user_id}, "
                    f"display_name={display_name!r}, date={target_sunday}, status={status}",
                    level="warning",
                )
        except Exception as e:
            from app import db

            db.session.rollback()
            current_app.logger.error(
                f"[LINE] Event[{idx}] DB SAVE FAILED: {e}", exc_info=True
            )
            print(f"[LINE] Event[{idx}] DB SAVE FAILED: {e}", flush=True)

    return jsonify({"status": "ok"}), 200


def _verify_cron_request() -> bool:
    """
    Cloud Scheduler 等の定期実行リクエストを CRON_SECRET で認証する。
    Authorization: Bearer <CRON_SECRET> または X-Cron-Secret ヘッダーを受け付ける。
    """
    expected = (os.environ.get("CRON_SECRET") or "").strip()
    if not expected:
        current_app.logger.warning("Cron endpoint called but CRON_SECRET is not set.")
        return False

    # X-Cron-Secret または Authorization: Bearer <CRON_SECRET> のどちらかが一致すれば許可
    header_secret = request.headers.get("X-Cron-Secret", "").strip()
    if header_secret and hmac.compare_digest(expected, header_secret):
        return True

    auth_header = request.headers.get("Authorization", "")
    if auth_header.startswith("Bearer "):
        token = auth_header[7:].strip()
        if token and hmac.compare_digest(expected, token):
            return True

    return False


@line_bp.route("/cron/sync-attendance", methods=["POST"])
def cron_sync_attendance():
    """
    定期実行用: 未紐付けのLINE出欠ログを再照合して staff_attendances へ同期する。
    """
    if not _verify_cron_request():
        _log_line("Cron /cron/sync-attendance REJECTED (401 Unauthorized)", level="warning")
        return jsonify({"status": "error", "message": "Unauthorized"}), 401

    from app.staff.attendance_service import sync_unmatched_line_attendance

    _log_line("Cron /cron/sync-attendance STARTED")
    result = sync_unmatched_line_attendance()
    _log_line(f"Cron /cron/sync-attendance FINISHED: {result}")
    return jsonify({"status": "ok", "result": result}), 200


@line_bp.route("/cron/send-attendance-check", methods=["POST"])
def cron_send_attendance_check():
    """
    定期実行用: 次の日曜日のスタッフ出欠確認（出席・欠席ボタン）をLINEグループへ自動送信する。
    """
    if not _verify_cron_request():
        return jsonify({"status": "error", "message": "Unauthorized"}), 401

    from app.holidays import is_holiday
    from app.staff.attendance_service import get_sunday_of_week

    target_sunday = get_sunday_of_week(datetime.now().date())
    if is_holiday(target_sunday):
        return jsonify({"status": "skipped", "reason": "holiday", "target_date": target_sunday.strftime("%Y-%m-%d")}), 200
    ok, status = send_attendance_check_to_line_group(target_sunday)
    code = 200 if ok else 500
    return (
        jsonify(
            {
                "status": "ok" if ok else "error",
                "target_date": target_sunday.strftime("%Y-%m-%d"),
                "detail": status,
            }
        ),
        code,
    )


@line_bp.route("/cron/share-assignments", methods=["POST"])
def cron_share_assignments():
    """
    定期実行用: 未同期LINE出欠を同期したうえで、次の日曜日の自動担当割当結果をLINEグループへ送信する。
    """
    if not _verify_cron_request():
        return jsonify({"status": "error", "message": "Unauthorized"}), 401

    from app.holidays import is_holiday
    from app.staff.attendance_service import (
        build_staff_attendance_and_assignments,
        get_sunday_of_week,
        sync_unmatched_line_attendance,
    )

    target_sunday = get_sunday_of_week(datetime.now().date())
    if is_holiday(target_sunday):
        return jsonify({"status": "skipped", "reason": "holiday", "target_date": target_sunday.strftime("%Y-%m-%d")}), 200
    sync_result = sync_unmatched_line_attendance(target_sunday)
    data = build_staff_attendance_and_assignments(target_sunday)
    ok, status = send_assignment_summary_to_line_group(target_sunday, data)
    code = 200 if ok else 500
    return (
        jsonify(
            {
                "status": "ok" if ok else "error",
                "target_date": target_sunday.strftime("%Y-%m-%d"),
                "sync_result": sync_result,
                "reassigned_count": data["summary"]["reassigned_count"],
                "detail": status,
            }
        ),
        code,
    )
