# Copyright (C) 2023-2024 CVAT.ai Corporation
#
# SPDX-License-Identifier: MIT
import numpy as np
import json
import base64
from PIL import Image
import io
from model_handler import ModelHandler


def init_context(context):
    context.logger.info("Init context...  0%")
    model = ModelHandler()
    context.user_data.model = model
    context.logger.info("Init context...100%")


def handler(context, event):
    try:
        context.logger.info("✅ SAM2 handler started")
        data = event.body

        # Decode image
        buf = io.BytesIO(base64.b64decode(data["image"]))
        image = Image.open(buf).convert("RGB")
        context.logger.info(f"🖼️ Image decoded: {image.size}")

        # Set image (encode and cache features)
        context.user_data.model.set_image(image)
        context.logger.info("🧠 Image encoded")

        # Get points from request
        pos_points = data.get("pos_points", [])
        neg_points = data.get("neg_points", [])
        context.logger.info(f"📍 Points: {len(pos_points)} positive, {len(neg_points)} negative")
        context.logger.info(f"📍 Pos points coords: {pos_points}")
        context.logger.info(f"📍 Neg points coords: {neg_points}")

        # Predict mask
        mask, score = context.user_data.model.predict(pos_points, neg_points)

        if mask is None:
            context.logger.warn("⚠️ No points provided, returning empty mask")
            return context.Response(
                body=json.dumps({
                    'mask': [],
                    'points': [],
                    'bounds': []
                }),
                headers={},
                content_type='application/json',
                status_code=200
            )

        context.logger.info(f"🎯 Mask predicted: shape={mask.shape}, score={score:.3f}")

        # Convert mask to list (JSON serializable)
        mask_list = mask.astype(np.uint8).tolist()

        # Return CVAT-compatible response (just mask, no bounds like other interactors)
        response_data = {
            'mask': mask_list
        }

        context.logger.info("✅ Response ready")
        return context.Response(
            body=json.dumps(response_data),
            headers={},
            content_type='application/json',
            status_code=200
        )

    except Exception as e:
        import traceback
        error_msg = f"❌ Error: {str(e)}\n{traceback.format_exc()}"
        context.logger.error(error_msg)
        return context.Response(
            body=json.dumps({'error': str(e)}),
            headers={},
            content_type='application/json',
            status_code=500
        )

