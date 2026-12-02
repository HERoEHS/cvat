# Copyright (C) 2023-2024 CVAT.ai Corporation
#
# SPDX-License-Identifier: MIT
import torch
import numpy as np
from PIL.Image import Image
from sam2.build_sam import build_sam2
from sam2.sam2_image_predictor import SAM2ImagePredictor


class ModelHandler:
    def __init__(self):
        self.device = torch.device('cpu')
        if torch.cuda.is_available():
            self.device = torch.device('cuda')
            print(f"🚀 Using GPU: {torch.cuda.get_device_name(0)}")
            print(f"   Compute Capability: {torch.cuda.get_device_capability(0)}")
            print(f"   PyTorch Version: {torch.__version__}")
            if torch.cuda.get_device_properties(0).major >= 8:
                # turn on tfloat32 for Ampere GPUs and newer
                torch.backends.cuda.matmul.allow_tf32 = True
                torch.backends.cudnn.allow_tf32 = True
        else:
            print("⚠️ CUDA not available, using CPU")

        self.sam2_checkpoint = "/opt/nuclio/sam2/sam2.1_hiera_large.pt"
        self.sam2_model_cfg = "configs/sam2.1/sam2.1_hiera_l.yaml"
        print(f"📦 Loading SAM2 model from {self.sam2_checkpoint}")
        sam2_model = build_sam2(self.sam2_model_cfg, self.sam2_checkpoint, device=self.device)
        print(f"✅ SAM2 model loaded on {self.device}")

        # Create predictor instead of encoder
        self.predictor = SAM2ImagePredictor(sam2_model)
        self.current_image = None

    def set_image(self, image: Image):
        """Set and encode image (caches features for fast prediction)"""
        image_np = np.array(image)
        self.predictor.set_image(image_np)
        self.current_image = image_np

    def predict(self, pos_points, neg_points):
        """
        Predict mask from points

        Args:
            pos_points: List of [x, y] positive points from CVAT
            neg_points: List of [x, y] negative points from CVAT

        Returns:
            mask: 2D numpy array (H, W) of bool
            score: confidence score
        """
        # Combine points and labels
        # IMPORTANT: CVAT sends [x, y] which is correct for SAM2
        # SAM2 expects point_coords as [[x, y], ...] in image coordinates
        all_points = []
        all_labels = []

        for point in pos_points:
            all_points.append(point)  # Keep [x, y] order
            all_labels.append(1)  # positive

        for point in neg_points:
            all_points.append(point)  # Keep [x, y] order
            all_labels.append(0)  # negative

        if not all_points:
            # No points provided, return None
            return None, None

        point_coords = np.array(all_points, dtype=np.float32)
        point_labels = np.array(all_labels, dtype=np.int32)

        # Predict
        with torch.inference_mode():
            masks, scores, logits = self.predictor.predict(
                point_coords=point_coords,
                point_labels=point_labels,
                multimask_output=False  # Single best mask
            )

        # masks shape: (1, H, W) for single mask
        mask = masks[0]  # Get first mask
        score = scores[0] if len(scores) > 0 else 0.0

        return mask, score
