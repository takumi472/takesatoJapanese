# Takesato Japanese — LINE Cron Cloud Function (2nd Gen)

Google Cloud Function that triggers the LINE attendance sync, weekly attendance check, and automatic student assignment share endpoints on Cloud Run (`takesato-japanese-service`).

## 1. Prerequisites
Set the same `CRON_SECRET` environment variable on **Cloud Run** (`takesato-japanese-service`) first:
```bash
gcloud run services update takesato-japanese-service \
  --region=asia-northeast1 \
  --update-env-vars="CRON_SECRET=YOUR_STRONG_SECRET_HERE"
```

## 2. Deploy the Cloud Function
Run from the repository root:
```bash
gcloud functions deploy takesato-line-cron \
  --gen2 \
  --runtime=python311 \
  --region=asia-northeast1 \
  --source=./cloud_functions/line_cron \
  --entry-point=run_line_cron \
  --trigger-http \
  --no-allow-unauthenticated \
  --set-env-vars="APP_BASE_URL=https://www.takesato-japanese.net,CRON_SECRET=YOUR_STRONG_SECRET_HERE"
```

Get the deployed function URL:
```bash
gcloud functions describe takesato-line-cron \
  --gen2 \
  --region=asia-northeast1 \
  --format="value(serviceConfig.uri)"
```

## 3. Schedule with Cloud Scheduler
Replace `FUNCTION_URL` with the URL above and `SCHEDULER_SA_EMAIL` with a service account that has `roles/run.invoker`:

### A. Sync LINE attendance (daily at 09:00 JST)
```bash
gcloud scheduler jobs create http takesato-sync-attendance \
  --location=asia-northeast1 \
  --schedule="0 9 * * *" \
  --time-zone="Asia/Tokyo" \
  --uri="FUNCTION_URL?task=sync-attendance" \
  --http-method=POST \
  --oidc-service-account-email="SCHEDULER_SA_EMAIL"
```

### B. Send weekly attendance check to LINE group (every Wednesday 09:00 JST)
```bash
gcloud scheduler jobs create http takesato-send-attendance-check \
  --location=asia-northeast1 \
  --schedule="0 9 * * 3" \
  --time-zone="Asia/Tokyo" \
  --uri="FUNCTION_URL?task=send-attendance-check" \
  --http-method=POST \
  --oidc-service-account-email="SCHEDULER_SA_EMAIL"
```

### C. Share student assignments to LINE group (every Saturday 20:00 JST)
```bash
gcloud scheduler jobs create http takesato-share-assignments \
  --location=asia-northeast1 \
  --schedule="0 20 * * 6" \
  --time-zone="Asia/Tokyo" \
  --uri="FUNCTION_URL?task=share-assignments" \
  --http-method=POST \
  --oidc-service-account-email="SCHEDULER_SA_EMAIL"
```

## 4. Check Success / Failure Logs
```bash
gcloud functions logs read takesato-line-cron \
  --gen2 \
  --region=asia-northeast1 \
  --limit=30
```
Look for `SUCCESS task '...' (HTTP 200)` or `FAILED task '...'`.
