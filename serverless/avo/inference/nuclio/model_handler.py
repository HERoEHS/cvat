"""AVO inference model handler — ultralytics YOLO + RF-DETR.

Loads the full checkpoint (best.pt) once at cold start. Class names are the
ground-truth list from the checkpoint (ultralytics ``model.names`` dict or
RF-DETR ``model.class_names`` list), kept on the handler for the backend's
label fallback.

The handler auto-detects the model family from the checkpoint:
  - RF-DETR: checkpoint has a ``model_name`` key (e.g. "RFDETRSegSmall") →
    uses the ``rfdetr`` package; seg returns bool masks → converted to polygons.
  - ultralytics: otherwise → ``YOLO(path)``; det/seg/cls/pose branches.

Response shape: a FLAT list of detection dicts
``[{"confidence","label","points","type","class_id"}, ...]``. This is the
shape CVAT's serverless protocol expects (it iterates ``for item in response:
item["label"]``); the older ``{"names":..., "detections":...}`` dict made CVAT
iterate the dict keys and raise TypeError. The backend inference router
tolerates both shapes (it reads class names from the model registry as a
fallback when the response is a bare list).
"""
from __future__ import annotations

import logging

logger = logging.getLogger(__name__)

_MAX_POLYGON_POINTS = 200  # cap per-polygon vertex count for body size


def _is_rfdetr_checkpoint(model_path: str) -> str | None:
    """Return the RF-DETR model class name if the checkpoint is RF-DETR, else None."""
    try:
        import torch
        ckpt = torch.load(model_path, map_location="cpu", weights_only=False)
        name = ckpt.get("model_name") if isinstance(ckpt, dict) else None
        if isinstance(name, str) and name.startswith("RFDETR"):
            return name
    except Exception as exc:  # noqa: BLE001
        logger.warning("checkpoint probe failed for %s: %s", model_path, exc)
    return None


class ModelHandler:
    def __init__(self, model_path: str, task_type: str, default_threshold: float = 0.25):
        self.task_type = (task_type or "det").lower()
        self.default_threshold = default_threshold
        self.model_path = model_path
        logger.info("Loading AVO model %s (task=%s)", model_path, self.task_type)

        rfdetr_name = _is_rfdetr_checkpoint(model_path)
        if rfdetr_name:
            self._init_rfdetr(rfdetr_name)
        else:
            self._init_ultralytics()

    # ----- ultralytics -----
    def _init_ultralytics(self):
        from ultralytics import YOLO

        self.family = "ultralytics"
        self.model = YOLO(self.model_path)
        self.names = self.model.names or {}

    # ----- RF-DETR -----
    def _init_rfdetr(self, model_name: str):
        import rfdetr

        self.family = "rfdetr"
        model_cls = getattr(rfdetr, model_name, None)
        if model_cls is None:
            raise RuntimeError(f"rfdetr class {model_name!r} not found in rfdetr package")
        logger.info("RF-DETR model class: %s", model_name)

        # Read num_classes + class_names from the checkpoint so rfdetr builds the
        # model head with the right class count BEFORE loading pretrain_weights
        # (else it defaults to the base config's class count and mismatches).
        num_classes, class_names = self._rfdetr_ckpt_meta()
        kwargs = {"pretrain_weights": self.model_path}
        if num_classes:
            kwargs["num_classes"] = num_classes
        self.model = model_cls(**kwargs)
        # rfdetr class_names is a list[str] (0-indexed); normalize to {int: str}.
        cn = getattr(self.model, "class_names", None) or class_names or []
        self.names = {i: n for i, n in enumerate(cn)}

    def _rfdetr_ckpt_meta(self) -> tuple[int | None, list[str]]:
        """Return (num_classes, class_names) from the RF-DETR checkpoint."""
        try:
            import torch
            ckpt = torch.load(self.model_path, map_location="cpu", weights_only=False)
            args = ckpt.get("args", {}) if isinstance(ckpt, dict) else {}
            cn = args.get("class_names") or []
            nc = args.get("num_classes")
            if not nc and cn:
                nc = len(cn)
            return nc, list(cn)
        except Exception as exc:  # noqa: BLE001
            logger.warning("rfdetr ckpt meta probe failed: %s", exc)
            return None, []

    # ----- dispatch -----
    def infer(self, image, threshold: float):
        if self.family == "rfdetr":
            return self._infer_rfdetr(image, threshold)
        return self._infer_ultralytics(image, threshold)

    # ----- ultralytics inference -----
    def _infer_ultralytics(self, image, threshold: float):
        results = self.model.predict(image, conf=threshold, verbose=False)
        if not results:
            return []
        r = results[0]
        if self.task_type in ("seg", "segmentation"):
            detections = self._ultra_seg(r)
        elif self.task_type in ("pose",):
            detections = self._ultra_pose(r)
        elif self.task_type in ("cls", "classification"):
            detections = self._ultra_cls(r)
        else:
            detections = self._ultra_det(r)
        return detections

    def _ultra_det(self, r):
        out = []
        boxes = getattr(r, "boxes", None)
        if boxes is None:
            return out
        for box in boxes:
            cls = int(box.cls[0]) if box.cls is not None else -1
            conf = float(box.conf[0]) if box.conf is not None else 0.0
            x1, y1, x2, y2 = [float(v) for v in box.xyxy[0].tolist()]
            out.append({
                "confidence": round(conf, 4),
                "label": self.names.get(cls, str(cls)),
                "points": [x1, y1, x2, y2],
                "type": "rectangle",
                "class_id": cls,
            })
        return out

    def _ultra_seg(self, r):
        out = []
        masks = getattr(r, "masks", None)
        boxes = getattr(r, "boxes", None)
        if masks is None:
            return out
        for i, poly in enumerate(masks.xy):
            pts = poly.tolist()
            # Skip degenerate masks: ultralytics can emit a 1-2px mask whose
            # contour has only 2 vertices (flat length 4). CVAT's
            # ShapeSerializer.validate rejects polygons with < 6 flat coords
            # (>= 3 vertices), which surfaces as a 400 with an unreadable
            # "shapes: [object Object],..." body (the UI stringifies the DRF
            # per-shape error array). Dropping these tiny slivers here keeps
            # the whole frame's response valid.
            if len(pts) < 3:
                continue
            if len(pts) > _MAX_POLYGON_POINTS:
                step = max(1, len(pts) // _MAX_POLYGON_POINTS)
                pts = pts[::step]
            flat = [float(c) for p in pts for c in p]
            cls = -1
            conf = 0.0
            if boxes is not None and i < len(boxes):
                cls = int(boxes.cls[i]) if boxes.cls is not None else -1
                conf = float(boxes.conf[i]) if boxes.conf is not None else 0.0
            out.append({
                "confidence": round(conf, 4),
                "label": self.names.get(cls, str(cls)),
                "points": flat,
                "type": "polygon",
                "class_id": cls,
            })
        return out

    def _ultra_pose(self, r):
        out = []
        kpts = getattr(r, "keypoints", None)
        boxes = getattr(r, "boxes", None)
        if kpts is None:
            return out
        try:
            xy = kpts.xy
            conf = kpts.conf
        except AttributeError:
            return out
        for i in range(len(xy)):
            kps = []
            for j in range(len(xy[i])):
                x = float(xy[i][j][0])
                y = float(xy[i][j][1])
                v = float(conf[i][j]) if conf is not None and j < len(conf[i]) else 1.0
                kps.append([x, y, round(v, 4)])
            cls = 0
            box_conf = 1.0
            if boxes is not None and i < len(boxes):
                box_conf = float(boxes.conf[i]) if boxes.conf is not None else 1.0
            out.append({
                "confidence": round(box_conf, 4),
                "label": self.names.get(cls, "person"),
                "keypoints": kps,
                "type": "pose",
                "class_id": cls,
            })
        return out

    def _ultra_cls(self, r):
        out = []
        probs = getattr(r, "probs", None)
        if probs is None:
            return out
        try:
            top5 = list(probs.top5)
            top5conf = [float(c) for c in probs.top5conf.tolist()]
        except AttributeError:
            return out
        for cls, conf in zip(top5, top5conf):
            out.append({
                "confidence": round(conf, 4),
                "label": self.names.get(int(cls), str(cls)),
                "type": "classification",
                "class_id": int(cls),
            })
        return out

    # ----- RF-DETR inference -----
    def _infer_rfdetr(self, image, threshold: float):
        import numpy as np

        dets = self.model.predict(image, threshold=threshold)
        # predict returns sv.Detections (single) or list (batch); normalize to one.
        if isinstance(dets, list):
            dets = dets[0] if dets else None
        out = []
        if dets is None or len(dets) == 0:
            return out

        xyxy = dets.xyxy  # (N,4)
        confs = dets.confidence if dets.confidence is not None else [0.0] * len(dets)
        class_ids = dets.class_id if dets.class_id is not None else [-1] * len(dets)
        masks = getattr(dets, "mask", None)  # (N,H,W) bool or None
        is_seg = masks is not None and self.task_type in ("seg", "segmentation")

        for i in range(len(dets)):
            cls = int(class_ids[i]) if i < len(class_ids) else -1
            conf = float(confs[i]) if i < len(confs) else 0.0
            label = self.names.get(cls, str(cls))
            if is_seg:
                poly = self._mask_to_polygon(masks[i])
                if poly is None:
                    continue
                out.append({
                    "confidence": round(conf, 4),
                    "label": label,
                    "points": poly,
                    "type": "polygon",
                    "class_id": cls,
                })
            else:
                x1, y1, x2, y2 = [float(v) for v in xyxy[i].tolist()]
                out.append({
                    "confidence": round(conf, 4),
                    "label": label,
                    "points": [x1, y1, x2, y2],
                    "type": "rectangle",
                    "class_id": cls,
                })
        return out

    @staticmethod
    def _mask_to_polygon(mask) -> list[float] | None:
        """Convert a bool (H,W) mask to a flat [x1,y1,x2,y2,...] polygon."""
        import cv2
        import numpy as np

        arr = np.asarray(mask).astype(np.uint8)
        if arr.ndim != 2 or arr.sum() == 0:
            return None
        contours, _ = cv2.findContours(arr, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        if not contours:
            return None
        # largest contour
        cnt = max(contours, key=cv2.contourArea)
        pts = cnt.reshape(-1, 2)
        # Drop degenerate contours (< 3 vertices / 6 flat coords): CVAT's
        # ShapeSerializer.validate rejects polygons with < 6 flat coords, and
        # a single bad shape fails the whole frame (400 → UI shows
        # "shapes: [object Object],..."). See _ultra_seg for the same guard.
        if len(pts) < 3:
            return None
        if len(pts) > _MAX_POLYGON_POINTS:
            step = max(1, len(pts) // _MAX_POLYGON_POINTS)
            pts = pts[::step]
        return [float(c) for xy in pts for c in xy]
