"""AVO inference nuclio function entrypoint.

Two modes, dispatched by the request body:

DETECTOR (default) — ``{"image": <b64>, "threshold": <float>}`` → a JSON FLAT
LIST of per-detection dicts (the CVAT serverless detector protocol):
    [{"confidence": float, "label": str, "points": [x1,y1,x2,y2,...],
      "type": "rectangle"|"polygon"|"pose"|"classification",
      "keypoints": [[x,y,vis], ...], "class_id": int}]

INTERACTOR — ``{"image": <b64>, "pos_points": [[x,y],...], "neg_points": [...],
"obj_bbox": <rect|null>}`` → a CVAT interactor response:
    {"mask": [[0/1,...]...], "bounds": [xtl,ytl,xbr,ybr]}
The AVO seg model is class-detection-segmentation (not point-prompted like
SAM), so the interactor runs the whole-image seg, filters to the INTERACT_CLASS
env (default "line"), and returns the polygon/mask containing the first positive
click (point-in-polygon). A click outside every detected instance yields an
empty mask (no SAM-style mask-from-nothing).
"""
import base64
import io
import json
import os

import numpy as np
from model_handler import ModelHandler
from PIL import Image


def init_context(context):
    context.logger.info("Init AVO inference context...  0%")

    model_path = os.environ.get("MODEL_PATH", "/opt/nuclio/best.pt")
    task_type = os.environ.get("TASK_TYPE", "det")
    default_threshold = float(os.environ.get("CONFIDENCE_THRESHOLD", "0.25"))

    model = ModelHandler(model_path, task_type, default_threshold)
    context.user_data.model = model
    context.user_data.default_threshold = default_threshold
    # The class the interactor selects on click (the field line). Must match a
    # name in the checkpoint's class list.
    context.user_data.interact_class = os.environ.get("INTERACT_CLASS", "line")

    context.logger.info("Init AVO inference context...100% (model=%s task=%s interact=%s)",
                        model_path, task_type, context.user_data.interact_class)


def _decode_image(data):
    image_b64 = data["image"]
    buf = io.BytesIO(base64.b64decode(image_b64))
    return Image.open(buf).convert("RGB")


def _interactor_response(model, image, data, interact_class, threshold, logger=None):
    """Run whole-image seg, pick the `interact_class` polygons containing ANY
    positive click (and NOT containing a negative click), return the UNION mask.

    The AVO seg model is class-detection-segmentation (not point-prompted), so
    multi-click interaction works by selecting every detected instance that a
    positive click falls inside — clicking several lines selects each. Negative
    clicks exclude the instance they land in. This is "click-selects-instance",
    not SAM-style refinement: a click outside every detected instance adds
    nothing.
    """
    import cv2

    pos_points = data.get("pos_points") or []
    neg_points = data.get("neg_points") or []
    if not pos_points:
        if logger:
            logger.info("interactor: no pos_points")
        return {"mask": []}

    dets = model.infer(image, threshold)
    # Filter to the target class; only polygons (seg) are selectable.
    cands = [d for d in dets if d.get("type") == "polygon"
             and str(d.get("label", "")).lower() == interact_class.lower()]
    if logger:
        logger.info("interactor: pos=%d neg=%d cands=%d class=%s total_dets=%d",
                    len(pos_points), len(neg_points), len(cands), interact_class, len(dets))

    def _contains(d, x, y):
        pts = d.get("points", [])
        if len(pts) < 6:
            return False
        contour = np.array(pts, dtype=np.float32).reshape(-1, 1, 2)
        return cv2.pointPolygonTest(contour, (x, y), False) >= 0

    # An instance is selected if any positive click is inside it AND no negative
    # click is inside it. Negative clicks deselect the instance they hit.
    chosen = []
    for d in cands:
        if not any(_contains(d, float(p[0]), float(p[1])) for p in pos_points):
            continue
        if any(_contains(d, float(p[0]), float(p[1])) for p in neg_points):
            continue
        chosen.append(d)

    if not chosen:
        if logger:
            logger.info("interactor: no polygon contains a positive click")
        return {"mask": []}

    # Rasterize the UNION of chosen polygons to a full-image 0/1 mask. Return
    # mask only (no bounds) — like SAM2, CVAT derives the bbox from the mask
    # dimensions and uses left=0/top=0, so the mask must be in absolute image
    # coords. Sending bounds would make CVAT add a (left,top) offset on top
    # of the already-absolute mask → double offset → wrong location.
    w, h = image.size
    mask = np.zeros((h, w), dtype=np.uint8)
    for d in chosen:
        poly = np.array(d["points"], dtype=np.int32).reshape(-1, 1, 2)
        cv2.fillPoly(mask, [poly], 1)

    # CVAT's receivePointsFromMask only takes the FIRST contour (polygons[0]),
    # so a multi-line union would show just one line. Morphologically close the
    # mask so nearby selected lines merge into a single connected region → one
    # contour that CVAT will render. Lines far apart stay separate (CVAT shows
    # the largest); this is the best the single-mask interactor protocol allows.
    if len(chosen) > 1:
        kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (15, 15))
        mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, kernel)

    if logger:
        logger.info("interactor: chosen %d polygon(s) mask=%dx%d", len(chosen), w, h)
    return {"mask": mask.tolist()}


def handler(context, event):
    try:
        data = event.body
        if isinstance(data, (bytes, bytearray)):
            data = json.loads(data)

        image = _decode_image(data)
        threshold = float(data.get("threshold", context.user_data.default_threshold))

        # Interactor mode: CVAT sends pos_points/neg_points. Detector mode: just image.
        if data.get("pos_points") is not None:
            result = _interactor_response(
                context.user_data.model, image, data,
                context.user_data.interact_class, threshold,
                logger=context.logger,
            )
        else:
            result = context.user_data.model.infer(image, threshold)

        return context.Response(
            body=json.dumps(result),
            headers={},
            content_type="application/json",
            status_code=200,
        )
    except Exception as exc:  # noqa: BLE001 - surface error to caller
        context.logger.error("AVO inference failed: %s", exc)
        return context.Response(
            body=json.dumps({"error": str(exc)}),
            headers={},
            content_type="application/json",
            status_code=500,
        )
