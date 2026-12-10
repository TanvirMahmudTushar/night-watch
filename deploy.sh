#!/usr/bin/env bash
# Deploy the committed tree (never local secrets) to Azure App Service.
set -euo pipefail
RG=${RG:-nightwatch-rg}
APP=${APP:-nightwatch-bytecity-tmt}
ZIP=$(mktemp -u).zip
git archive --format=zip -o "$ZIP" HEAD
az webapp deploy -g "$RG" -n "$APP" --src-path "$ZIP" --type zip || true
for i in $(seq 1 40); do
  c=$(curl -s -m 20 -o /dev/null -w "%{http_code}" "https://$APP.azurewebsites.net/health" || true)
  echo "health: $c"; [ "$c" = "200" ] && break; sleep 10
done
