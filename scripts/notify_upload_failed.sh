#!/usr/bin/env bash
# Posts the "website upload failed" alert, or with --test a labelled sample.
#
# Private alerts channel ONLY (SLACK_ALERTS_WEBHOOK_URL). Unlike
# notify_run_failed.sh there is deliberately no fallback to the main channel:
# if the secret is missing this step fails instead. The message is a fixed
# sentence, an optional mention and a link to the run - nothing from the logs.
set -uo pipefail

if [ -z "${SLACK_ALERTS_WEBHOOK_URL:-}" ]; then
  echo "::error::SLACK_ALERTS_WEBHOOK_URL is not set - no alert was sent (this alert never goes to the main channel)"
  exit 1
fi

mention=""
if [[ "${SLACK_ALERT_USER_ID:-}" =~ ^[UW][A-Z0-9]{6,}$ ]]; then
  mention="<@${SLACK_ALERT_USER_ID}> "
fi

run_url="${RUN_URL:-https://github.com}"
if [ "${1:-}" = "--test" ]; then
  text="${mention}:white_check_mark: *TEST* - this is how the \"website upload failed\" alert will look and where it will land. Nothing is wrong. <$run_url|This test run>"
else
  text="${mention}:warning: The firmware tracker upload to SiteGround failed - that copy of the site may be out of date. <$run_url|View the run>"
fi

if curl -sSf -X POST --max-time 10 -H 'Content-type: application/json' \
     --data "$(jq -n --arg text "$text" '{text: $text}')" "$SLACK_ALERTS_WEBHOOK_URL"; then
  echo
  echo "Slack notification posted."
else
  echo "::error::Slack alert could not be sent"
  exit 1
fi
