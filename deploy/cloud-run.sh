#!/usr/bin/env bash
# Deploy (or update) the India Code connector on Google Cloud Run, set up so it stays
# within Google's free allowance and switches itself off if it ever starts to cost money.
#
# Run it from the repository folder in Google Cloud Shell:
#
#     bash deploy/cloud-run.sh
#
# Settings (optional, as environment variables):
#     PROJECT_ID  Google Cloud project to use (default: Cloud Shell's current project)
#     REGION      default us-central1, where Google's free allowances all apply
#     KILL_AT     month's cost, in the billing account's currency, at which billing is
#                 switched off (default 1, so ₹1 or $1)
#     NEW_ADDRESS set to 1 to give the connector a new secret address (if the old one leaked)
#
# Safe to run again: it keeps the connector's address and only changes what is missing.
# See docs/cloud-run.md for the step-by-step guide.

set -Eeuo pipefail

PROJECT_ID="${PROJECT_ID:-$(gcloud config get-value project 2>/dev/null || true)}"
REGION="${REGION:-us-central1}"
KILL_AT="${KILL_AT:-1}"
SERVICE="indiacode-mcp"
REPO="indiacode"
RUN_SA_NAME="indiacode-run"
BUILD_SA_NAME="indiacode-build"
TOPIC="billing-alerts"
SUBSCRIPTION="billing-kill-switch"

say() { printf '\n\033[1m== %s\033[0m\n' "$*"; }
fail() { printf '\n\033[31mStopped: %s\033[0m\n' "$*" >&2; exit 1; }
# Any other failure also ends with a "Stopped:" line (once, not again from inside $(...)).
on_error() {
  local line="$1"
  (( BASH_SUBSHELL == 0 )) && printf '\n\033[31mStopped: the step above failed (line %s of the script; see the message above). Running this script again is safe.\033[0m\n' "$line" >&2
  exit 1
}
trap 'on_error $LINENO' ERR
# For the first few minutes after a service is switched on or access is granted, Google can
# refuse requests ("Propagation of the new permission may take a few minutes"). Wait and try
# again, for up to 5 minutes; any other error stops at once.
retry() {
  local out err attempt status
  out="$(mktemp)"; err="$(mktemp)"
  for attempt in $(seq 1 11); do
    # Errors and progress still show as they happen, and are kept in $err to check.
    if "$@" 2>&1 >"$out" | tee "$err" >&2; then status=0; else status=$?; fi
    if (( status == 0 )); then cat "$out"; rm -f "$out" "$err"; return 0; fi
    if (( attempt == 11 )) || ! grep -qiE 'propagat|serviceusage|SERVICE_DISABLED|has not been used in project|it is disabled' "$err"; then
      cat "$out"; rm -f "$out" "$err"; return "$status"
    fi
    printf 'Google is still switching things on for this project. Trying again in 30 seconds (%s of 10).\n' "$attempt" >&2
    sleep "${RETRY_WAIT:-30}"
  done
}

[[ -f Dockerfile && -f deploy/cloudbuild.yaml ]] || fail "run this from the indiacode-mcp folder (cd indiacode-mcp)."
[[ -n "$PROJECT_ID" ]] || fail "no project chosen. Run: gcloud config set project YOUR_PROJECT_ID"
gcloud config set project "$PROJECT_ID" >/dev/null

say "1/9 Checking the project and its billing account"
BILLING_ACCOUNT="$(gcloud billing projects describe "$PROJECT_ID" --format='value(billingAccountName)' 2>/dev/null || true)"
BILLING_ACCOUNT="${BILLING_ACCOUNT#billingAccounts/}"
[[ -n "$BILLING_ACCOUNT" ]] || fail "project $PROJECT_ID has no billing account linked. Link one in the console (Billing > Link a billing account) and run this again."
CURRENCY="$(gcloud billing accounts describe "$BILLING_ACCOUNT" --format='value(currencyCode)' 2>/dev/null || true)"
[[ -n "$CURRENCY" ]] || fail "could not read the billing account's currency. You need Billing Account Administrator on it."
PROJECT_NUMBER="$(gcloud projects describe "$PROJECT_ID" --format='value(projectNumber)')"
RUN_SA="$RUN_SA_NAME@$PROJECT_ID.iam.gserviceaccount.com"
BUILD_SA="$BUILD_SA_NAME@$PROJECT_ID.iam.gserviceaccount.com"
BUCKET="$PROJECT_ID-indiacode-staging"
echo "Project $PROJECT_ID, region $REGION, billing account $BILLING_ACCOUNT ($CURRENCY)."
echo "Billing will be switched off if this month's cost reaches $KILL_AT $CURRENCY."

say "2/9 Turning on the Google Cloud services it uses"
gcloud services enable run.googleapis.com cloudbuild.googleapis.com artifactregistry.googleapis.com \
  pubsub.googleapis.com billingbudgets.googleapis.com cloudbilling.googleapis.com \
  iam.googleapis.com cloudresourcemanager.googleapis.com storage.googleapis.com

say "3/9 Creating two service accounts with only the access they need"
for sa in "$RUN_SA_NAME:India Code connector" "$BUILD_SA_NAME:India Code connector build"; do
  name="${sa%%:*}"
  gcloud iam service-accounts describe "$name@$PROJECT_ID.iam.gserviceaccount.com" >/dev/null 2>&1 ||
    gcloud iam service-accounts create "$name" --display-name="${sa#*:}"
done
for _ in $(seq 1 12); do  # new service accounts take a few seconds to become usable
  gcloud iam service-accounts describe "$BUILD_SA" >/dev/null 2>&1 && break; sleep 5
done
bind() { gcloud projects add-iam-policy-binding "$PROJECT_ID" --member="serviceAccount:$1" --role="$2" --condition=None >/dev/null; }
# The connector may switch billing off for this project (the kill switch) and nothing else.
bind "$RUN_SA" roles/billing.projectManager
bind "$RUN_SA" roles/browser
gcloud billing accounts add-iam-policy-binding "$BILLING_ACCOUNT" \
  --member="serviceAccount:$RUN_SA" --role=roles/billing.viewer >/dev/null
# The build may push images and write logs.
bind "$BUILD_SA" roles/artifactregistry.writer
bind "$BUILD_SA" roles/logging.logWriter

say "4/9 Image storage that keeps only the 2 newest images (free up to 0.5 GB)"
gcloud artifacts repositories describe "$REPO" --location="$REGION" >/dev/null 2>&1 ||
  retry gcloud artifacts repositories create "$REPO" --repository-format=docker --location="$REGION" \
    --description="India Code connector images"
POLICY="$(mktemp)"
cat > "$POLICY" <<'JSON'
[
  {"name": "keep-2-newest", "action": {"type": "Keep"}, "mostRecentVersions": {"keepCount": 2}},
  {"name": "delete-the-rest", "action": {"type": "Delete"}, "condition": {"tagState": "ANY"}}
]
JSON
gcloud artifacts repositories set-cleanup-policies "$REPO" --location="$REGION" --policy="$POLICY" --no-dry-run >/dev/null
rm -f "$POLICY"

say "5/9 Building the image (about 3 minutes; free up to 2,500 build-minutes a month)"
gcloud storage buckets describe "gs://$BUCKET" >/dev/null 2>&1 ||
  retry gcloud storage buckets create "gs://$BUCKET" --location="$REGION" --uniform-bucket-level-access
LIFECYCLE="$(mktemp)"
echo '{"rule": [{"action": {"type": "Delete"}, "condition": {"age": 1}}]}' > "$LIFECYCLE"
gcloud storage buckets update "gs://$BUCKET" --lifecycle-file="$LIFECYCLE" >/dev/null
rm -f "$LIFECYCLE"
gcloud storage buckets add-iam-policy-binding "gs://$BUCKET" \
  --member="serviceAccount:$BUILD_SA" --role=roles/storage.objectViewer >/dev/null
IMAGE="$REGION-docker.pkg.dev/$PROJECT_ID/$REPO/server:$(date +%Y%m%d-%H%M%S)"
BUILD_ID="$(retry gcloud builds submit . --config=deploy/cloudbuild.yaml --region="$REGION" \
  --service-account="projects/$PROJECT_ID/serviceAccounts/$BUILD_SA" \
  --gcs-source-staging-dir="gs://$BUCKET/source" \
  --substitutions="_IMAGE=$IMAGE" --async --format='value(id)')"
echo "Build $BUILD_ID started."
while :; do
  STATUS="$(retry gcloud builds describe "$BUILD_ID" --region="$REGION" --format='value(status)')"
  case "$STATUS" in
    SUCCESS) echo "Build finished."; break ;;
    QUEUED|WORKING|PENDING) printf '.'; sleep 10 ;;
    *) fail "build $STATUS. See https://console.cloud.google.com/cloud-build/builds;region=$REGION/$BUILD_ID?project=$PROJECT_ID" ;;
  esac
done

say "6/9 Deploying to Cloud Run with hard limits"
# Keep the secret paths of an earlier deployment so the connector's address doesn't change.
EXISTING_ENV="$(gcloud run services describe "$SERVICE" --region="$REGION" --format=json 2>/dev/null || echo '{}')"
read_env() {
  python3 -c 'import json,sys
d=json.loads(sys.stdin.read() or "{}")
for c in d.get("spec",{}).get("template",{}).get("spec",{}).get("containers",[]):
    for e in c.get("env",[]):
        if e.get("name")==sys.argv[1]: print(e.get("value","")); sys.exit()' "$1" <<<"$EXISTING_ENV"
}
token() { python3 -c 'import secrets; print(secrets.token_urlsafe(18))'; }
MCP_PATH="$(read_env MCP_PATH)"
[[ "${NEW_ADDRESS:-}" == 1 ]] && MCP_PATH=""   # NEW_ADDRESS=1 gives the connector a new secret address
MCP_PATH="${MCP_PATH:-/mcp-$(token)}"
KILL_PATH="$(read_env BILLING_KILL_SWITCH_PATH)"; KILL_PATH="${KILL_PATH:-/billing-$(token)}"
# Limits: one instance at most, no idle instances, CPU billed only while answering a request,
# no extra start-up CPU. 1 vCPU with 2 GiB uses the free CPU and memory allowances at the
# same rate, so the extra memory costs nothing and leaves room for OCR.
retry gcloud run deploy "$SERVICE" --image="$IMAGE" --region="$REGION" \
  --service-account="$RUN_SA" --allow-unauthenticated \
  --max=1 --min=0 --cpu=1 --memory=2Gi --concurrency=8 --timeout=300 \
  --cpu-throttling --no-cpu-boost \
  --set-env-vars="^@^MCP_PATH=$MCP_PATH@BILLING_KILL_SWITCH_PATH=$KILL_PATH@BILLING_KILL_AT=$KILL_AT@INDIACODE_CACHE_DIR=/tmp/indiacode-cache@INDIACODE_CACHE_MAX_MB=200@INDIACODE_OCR_WORKERS=1@INDIACODE_OCR_MAX_PAGES=30@INDIACODE_MAX_PDF_MB=80"
URL="$(gcloud run services describe "$SERVICE" --region="$REGION" --format='value(status.url)')"

say "7/9 Connecting budget alerts to the kill switch"
gcloud pubsub topics describe "$TOPIC" >/dev/null 2>&1 || retry gcloud pubsub topics create "$TOPIC"
if gcloud pubsub subscriptions describe "$SUBSCRIPTION" >/dev/null 2>&1; then
  gcloud pubsub subscriptions modify-push-config "$SUBSCRIPTION" --push-endpoint="$URL$KILL_PATH"
else
  retry gcloud pubsub subscriptions create "$SUBSCRIPTION" --topic="$TOPIC" --push-endpoint="$URL$KILL_PATH" \
    --ack-deadline=60 --message-retention-duration=1d
fi

say "8/9 Creating the budget ($KILL_AT $CURRENCY a month, this project only)"
BUDGET_NAME="India Code connector: $PROJECT_ID"
BUDGET_ID="$(gcloud billing budgets list --billing-account="$BILLING_ACCOUNT" \
  --filter="displayName=\"$BUDGET_NAME\"" --format='value(name)' 2>/dev/null | head -n1)"
if [[ -n "$BUDGET_ID" ]]; then
  gcloud billing budgets update "$BUDGET_ID" --billing-account="$BILLING_ACCOUNT" \
    --budget-amount="${KILL_AT}${CURRENCY}" >/dev/null
  echo "Budget updated."
else
  # Emails go to the billing account's administrators at 50% and 100%; Pub/Sub messages go
  # to the kill switch several times a day whatever the spend.
  retry gcloud billing budgets create --billing-account="$BILLING_ACCOUNT" --display-name="$BUDGET_NAME" \
    --budget-amount="${KILL_AT}${CURRENCY}" --filter-projects="projects/$PROJECT_NUMBER" \
    --threshold-rule=percent=0.5 --threshold-rule=percent=1.0 \
    --notifications-rule-pubsub-topic="projects/$PROJECT_ID/topics/$TOPIC" >/dev/null
  echo "Budget created."
fi

say "9/9 Checking it works"
sleep 5
INIT='{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-06-18","capabilities":{},"clientInfo":{"name":"deploy-check","version":"1"}}}'
if curl -sf -m 120 -X POST "$URL$MCP_PATH" -H 'Content-Type: application/json' \
     -H 'Accept: application/json, text/event-stream' -d "$INIT" | grep -q '"India Code"'; then
  echo "Connector answers."
else
  fail "the connector did not answer at $URL$MCP_PATH. Check the logs: gcloud run services logs read $SERVICE --region=$REGION"
fi
CALL='{"jsonrpc":"2.0","id":2,"method":"tools/call","params":{"name":"get_section","arguments":{"act":"AC_CEN_3_20_00035_187209_1523268996428","section":"10"}}}'
if curl -sf -m 120 -X POST "$URL$MCP_PATH" -H 'Content-Type: application/json' \
     -H 'Accept: application/json, text/event-stream' -d "$CALL" | grep -q 'All agreements are contracts'; then
  echo "It can reach India Code (read section 10 of the Indian Contract Act)."
else
  echo "WARNING: the connector is up but could not read from indiacode.gov.in. India Code may be down;"
  echo "try again later. If it keeps failing, India Code may be refusing Google's $REGION servers."
fi
FAKE="$(python3 -c 'import base64,json; print(json.dumps({"message":{"data":base64.b64encode(json.dumps({"costAmount":0,"budgetAmount":1,"currencyCode":"X"}).encode()).decode()}}))')"
if curl -sf -m 60 -X POST "$URL$KILL_PATH" -H 'Content-Type: application/json' -d "$FAKE" | grep -q '"action":"none"'; then
  echo "Kill switch answers (a test alert with zero cost was correctly ignored)."
else
  fail "the kill switch did not answer at $URL$KILL_PATH."
fi
if curl -s -o /dev/null -w '%{http_code}' -m 30 -X POST "$URL/mcp" | grep -q 404; then
  echo "The plain /mcp address is closed, as intended."
fi

cat <<EOF

Done. Add this address in claude.ai (Settings > Connectors > Add custom connector):

    $URL$MCP_PATH

Treat it like a password: anyone with it can use the connector (and the free allowance).

Safeguards in place:
  - At most 1 instance, none kept running when idle, CPU billed only during requests.
  - Images: only the 2 newest are kept. Build uploads are deleted after a day.
  - Budget of $KILL_AT $CURRENCY a month on this project, with emails at 50% and 100%.
  - If this month's cost reaches $KILL_AT $CURRENCY, the connector switches billing off for
    project $PROJECT_ID, which stops everything in it. Google's billing figures can lag by
    hours, so a small amount above the limit is possible before it acts.
EOF
