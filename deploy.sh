#!/usr/bin/env bash
# Build a self-contained zip (committed code + Linux wheels in ./vendor, no secrets)
# and deploy it without any server-side build.   usage: APP=<webapp> ./deploy.sh
set -euo pipefail
RG=${RG:-nightwatch-rg}
APP=${APP:-nightwatch-bytecity-tmt}
WORK=$(mktemp -d)
git archive HEAD | tar -x -C "$WORK"
python -m pip install -q --platform manylinux2014_x86_64 --only-binary=:all: --python-version 3.12 \
  --implementation cp --target "$WORK/vendor" -r requirements.txt
(cd "$WORK" && python -c "import shutil; shutil.make_archive('../deploy', 'zip', '.')")
az webapp deploy -g "$RG" -n "$APP" --src-path "$WORK/../deploy.zip" --type zip --async false || true
az webapp restart -g "$RG" -n "$APP"   # no build step means no automatic restart: load the new code
for i in $(seq 1 60); do
  c=$(curl -s -m 20 -o /dev/null -w "%{http_code}" "https://$APP.azurewebsites.net/health" || true)
  echo "health: $c"; [ "$c" = "200" ] && break; sleep 5
done
curl -s "https://$APP.azurewebsites.net/"; echo
