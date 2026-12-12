#!/bin/bash
set -euo pipefail
NEW="$1"
echo "PULL=$NEW"
docker pull "$NEW"
docker inspect sida > /tmp/sida_old.json
python3 - <<'PY'
import json
d=json.load(open('/tmp/sida_old.json'))[0]
skip=('PATH=','LANG=','GPG_KEY=','PYTHON_SHA256=','PYTHON_VERSION=')
env=[e for e in d['Config']['Env'] if not e.startswith(skip)]
open('/tmp/sida.env','w').write('\n'.join(env)+'\n')
PY
chmod 600 /tmp/sida.env
docker stop sida >/dev/null
docker rm sida >/dev/null
docker run -d --name sida --restart unless-stopped --network sida-net -p 8000:8000 \
  --env-file /tmp/sida.env -v sida-data:/app/data -v sida-tck:/app/data/tck \
  -l "sida.deploy.tag=$NEW" "$NEW"
rm -f /tmp/sida.env /tmp/sida_old.json
for i in $(seq 1 40); do
  code=$(curl -s -o /dev/null -w '%{http_code}' -m 3 http://127.0.0.1:8000/api/health || true)
  [ "$code" = 200 ] && { echo "HEALTH=200 after ${i}x10s"; break; }
  sleep 10
done
curl -s -m 5 http://127.0.0.1:8000/api/health | head -c 300; echo
docker ps --filter name=^sida$ --format '{{.Names}}:{{.Image}}:{{.Status}}'
