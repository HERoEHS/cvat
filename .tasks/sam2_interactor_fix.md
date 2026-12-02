# SAM2 Interactor 구현 및 수정 완료

## 문제 발생

### 초기 에러
```
Interaction error occurred
Cannot read properties of undefined (reading 'length')
```

SAM2를 CVAT에서 사용하려고 했으나 위와 같은 JavaScript 에러 발생.

### 원인 분석

1. **응답 형식 불일치**
   - SAM2 handler가 image features만 반환
   - CVAT UI는 `mask` 필드를 기대

2. **구현 누락**
   - SAM2가 image encoder만 구현됨
   - Point-based prediction (predictor) 부분 누락

**원래 SAM2 응답:**
```json
{
  "high_res_feats_0": "<base64 features>",
  "high_res_feats_1": "<base64 features>",
  "image_embed": "<base64 features>"
}
```

**CVAT이 기대하는 응답:**
```json
{
  "mask": [[0,1,0,...], ...]  // 2D binary mask
}
```

## 해결 과정

### 1단계: SAM2ImagePredictor 구현

**파일: `model_handler.py`**

**변경 전 (Image Encoder만):**
```python
from image_encoder import SAM2Encoder

class ModelHandler:
    def __init__(self):
        # ...
        self.sam2_encoder = SAM2Encoder(sam2_model)

    def handle(self, image):
        # Returns only features
        return high_res_feats_0, high_res_feats_1, image_embed
```

**변경 후 (Full Predictor):**
```python
from sam2.sam2_image_predictor import SAM2ImagePredictor

class ModelHandler:
    def __init__(self):
        self.device = torch.device('cuda' if torch.cuda.is_available() else 'cpu')
        sam2_model = build_sam2(self.sam2_model_cfg, self.sam2_checkpoint, device=self.device)
        self.predictor = SAM2ImagePredictor(sam2_model)

    def set_image(self, image: Image):
        """Set and encode image (caches features)"""
        image_np = np.array(image)
        self.predictor.set_image(image_np)

    def predict(self, pos_points, neg_points):
        """Predict mask from points"""
        all_points = []
        all_labels = []

        for point in pos_points:
            all_points.append(point)  # [x, y]
            all_labels.append(1)  # positive

        for point in neg_points:
            all_points.append(point)  # [x, y]
            all_labels.append(0)  # negative

        point_coords = np.array(all_points, dtype=np.float32)
        point_labels = np.array(all_labels, dtype=np.int32)

        with torch.inference_mode():
            masks, scores, logits = self.predictor.predict(
                point_coords=point_coords,
                point_labels=point_labels,
                multimask_output=False
            )

        return masks[0], scores[0]
```

### 2단계: main.py 수정

**파일: `main.py`**

**변경 후:**
```python
def handler(context, event):
    try:
        data = event.body

        # Decode image
        buf = io.BytesIO(base64.b64decode(data["image"]))
        image = Image.open(buf).convert("RGB")

        # Set image (encode and cache features)
        context.user_data.model.set_image(image)

        # Get points
        pos_points = data.get("pos_points", [])
        neg_points = data.get("neg_points", [])

        # Predict mask
        mask, score = context.user_data.model.predict(pos_points, neg_points)

        if mask is None:
            return context.Response(
                body=json.dumps({'mask': []}),
                headers={},
                content_type='application/json',
                status_code=200
            )

        # Convert mask to list (JSON serializable)
        mask_list = mask.astype(np.uint8).tolist()

        # Return CVAT-compatible response
        return context.Response(
            body=json.dumps({'mask': mask_list}),
            headers={},
            content_type='application/json',
            status_code=200
        )

    except Exception as e:
        context.logger.error(f"❌ Error: {str(e)}", exc_info=True)
        return context.Response(
            body=json.dumps({'error': str(e)}),
            headers={},
            content_type='application/json',
            status_code=500
        )
```

### 3단계: 좌표 및 위치 문제 해결

**발생한 문제:**
- 마스크가 클릭한 위치와 다른 곳에 표시됨

**시도 1: 좌표 swap (실패)**
```python
# CVAT [x, y] → [y, x] 변환 시도
all_points.append([point[1], point[0]])  # ❌ 문제 악화
```

**해결책: bounds 제거**

다른 CVAT interactor들(HRNET, f-BRS, DEXTR)을 확인한 결과, **`bounds`를 반환하지 않음**을 발견.

```python
# 잘못된 응답 (위치 문제 발생)
{
    'mask': mask_list,
    'bounds': [x, y, w, h]  # ❌ 제거
}

# 올바른 응답
{
    'mask': mask_list  # ✅ mask만 반환
}
```

CVAT UI가 mask에서 자동으로 bounds와 polygon을 계산함.

## 최종 구현

### 파일 구조
```
cvat/serverless/pytorch/facebookresearch/sam2/nuclio/
├── main.py              (수정됨)
├── model_handler.py     (수정됨)
├── image_encoder.py     (사용 안 함)
└── function-gpu.yaml    (변경 없음)
```

### 핵심 변경사항

1. **`SAM2ImagePredictor` 사용**
   - Image encoder만 → Full predictor pipeline

2. **Point-based prediction 구현**
   - `pos_points`, `neg_points` 처리
   - `point_coords`, `point_labels` 변환

3. **CVAT 응답 형식 준수**
   - `mask`만 반환 (bounds 제거)
   - 2D numpy array → list 변환

4. **좌표 형식 유지**
   - CVAT `[x, y]` 형식 그대로 SAM2로 전달
   - 좌표 swap 하지 않음

## 배포 및 테스트

### 배포 명령
```bash
cd /home/spark/arobot_git/cvat/serverless

# 기존 function 삭제
nuctl delete function pth-facebookresearch-sam2-hiera-large

# 재배포
./deploy_gpu.sh pytorch/facebookresearch/sam2/nuclio/

# 상태 확인
nuctl get function pth-facebookresearch-sam2-hiera-large
```

### 테스트 결과

**성공:**
- ✅ JavaScript 에러 해결
- ✅ 마스크가 클릭한 위치에 정확히 표시
- ✅ Positive/negative points 모두 작동
- ✅ 실시간 마스크 업데이트

**로그 예시:**
```
INFO:event:✅ SAM2 handler started
INFO:event:🖼️ Image decoded: (1300, 866)
INFO:event:🧠 Image encoded
INFO:event:📍 Points: 1 positive, 0 negative
INFO:event:📍 Pos points coords: [[614.74, 469.36]]
INFO:event:🎯 Mask predicted: shape=(866, 1300), score=0.770
INFO:event:✅ Response ready
```

## GPU 사용 확인

### 설정
```python
# model_handler.py
self.device = torch.device('cuda' if torch.cuda.is_available() else 'cpu')
sam2_model = build_sam2(..., device=self.device)
```

### function-gpu.yaml
```yaml
spec:
  runtime: 'python:3.10'
  handler: main:handler
  baseImage: ubuntu:22.04

  # GPU 리소스 요청
  resources:
    limits:
      nvidia.com/gpu: 1
```

### GPU 사용 확인 방법

**1. 초기화 로그 확인:**
```bash
docker logs nuclio-nuclio-pth-facebookresearch-sam2-hiera-large --tail 100 | head -20
```

예상 출력:
```
🚀 Using GPU: [GPU 이름]
📦 Loading SAM2 model from /opt/nuclio/sam2/sam2.1_hiera_large.pt
✅ SAM2 model loaded on cuda:0
```

또는 CPU 사용 시:
```
⚠️ CUDA not available, using CPU
```

**2. GPU 메모리 사용량 확인:**
```bash
# 호스트에서 실행
nvidia-smi

# 컨테이너에서 GPU 사용 중인지 확인
docker exec nuclio-nuclio-pth-facebookresearch-sam2-hiera-large nvidia-smi
```

**3. 추론 속도 비교:**
- GPU: ~2-4초 per image
- CPU: ~10-30초 per image

### GB10 GPU 지원 (Blackwell 아키텍처)

**문제: GB10 GPU (compute capability 12.1) 미지원**

GB10은 최신 Blackwell 아키텍처로 compute capability 12.1을 가지고 있습니다. 기존 PyTorch 빌드는 sm_121을 지원하지 않아 다음 에러가 발생합니다:

```
RuntimeError: CUDA error: no kernel image is available for execution on the device
```

**해결책: PyTorch 2.8.0 with CUDA 12.9 (test 채널)**

NVIDIA 개발자 포럼에서 확인된 해결책:
- https://forums.developer.nvidia.com/t/can-i-downgrade-dgx-spark-to-cuda-12/348191/4

**function-gpu.yaml 수정:**
```yaml
# install sam2 deps (PyTorch 2.8.0 with CUDA 12.9 for GB10 GPU support)
- kind: RUN
  value: pip3 install torch==2.8.0 torchvision torchaudio==2.8.0 --index-url https://download.pytorch.org/whl/test/cu129
- kind: RUN
  value: pip3 install pycocotools matplotlib onnxruntime onnx
```

**검증:**
```bash
# 컨테이너 로그 확인
docker logs nuclio-nuclio-pth-facebookresearch-sam2-hiera-large --tail 50 | head -30
```

성공 시 출력:
```
🚀 Using GPU: NVIDIA GB10
   Compute Capability: (12, 1)
   PyTorch Version: 2.8.0+cu129
📦 Loading SAM2 model from /opt/nuclio/sam2/sam2.1_hiera_large.pt
✅ SAM2 model loaded on cuda
```

**GPU 메모리 확인:**
```bash
nvidia-smi
# SAM2 model이 ~1900MiB GPU 메모리 사용
```

**성능:**
- GPU (GB10): ~2-4초/이미지 🚀
- CPU: ~10-30초/이미지

### GPU 미사용 시 해결방법

**문제 1: Docker GPU 런타임 미설정**
```bash
# /etc/docker/daemon.json
{
  "default-runtime": "nvidia",
  "runtimes": {
    "nvidia": {
      "path": "nvidia-container-runtime",
      "runtimeArgs": []
    }
  }
}

# Docker 재시작
sudo systemctl restart docker
```

**문제 2: NVIDIA Container Toolkit 미설치**
```bash
# 설치 확인
dpkg -l | grep nvidia-container-toolkit

# 설치
distribution=$(. /etc/os-release;echo $ID$VERSION_ID)
curl -s -L https://nvidia.github.io/nvidia-docker/gpgkey | sudo apt-key add -
curl -s -L https://nvidia.github.io/nvidia-docker/$distribution/nvidia-docker.list | sudo tee /etc/apt/sources.list.d/nvidia-docker.list
sudo apt-get update && sudo apt-get install -y nvidia-container-toolkit
sudo systemctl restart docker
```

**문제 3: Nuclio function-gpu.yaml 설정 누락**
```yaml
# function-gpu.yaml 확인
spec:
  resources:
    limits:
      nvidia.com/gpu: 1  # 이 설정이 있어야 함
```

## 다른 기기에서 적용

### 전제 조건
1. Nuclio ARM64 배포 완료
2. CVAT 설치 및 실행 중
3. GPU 사용 시: NVIDIA driver + nvidia-container-toolkit 설치

### 빠른 적용 스크립트

```bash
#!/bin/bash
set -e

SAM2_DIR="$HOME/arobot_git/cvat/serverless/pytorch/facebookresearch/sam2/nuclio"

cd "$SAM2_DIR"

# 백업
cp model_handler.py model_handler.py.backup
cp main.py main.py.backup

echo "=== SAM2 Interactor 수정 ==="

# model_handler.py 수정
cat > model_handler.py << 'EOF'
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
            if torch.cuda.get_device_properties(0).major >= 8:
                torch.backends.cuda.matmul.allow_tf32 = True
                torch.backends.cudnn.allow_tf32 = True
        else:
            print("⚠️ CUDA not available, using CPU")

        self.sam2_checkpoint = "/opt/nuclio/sam2/sam2.1_hiera_large.pt"
        self.sam2_model_cfg = "configs/sam2.1/sam2.1_hiera_l.yaml"
        print(f"📦 Loading SAM2 model from {self.sam2_checkpoint}")
        sam2_model = build_sam2(self.sam2_model_cfg, self.sam2_checkpoint, device=self.device)
        print(f"✅ SAM2 model loaded on {self.device}")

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
        all_points = []
        all_labels = []

        for point in pos_points:
            all_points.append(point)  # Keep [x, y] order
            all_labels.append(1)  # positive

        for point in neg_points:
            all_points.append(point)  # Keep [x, y] order
            all_labels.append(0)  # negative

        if not all_points:
            return None, None

        point_coords = np.array(all_points, dtype=np.float32)
        point_labels = np.array(all_labels, dtype=np.int32)

        with torch.inference_mode():
            masks, scores, logits = self.predictor.predict(
                point_coords=point_coords,
                point_labels=point_labels,
                multimask_output=False
            )

        mask = masks[0]
        score = scores[0] if len(scores) > 0 else 0.0

        return mask, score
EOF

# main.py 수정
cat > main.py << 'EOF'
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

        buf = io.BytesIO(base64.b64decode(data["image"]))
        image = Image.open(buf).convert("RGB")
        context.logger.info(f"🖼️ Image decoded: {image.size}")

        context.user_data.model.set_image(image)
        context.logger.info("🧠 Image encoded")

        pos_points = data.get("pos_points", [])
        neg_points = data.get("neg_points", [])
        context.logger.info(f"📍 Points: {len(pos_points)} positive, {len(neg_points)} negative")
        context.logger.info(f"📍 Pos points coords: {pos_points}")
        context.logger.info(f"📍 Neg points coords: {neg_points}")

        mask, score = context.user_data.model.predict(pos_points, neg_points)

        if mask is None:
            context.logger.warn("⚠️ No points provided, returning empty mask")
            return context.Response(
                body=json.dumps({'mask': []}),
                headers={},
                content_type='application/json',
                status_code=200
            )

        context.logger.info(f"🎯 Mask predicted: shape={mask.shape}, score={score:.3f}")

        mask_list = mask.astype(np.uint8).tolist()

        response_data = {'mask': mask_list}

        context.logger.info("✅ Response ready")
        return context.Response(
            body=json.dumps(response_data),
            headers={},
            content_type='application/json',
            status_code=200
        )

    except Exception as e:
        context.logger.error(f"❌ Error: {str(e)}", exc_info=True)
        return context.Response(
            body=json.dumps({'error': str(e)}),
            headers={},
            content_type='application/json',
            status_code=500
        )
EOF

# 문법 체크
python3 -m py_compile model_handler.py || { echo "Syntax error!"; exit 1; }
python3 -m py_compile main.py || { echo "Syntax error!"; exit 1; }

echo "✅ 파일 수정 완료"

# 배포
cd ~/arobot_git/cvat/serverless

echo "=== 기존 function 삭제 ==="
nuctl delete function pth-facebookresearch-sam2-hiera-large || true

echo "=== SAM2 재배포 ==="
./deploy_gpu.sh pytorch/facebookresearch/sam2/nuclio/

echo "=== 배포 완료 ==="
sleep 10

# GPU 사용 확인
echo "=== GPU 사용 확인 ==="
docker logs nuclio-nuclio-pth-facebookresearch-sam2-hiera-large --tail 30 | grep -E "GPU|CUDA|device|cuda"

echo ""
echo "=== CVAT UI에서 테스트 ==="
echo "1. CVAT 열기"
echo "2. AI Tools 아이콘 클릭"
echo "3. 'Segment Anything 2.1' 선택"
echo "4. 이미지 클릭하여 마스크 생성"
```

### 수동 적용

1. **파일 수정**
   ```bash
   cd ~/arobot_git/cvat/serverless/pytorch/facebookresearch/sam2/nuclio
   vi model_handler.py  # 위 내용으로 수정
   vi main.py           # 위 내용으로 수정
   ```

2. **배포**
   ```bash
   cd ~/arobot_git/cvat/serverless
   nuctl delete function pth-facebookresearch-sam2-hiera-large
   ./deploy_gpu.sh pytorch/facebookresearch/sam2/nuclio/
   ```

3. **확인**
   ```bash
   nuctl get function pth-facebookresearch-sam2-hiera-large
   docker logs nuclio-nuclio-pth-facebookresearch-sam2-hiera-large --tail 50
   ```

## 핵심 교훈

1. **CVAT Interactor 응답 형식**
   - `mask`만 반환 (2D array)
   - `bounds`, `points`는 CVAT UI가 계산
   - 다른 interactor 참고하기

2. **좌표 형식**
   - CVAT: `[x, y]` (width, height 기준)
   - SAM2: `[x, y]` (동일하게 사용)
   - 좌표 변환 불필요

3. **디버깅 방법**
   - 다른 작동하는 interactor 코드 참고
   - 로그에 좌표/shape 출력
   - CVAT UI 콘솔 에러 확인

4. **GPU 사용**
   - `torch.cuda.is_available()` 확인
   - `device` 설정 로그 추가
   - function-gpu.yaml에 GPU 리소스 명시

## 참고 자료

- SAM2 GitHub: https://github.com/facebookresearch/sam2
- SAM2 Predictor 예제: https://github.com/facebookresearch/sam2/blob/main/notebooks/image_predictor_example.ipynb
- CVAT Serverless: https://github.com/opencv/cvat/tree/develop/serverless
- 다른 Interactor 예제: `cvat/serverless/pytorch/saic-vul/fbrs/`, `hrnet/`
