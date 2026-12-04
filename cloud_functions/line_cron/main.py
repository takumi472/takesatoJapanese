import logging
import os
import functions_framework
import requests

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("line-cron-function")

ALLOWED_TASKS = {
    "sync-attendance": "/line/cron/sync-attendance",
    "send-attendance-check": "/line/cron/send-attendance-check",
    "share-assignments": "/line/cron/share-assignments",
}


@functions_framework.http
def run_line_cron(request):
    """
    Google Cloud Function (2nd gen) HTTP trigger for Takesato Japanese LINE cron jobs.

    Environment variables:
        APP_BASE_URL: Target app base URL (default: https://www.takesato-japanese.net)
        CRON_SECRET:  Shared secret matching Cloud Run's CRON_SECRET

    Request parameter (query or JSON body):
        task: 'sync-attendance' (default) | 'send-attendance-check' | 'share-assignments'
    """
    base_url = (
        os.environ.get("APP_BASE_URL") or "https://www.takesato-japanese.net"
    ).rstrip("/")
    cron_secret = (os.environ.get("CRON_SECRET") or "").strip()

    if not cron_secret:
        logger.error("CRON_SECRET environment variable is not set.")
        return ({"status": "error", "message": "CRON_SECRET is not configured"}, 500)

    payload = request.get_json(silent=True) or {}
    task = (request.args.get("task") or payload.get("task") or "sync-attendance").strip()

    if task not in ALLOWED_TASKS:
        logger.warning("Rejected invalid task: %s", task)
        return (
            {
                "status": "error",
                "message": f"Invalid task '{task}'. Allowed: {sorted(ALLOWED_TASKS.keys())}",
            },
            400,
        )

    target_url = f"{base_url}{ALLOWED_TASKS[task]}"
    logger.info("Executing LINE cron task '%s' -> POST %s", task, target_url)

    try:
        resp = requests.post(
            target_url,
            headers={
                "Authorization": f"Bearer {cron_secret}",
                "Content-Type": "application/json",
            },
            timeout=30,
        )
    except requests.RequestException as exc:
        logger.error("FAILED task '%s': request error: %s", task, exc)
        return ({"status": "error", "task": task, "message": str(exc)}, 502)

    try:
        resp_body = resp.json()
    except ValueError:
        resp_body = resp.text

    if resp.status_code == 200:
        logger.info("SUCCESS task '%s' (HTTP 200): %s", task, resp_body)
        return (
            {
                "status": "ok",
                "task": task,
                "http_status": resp.status_code,
                "response": resp_body,
            },
            200,
        )

    logger.error(
        "FAILED task '%s' (HTTP %s): %s", task, resp.status_code, resp_body
    )
    return (
        {
            "status": "error",
            "task": task,
            "http_status": resp.status_code,
            "response": resp_body,
        },
        resp.status_code,
    )
