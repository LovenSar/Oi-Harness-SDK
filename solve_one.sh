#!/bin/bash
# binshao/solve_one.sh <CHALLENGE_ID> [TIMEOUT]
# 执行原语：起实例 → 附件预取 → task.json 合成 → champion 容器 → 释放实例。
# 平台凭据仅由可信 launcher 使用；solver 只收到限时、限任务的代理令牌。
# CHAMPION_MAX_TURNS 由网关按 tier 预算设置并穿透到容器。
set -euo pipefail
umask 077
CHAL=${1:?challenge_id required}
CHAL_TIMEOUT=${2:-1500}
LAUNCHER_DIR=$(cd "$(dirname "$0")" && pwd)

CID="${CORTEX_COMPETITION:?}"
BASE="${CTFY_PLATFORM_URL:-https://ctfy.tsinghua.edu.cn}"
RUNDIR="${CORTEX_RUN_DIR:-${CORTEX_RUNS_DIR:-$HOME/champion-runs}/$CHAL}"
TOK="${CTFY_TOKEN:?}"

[[ "$CHAL" =~ ^[A-Za-z0-9_-][A-Za-z0-9._-]{0,119}$ ]] || { echo 'invalid challenge ID'; exit 2; }
[[ "$CHAL_TIMEOUT" =~ ^[0-9]+$ ]] || { echo 'invalid timeout'; exit 2; }
[[ "$CID" =~ ^[A-Za-z0-9._-]{1,120}$ ]] || { echo 'invalid competition ID'; exit 2; }
api() {
    PYTHONPATH="$LAUNCHER_DIR" timeout --signal=TERM --kill-after=2 65 python3 - "$@" <<'PYEOF'
import json, os, sys
from http_support import request_json
from runtime_support import redact
try:
    method, url = sys.argv[1:3]
    body = json.loads(sys.argv[3]) if len(sys.argv) > 3 else None
    data = request_json(url, os.environ['CTFY_TOKEN'], method, body, timeout=60, maximum=2 * 1024 * 1024)
    print(json.dumps(data, ensure_ascii=False))
except Exception as exc:
    print('Platform request failed: ' + redact(str(exc))[:300], file=sys.stderr)
    sys.exit(1)
PYEOF
}
IID=""
CONTAINER="ctfy-${CHAL}-$$"
cleanup() {
    rc=$?
    trap - EXIT INT TERM
    timeout --signal=TERM --kill-after=2 10 docker rm -f "$CONTAINER" >/dev/null 2>&1 || true
    if [ -n "$IID" ]; then
        if api DELETE "$BASE/api/v1/instances/$IID" >/dev/null 2>&1; then
            if [ -n "${CORTEX_INSTANCE_RECORD:-}" ]; then rm -f "$CORTEX_INSTANCE_RECORD"; fi
        fi
    fi
    exit "$rc"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

echo "[solve-one] $CHAL start $(date +%H:%M:%S)"

mkdir -p "$RUNDIR/attachments"
chmod 755 "$RUNDIR" "$RUNDIR/attachments"
export PYTHONUTF8=1
api GET "$BASE/api/v1/challenges/$CHAL?competition_id=$CID" > "$RUNDIR/challenge_detail.json"

LAUNCH=$(api POST "$BASE/api/v1/instances" "{\"challenge_id\":\"$CHAL\",\"competition_id\":\"$CID\"}") || LAUNCH='{"error":"launch request failed"}'
LAUNCHED_IID=$(echo "$LAUNCH" | python3 -c "
import json, sys
try:
    print(json.load(sys.stdin).get('id', ''))
except Exception:
    print('')" 2>/dev/null)
if [ -z "$LAUNCHED_IID" ]; then
    DETAIL=$(echo "$LAUNCH" | head -c 200)
    echo "[solve-one] LAUNCH_FAILED: $DETAIL"
    CHAL="$CHAL" DETAIL="$DETAIL" python3 - <<'PYEOF'
import json, os
print("SOLVE_RESULT " + json.dumps(
    {"challenge_id": os.environ["CHAL"], "state": "launch_failed",
     "detail": os.environ["DETAIL"][:200]}, ensure_ascii=False))
PYEOF
    exit 1
fi
[[ "$LAUNCHED_IID" =~ ^[A-Za-z0-9_-][A-Za-z0-9._-]{0,119}$ ]] || { echo 'invalid instance ID'; exit 1; }
IID="$LAUNCHED_IID"
echo "[solve-one] instance=$IID"
if [ -n "${CORTEX_INSTANCE_RECORD:-}" ]; then
    VERIFY_INSTANCE_ID="$IID" PYTHONPATH="$LAUNCHER_DIR" python3 - <<'PYEOF'
import os
from runtime_support import atomic_json
atomic_json(os.environ['CORTEX_INSTANCE_RECORD'], {'instance_id': os.environ['VERIFY_INSTANCE_ID']})
PYEOF
fi

STATUS=""
for _ in $(seq 1 30); do
    ST=$(api GET "$BASE/api/v1/instances/$IID/status")
    STATUS=$(echo "$ST" | python3 -c "
import json, sys
try:
    print(json.load(sys.stdin).get('status', ''))
except Exception:
    print('')" 2>/dev/null)
    case "$STATUS" in ready|running|error) break ;; esac
    sleep 4
done
if [ "$STATUS" != ready ] && [ "$STATUS" != running ]; then echo "instance failed to become ready"; exit 1; fi
echo "$ST" > "$RUNDIR/instance_status.json"
echo "[solve-one] status=$STATUS"

TOK="$TOK" CID="$CID" CHAL="$CHAL" RUNDIR="$RUNDIR" PYTHONPATH="$LAUNCHER_DIR" python3 - <<'PYEOF'
import os
from pathlib import Path
from launcher_support import download_attachments
from runtime_support import read_artifact, atomic_json

root=Path(os.environ['RUNDIR'])
detail=read_artifact(root/'challenge_detail.json')
downloads=download_attachments(os.environ['CHAL'],detail.get('attachments') or [],root/'attachments',
    os.environ.get('CTFY_PLATFORM_URL','https://ctfy.tsinghua.edu.cn'),os.environ['TOK'],os.environ['CID'])
atomic_json(root/'attachment_downloads.json',{'downloads':downloads})
for item in downloads:
    if item['status']!='downloaded':
        print('[solve-one] attachment:',item.get('error') or item.get('reason'))
PYEOF

TOK="$TOK" IID="$IID" CID="$CID" RUNDIR="$RUNDIR" python3 - <<'PYEOF'
import json, os

d = json.load(open(os.environ["RUNDIR"] + "/challenge_detail.json"))
status = json.load(open(os.environ["RUNDIR"] + "/instance_status.json"))
task = {
    "schema_version": 3,
    "run_mode": "qa" if d.get("is_qa_only") else "instance",
    "target_instance": os.environ["IID"],
    "attack_surface": status.get("attack_surface") or {"services": status.get("services") or []},
    "competition_id": os.environ["CID"],
    "challenge": {
        "id": d.get("id"), "name": d.get("name"), "category": d.get("category"),
        "tags": d.get("tags") or [], "description": d.get("description") or "",
        "difficulty": d.get("difficulty"),
    },
    "questions": [{"id": q.get("id"), "prompt": q.get("prompt") or q.get("text") or ""}
                  for q in (d.get("questions") or []) if isinstance(q, dict)],
    "attachments": [a for a in (d.get("attachments") or [])][:20],
}
open(os.environ["RUNDIR"] + "/task.json", "w", encoding="utf-8").write(
    json.dumps(task, ensure_ascii=False, indent=1))
PYEOF

chmod 644 "$RUNDIR"/*.json
RUN_UID=$(id -u)
RUN_GID=$(id -g)
if [ "$RUN_UID" = 0 ]; then
    RUN_UID=1000
    RUN_GID=1000
    chown -R "$RUN_UID:$RUN_GID" "$RUNDIR"
fi
CONTAINER_RC=0
export CORTEX_AGENT_TOKEN CORTEX_AGENT_URL
MOUNT=(--mount "type=bind,source=$RUNDIR,target=/ctfy/work")
if [ -n "${CORTEX_RUNS_VOLUME:-}" ]; then
    SUBPATH=${RUNDIR#"${CORTEX_RUNS_DIR%/}/"}
    MOUNT=(--mount "type=volume,source=$CORTEX_RUNS_VOLUME,target=/ctfy/work,volume-subpath=$SUBPATH")
fi
timeout --signal=TERM --kill-after=10 "$CHAL_TIMEOUT" docker run --pull=never --rm --init \
    --name "$CONTAINER" --label aovs.managed=solver --label "aovs.stack=${CORTEX_STACK_ID:-binshao}" --user "$RUN_UID:$RUN_GID" --cap-drop=ALL \
    --security-opt=no-new-privileges --pids-limit=256 --memory=4g --cpus=2 --read-only \
    --tmpfs /tmp:rw,nosuid,size=256m --tmpfs /home/agent:rw,nosuid,size=256m,uid=1000,gid=1000 \
    --log-driver=none --network "${CORTEX_DOCKER_NETWORK:-binshao_agents}" \
    -e CORTEX_AGENT_TOKEN -e CORTEX_AGENT_URL \
    -e LLM_MAX_TOKENS="$LLM_MAX_TOKENS" \
    -e LLM_TIMEOUT="$LLM_TIMEOUT" \
    -e CTFY_WORK_DIR=/ctfy/work \
    -e CHAMPION_RUNTIME="${CHAMPION_RUNTIME:-core}" \
    -e CHAMPION_EXECUTION_ID="${CORTEX_JOB_ID:-}" \
    -e CHAMPION_MAX_TURNS="${CHAMPION_MAX_TURNS:-50}" \
    "${MOUNT[@]}" \
    "${CHAMPION_IMAGE:-local/binshao-champion:1.0.0-rc1}" < /dev/null > "${CORTEX_AGENT_LOG:?}" 2>&1 || CONTAINER_RC=$?
# 日志落网关拥有的 CORTEX_AGENT_LOG；stdout 只给摘要。
# Solver-owned paths are read by bounded, no-follow artifact readers in the gateway.
RUNDIR="$RUNDIR" CHAL="$CHAL" PYTHONPATH="$LAUNCHER_DIR" python3 - <<'PYEOF'
import json, os
from runtime_support import read_artifact

out = {"challenge_id": os.environ["CHAL"], "run_dir": os.environ["RUNDIR"]}
try:
    out.update(read_artifact(os.path.join(os.environ["RUNDIR"], "result.json")))
except Exception as exc:
    out["state"] = "no_result"
    out["detail"] = str(exc)[:150]
print("SOLVE_RESULT " + json.dumps(out, ensure_ascii=False))
PYEOF
exit "$CONTAINER_RC"
