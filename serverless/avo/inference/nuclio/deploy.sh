#!/usr/bin/env bash
# Deploy an AVO inference nuclio function for one trained model.
#
# Usage: ./deploy.sh <model_id> <run_id> <task_type> [gpu|cpu] [ckpt_file] [model_name] [mode]
#   model_id   - ModelVersionModel.id (the registered model UUID)
#   run_id     - training run id; the .pt is at /data/checkpoints/<run_id>/<ckpt_file>
#   task_type  - det | seg | cls | pose
#   gpu|cpu    - GPU (function-gpu.yaml) or CPU (function.yaml). Default: cpu
#   ckpt_file  - checkpoint filename under /data/checkpoints/<run_id>/. Default: best.pt
#   model_name - display name for the CVAT model list (optional). Default: AVO <model_id>
#   mode       - detector (default) | interactor. interactor deploys function-interactor.yaml
#               (type: interactor, click-selects the INTERACT_CLASS polygon). The function
#               is named avo-infer-interactor-<model_id> so it coexists with the detector.
#
# The detector function is named avo-infer-<model_id> and invoked by the backend at
# POST /api/models/<model_id>/predict via the nuclio gateway. It also appears
# in CVAT's serverless model list (project=cvat) so it can be used for
# auto-annotation — the function.yaml `spec` annotation is generated HERE from
# the checkpoint's class names so CVAT can map detections to task labels.
#
# ARM64 host (GB10): requires the custom arm64 nuctl + onbuild image per
# cvat/.tasks/nuclio_arm64_deployment_guide.md. Verify `nuctl version` shows
# Arch: arm64 before deploying.
set -eu

MODEL_ID=${1:?usage: $0 <model_id> <run_id> <task_type> [gpu|cpu] [ckpt_file] [model_name] [mode]}
RUN_ID=${2:?missing run_id}
TASK_TYPE=${3:?missing task_type (det|seg|cls|pose)}
GPU=${4:-cpu}
CKPT_FILE=${5:-best.pt}
MODEL_NAME=${6:-AVO ${MODEL_ID}}
MODE=${7:-detector}

SCRIPT_DIR="$( cd "$( dirname "${BASH_SOURCE[0]}" )" >/dev/null 2>&1 && pwd )"
NUCLIO_DIR="$SCRIPT_DIR"

# The host DATA_PATH is mounted into the function at /data. The checkpoint the
# function loads is /data/checkpoints/<run_id>/<ckpt_file>; on the HOST it lives
# under the data root. nuctl's --volume needs the HOST path (docker bind mount),
# so prefer AVO_HOST_DATA_PATH (the host-side data root, injected when this runs
# inside a container). Fall back to AVO_DATA_PATH (a host path when run on the
# host directly) then the default.
HOST_DATA_ROOT="${AVO_HOST_DATA_PATH:-${AVO_DATA_PATH:-/home/spark/.aeirobot_vision_ops/data}}"
HOST_CKPT="${HOST_DATA_ROOT}/checkpoints/${RUN_ID}/${CKPT_FILE}"
FUNC_MODEL_PATH="/data/checkpoints/${RUN_ID}/${CKPT_FILE}"

# When deploy.sh runs INSIDE a container (backend), AVO_HOST_DATA_PATH is the
# host path (not mounted here) while AVO_DATA_PATH is the in-container mount
# (/data). HOST_CKPT (host path) is absent in the container, so the RF-DETR
# probe below would skip and leave a CPU deploy → rfdetr crash. Resolve a
# probe path that's readable from wherever this runs: prefer HOST_CKPT, fall
# back to the in-container AVO_DATA_PATH mount.
PROBE_CKPT="$HOST_CKPT"
if [ ! -f "$PROBE_CKPT" ] && [ -n "${AVO_DATA_PATH:-}" ]; then
  ALT="${AVO_DATA_PATH}/checkpoints/${RUN_ID}/${CKPT_FILE}"
  [ -f "$ALT" ] && PROBE_CKPT="$ALT"
fi

if [ ! -f "$HOST_CKPT" ]; then
  echo "WARNING: $HOST_CKPT not found on this host — nuctl --volume needs the host path." >&2
  echo "         (harmless if running inside a container; the function mounts /data itself.)" >&2
fi

# RF-DETR checkpoints require the `rfdetr` package, which is only installed in
# the GPU base image (avo.infer.gpu). The CPU base image (avo.infer.ultralytics)
# has ultralytics only — deploying an RF-DETR checkpoint to CPU crashes at
# cold start with `ModuleNotFoundError: No module named 'rfdetr'` and the
# function goes unhealthy (crash loop). Probe the checkpoint: if it's RF-DETR,
# force GPU regardless of the requested mode.
if [ "$GPU" != "gpu" ] && [ -f "$PROBE_CKPT" ]; then
  if python3 - "$PROBE_CKPT" <<'PY' 2>/dev/null
import sys, torch
try:
    ckpt = torch.load(sys.argv[1], map_location="cpu", weights_only=False)
    name = ckpt.get("model_name") if isinstance(ckpt, dict) else None
    if isinstance(name, str) and name.startswith("RFDETR"):
        sys.exit(0)  # is RF-DETR
except Exception:
    pass
sys.exit(1)  # not RF-DETR
PY
  then
    echo "NOTE: checkpoint is RF-DETR — forcing GPU (CPU image lacks rfdetr)." >&2
    GPU="gpu"
  fi
fi

FILE="$NUCLIO_DIR/function.yaml"
if [ "$GPU" = "gpu" ]; then
  FILE="$NUCLIO_DIR/function-gpu.yaml"
fi
# Interactor mode: separate manifest + function name suffix so it coexists with
# the detector function for the same model.
FUNC_SUFFIX=""
if [ "$MODE" = "interactor" ]; then
  FILE="$NUCLIO_DIR/function-interactor.yaml"
  FUNC_SUFFIX="-interactor"
fi

# ---- generate the CVAT `spec` annotation from the checkpoint's class names ----
# CVAT requires a non-empty spec to map the function's detections to task
# labels; an empty spec (function.yaml default '[]') makes CVAT drop every
# detection. We read the class list from the checkpoint (ultralytics
# model.names dict or RF-DETR args.class_names list) and build:
#   [{"id": 0, "name": "person", "type": "rectangle"}, ...]
# type is "polygon" for seg models, "rectangle" otherwise.
# Interactor mode skips this — its manifest has spec:'[]' (interactors don't
# map labels) and the selectable class is fixed by INTERACT_CLASS env.
SPEC_JSON="[]"
if [ "$MODE" != "interactor" ]; then
  SPEC_TYPE="rectangle"
  if [ "$TASK_TYPE" = "seg" ]; then
    SPEC_TYPE="polygon"
  fi

  SPEC_JSON=$(python3 - "$PROBE_CKPT" "$SPEC_TYPE" <<'PY' 2>/dev/null || echo "[]"
import json, sys
try:
    import torch
    ckpt = torch.load(sys.argv[1], map_location="cpu", weights_only=False)
except Exception:
    print("[]"); sys.exit(0)
names = None
if isinstance(ckpt, dict):
    # ultralytics: model.names (a dict {int:str}) lives under the "model" obj,
    # but the saved checkpoint often carries it at top-level too.
    m = ckpt.get("model")
    if hasattr(m, "names") and m.names:
        names = m.names
    if not names:
        names = ckpt.get("names")
    # RF-DETR: class_names under args
    if not names:
        args = ckpt.get("args", {})
        cn = args.get("class_names")
        if cn:
            names = {i: n for i, n in enumerate(cn)}
if not names:
    print("[]"); sys.exit(0)
items = []
if isinstance(names, dict):
    for k, v in sorted(names.items(), key=lambda kv: int(kv[0]) if str(kv[0]).isdigit() else kv[0]):
        items.append({"id": int(k) if str(k).isdigit() else len(items), "name": str(v), "type": sys.argv[2]})
elif isinstance(names, (list, tuple)):
    for i, n in enumerate(names):
        items.append({"id": i, "name": str(n), "type": sys.argv[2]})
print(json.dumps(items))
PY
)
fi

echo "Deploying avo-infer${FUNC_SUFFIX}-${MODEL_ID} (${TASK_TYPE}, ${GPU}, ${MODE}) from ${FILE}"
echo "  spec: ${SPEC_JSON}"

# nuctl's --annotations flag is comma-separated (ant1=val1,ant2=val2), but the
# spec JSON itself contains commas — so we can't pass it inline. Instead, write
# a per-deploy function.yaml copy with the spec + name annotations patched in,
# and deploy from that. The base file (function.yaml / function-gpu.yaml) is
# the template; we substitute the `spec: '[]'` and `name:` annotation lines.
# Write the copy to /tmp (not NUCLIO_DIR) so it works even when the deploy.sh
# dir is mounted read-only (the backend mounts it :ro).
DEPLOY_FILE=$(mktemp -p /tmp deploy_XXXXXX.yaml)
cp "$FILE" "$DEPLOY_FILE"
python3 - "$DEPLOY_FILE" "$SPEC_JSON" "$MODEL_NAME" <<'PY'
import json, re, sys
path, spec_json, model_name = sys.argv[1], sys.argv[2], sys.argv[3]
text = open(path).read()
# Replace the spec annotation value. The base file has `spec: '[]'` (or a
# multi-line block); normalize to a single-line JSON string literal. nuclio
# parses annotations as string→string, so the spec MUST be a quoted YAML
# string (a JSON array here would fail to unmarshal into Go's string field).
spec_str = json.dumps(json.dumps(json.loads(spec_json)))  # double-encode: YAML string of a JSON string
text = re.sub(r"(annotations:\s*\n(?:\s+\S+:.*\n)*?\s+)spec:\s*.*",
              lambda m: m.group(1) + "spec: " + spec_str,
              text, count=1, flags=re.MULTILINE)
# Replace the display name annotation.
text = re.sub(r"(\n\s+)name:\s+AVO Inference.*",
              lambda m: m.group(1) + "name: " + json.dumps(model_name),
              text, count=1)
# NOTE: the `build:` block stays — nuctl rebuilds on each deploy, but docker
# build cache makes subsequent builds fast (the torch/ultralytics layers are
# cached after the first build). Do NOT `docker builder prune` or builds will
# re-download torch (~2GB) and time out. The first deploy after a prune is slow.
open(path, "w").write(text)
PY

nuctl deploy "avo-infer${FUNC_SUFFIX}-${MODEL_ID}" \
  --project-name cvat \
  --path "$NUCLIO_DIR" --file "$DEPLOY_FILE" \
  --platform local \
  --no-pull \
  --platform-config '{"attributes":{"network":"cvat_cvat"}}' \
  --volume "${HOST_DATA_ROOT}:/data" \
  --env "MODEL_PATH=${FUNC_MODEL_PATH}" \
  --env "TASK_TYPE=${TASK_TYPE}" \
  --env "CONFIDENCE_THRESHOLD=0.25"

rm -f "$DEPLOY_FILE"

echo "Deployed. Invoke via backend: POST /api/models/${MODEL_ID}/predict"
nuctl get function --platform local
