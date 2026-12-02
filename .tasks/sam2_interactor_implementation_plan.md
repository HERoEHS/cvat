# SAM2 Interactor 구현 계획

## 문제 현황

### 에러 메시지
```
Interaction error occurred
Cannot read properties of undefined (reading 'length')
```

### 근본 원인

**현재 SAM2 구현의 문제:**
```
User clicks → CVAT sends image → SAM2 encodes → Returns features
                                                    ❌ No mask!
```

**CVAT UI가 기대하는 흐름:**
```
User clicks → CVAT sends image + points → SAM2 predicts → Returns mask
                                                             ✅ mask field
```

**코드 레벨 분석:**

1. **SAM2 handler 현재 응답:**
   ```json
   {
     "high_res_feats_0": "<base64 encoded features>",
     "high_res_feats_1": "<base64 encoded features>",
     "image_embed": "<base64 encoded features>"
   }
   ```

2. **CVAT UI가 기대하는 응답:** (`tools-control.tsx:424-426`)
   ```javascript
   response.mask      // 2D array: [[0,1,0,...], ...] (REQUIRED)
   response.points    // [[x,y], ...] (optional)
   response.bounds    // [x, y, width, height] (optional)
   ```

3. **에러 발생 위치:** (`tools-control.tsx:424`)
   ```javascript
   const height = response.mask.length;  // ← response.mask is undefined!
   const width = response.mask[0].length;
   ```

### 왜 이렇게 구현되었나?

SAM2는 **이미지 인코더와 예측기가 분리**되어 있습니다:

```
SAM v1 (단일 단계):
image + points → SAM model → mask

SAM2 (2단계):
1. image → Image Encoder → features (현재 구현됨)
2. features + points → Predictor → mask (구현 안 됨!)
```

현재 구현은 **1단계만** 되어있어서 features만 반환하고 있습니다.

## 해결 방안

### 옵션 1: SAM v1 사용 (빠른 해결)

**장점:**
- 이미 완전히 구현되어 있음
- CVAT interactor 규격에 맞게 작동
- 배포되어 검증됨

**단점:**
- SAM2의 향상된 성능을 사용할 수 없음
- 최신 기능 활용 불가

**작업량:** 거의 없음 (function만 재배포)

**적용 방법:**
```bash
cd /home/spark/arobot_git/cvat/serverless
./deploy_gpu.sh pytorch/facebookresearch/sam/nuclio/
```

### 옵션 2: SAM2 Full Pipeline 구현 (권장)

**장점:**
- SAM2의 최신 기능 활용
- 더 나은 segmentation 품질
- 향후 유지보수 가능

**단점:**
- 구현 작업 필요
- 테스트 시간 필요

**작업량:** 중간 (2-4시간)

### 옵션 3: 다른 Interactor 사용

**대안 모델:**
- HRNET
- f-BRS
- IOG

**장점:**
- 이미 작동하는 모델들
- 다양한 선택지

**단점:**
- SAM2만큼의 성능 아닐 수 있음

## 선택: 옵션 2 - SAM2 Full Pipeline 구현

이유:
1. ARM64에서 SAM2를 배포한 목적 달성
2. 최신 기술 활용
3. 향후 확장성

## 구현 계획

### Phase 1: SAM2 Predictor 구조 이해

**SAM2 공식 사용법:**
```python
from sam2.build_sam import build_sam2
from sam2.sam2_image_predictor import SAM2ImagePredictor

# 1. Build model
sam2_model = build_sam2(model_cfg, checkpoint, device=device)

# 2. Create predictor
predictor = SAM2ImagePredictor(sam2_model)

# 3. Set image (caches features)
predictor.set_image(image_np)

# 4. Predict with points
masks, scores, logits = predictor.predict(
    point_coords=np.array([[x1, y1], [x2, y2]]),
    point_labels=np.array([1, 1])  # 1=positive, 0=negative
)
```

### Phase 2: 요구사항 분석

**CVAT interactor request format:**
```json
{
  "image": "<base64 encoded image>",
  "pos_points": [[x1, y1], [x2, y2], ...],  // positive clicks
  "neg_points": [[x3, y3], ...],             // negative clicks
  "threshold": 0.5                            // optional
}
```

**필요한 변환:**
1. `pos_points` + `neg_points` → `point_coords` + `point_labels`
2. Image decoding → numpy array
3. Mask prediction
4. Mask → 2D list (JSON serializable)

### Phase 3: 코드 수정

#### 3.1. model_handler.py 수정

**현재:**
```python
class ModelHandler:
    def __init__(self):
        # ... encoder 초기화
        self.sam2_encoder = SAM2Encoder(sam2_model)

    def handle(self, image):
        # Returns: features only
        return high_res_feats_0, high_res_feats_1, image_embed, input_image
```

**수정 후:**
```python
from sam2.sam2_image_predictor import SAM2ImagePredictor
import numpy as np

class ModelHandler:
    def __init__(self):
        self.device = torch.device('cuda' if torch.cuda.is_available() else 'cpu')

        # Build SAM2 model
        self.sam2_checkpoint = "/opt/nuclio/sam2/sam2.1_hiera_large.pt"
        self.sam2_model_cfg = "configs/sam2.1/sam2.1_hiera_l.yaml"
        sam2_model = build_sam2(
            self.sam2_model_cfg,
            self.sam2_checkpoint,
            device=self.device
        )

        # Create predictor
        self.predictor = SAM2ImagePredictor(sam2_model)
        self.current_image = None

    def set_image(self, image: Image):
        """Set and encode image (caches features)"""
        image_np = np.array(image)
        self.predictor.set_image(image_np)
        self.current_image = image_np

    def predict(self, pos_points, neg_points):
        """
        Predict mask from points

        Args:
            pos_points: List of [x, y] positive points
            neg_points: List of [x, y] negative points

        Returns:
            mask: 2D numpy array (H, W) of bool
            scores: confidence scores
        """
        # Combine points and labels
        all_points = []
        all_labels = []

        for point in pos_points:
            all_points.append(point)
            all_labels.append(1)  # positive

        for point in neg_points:
            all_points.append(point)
            all_labels.append(0)  # negative

        if not all_points:
            # No points provided, return empty mask
            return None, None

        point_coords = np.array(all_points)
        point_labels = np.array(all_labels)

        # Predict
        masks, scores, logits = self.predictor.predict(
            point_coords=point_coords,
            point_labels=point_labels,
            multimask_output=False  # Single best mask
        )

        # masks shape: (1, H, W) for single mask
        mask = masks[0]  # Get first mask
        score = scores[0]

        return mask, score
```

#### 3.2. main.py 수정

**현재:**
```python
def handler(context, event):
    data = event.body
    buf = io.BytesIO(base64.b64decode(data["image"]))
    image = Image.open(buf).convert("RGB")

    # Only encoding
    high_res_feats_0, high_res_feats_1, image_embed, _ = context.user_data.model.handle(image)

    # Return features (wrong!)
    return context.Response(body=json.dumps({
        'high_res_feats_0': encoded_feat_0,
        'high_res_feats_1': encoded_feat_1,
        'image_embed': encoded_image_embed
    }), ...)
```

**수정 후:**
```python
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

        # Get points
        pos_points = data.get("pos_points", [])
        neg_points = data.get("neg_points", [])
        context.logger.info(f"📍 Points: {len(pos_points)} pos, {len(neg_points)} neg")

        # Predict mask
        mask, score = context.user_data.model.predict(pos_points, neg_points)

        if mask is None:
            context.logger.warn("⚠️ No points provided, returning empty mask")
            # Return empty response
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

        context.logger.info(f"🎯 Mask predicted: {mask.shape}, score: {score:.3f}")

        # Convert mask to list (JSON serializable)
        mask_list = mask.astype(np.uint8).tolist()

        # Find bounding box
        rows = np.any(mask, axis=1)
        cols = np.any(mask, axis=0)
        if rows.any() and cols.any():
            y_min, y_max = np.where(rows)[0][[0, -1]]
            x_min, x_max = np.where(cols)[0][[0, -1]]
            bounds = [int(x_min), int(y_min), int(x_max - x_min), int(y_max - y_min)]
        else:
            bounds = [0, 0, 0, 0]

        context.logger.info(f"📦 Bounds: {bounds}")

        # Return CVAT-compatible response
        response = {
            'mask': mask_list,
            'bounds': bounds
            # 'points' will be computed by CVAT from mask
        }

        context.logger.info("✅ Response ready")
        return context.Response(
            body=json.dumps(response),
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

#### 3.3. 의존성 확인

**필요한 패키지:**
- `sam2` (이미 설치됨)
- `numpy`
- `torch`
- `PIL`

**function-gpu.yaml 확인:**
```yaml
# 이미 설치되어 있음
- kind: RUN
  value: pip3 install --no-cache-dir torch==2.5.1 torchvision==0.20.1
```

### Phase 4: 테스트 계획

#### 4.1. 로컬 테스트 (선택)

```python
# test_sam2.py
import requests
import base64
from PIL import Image
import io

# Load test image
with open('test.jpg', 'rb') as f:
    image_data = base64.b64encode(f.read()).decode()

# Test request
response = requests.post('http://localhost:32768', json={
    'image': image_data,
    'pos_points': [[100, 100], [200, 200]],
    'neg_points': []
})

print(response.json())
# Expected: {'mask': [[...]], 'bounds': [x, y, w, h]}
```

#### 4.2. CVAT 통합 테스트

1. CVAT에서 이미지가 있는 task 열기
2. AI Tools 아이콘 클릭
3. "Segment Anything 2.1" 선택
4. 이미지에 클릭
5. 예상 결과: 마스크가 표시됨

### Phase 5: 배포

```bash
cd /home/spark/arobot_git/cvat/serverless

# 1. Function 삭제 (기존)
nuctl delete function pth-facebookresearch-sam2-hiera-large

# 2. 재배포
./deploy_gpu.sh pytorch/facebookresearch/sam2/nuclio/

# 3. 상태 확인
nuctl get function pth-facebookresearch-sam2-hiera-large

# 4. 로그 확인
docker logs nuclio-nuclio-pth-facebookresearch-sam2-hiera-large --tail 50
```

## 작업 단계 (Step-by-Step)

### Step 1: 코드 백업
```bash
cd /home/spark/arobot_git/cvat/serverless/pytorch/facebookresearch/sam2/nuclio
cp model_handler.py model_handler.py.encoder-only
cp main.py main.py.encoder-only
```

### Step 2: model_handler.py 수정
- `SAM2ImagePredictor` import
- `set_image()` 메서드 추가
- `predict()` 메서드 추가
- `__init__()` 에서 predictor 초기화

### Step 3: main.py 수정
- Request에서 `pos_points`, `neg_points` 추출
- `set_image()` 호출
- `predict()` 호출
- Mask를 list로 변환
- Bounds 계산
- CVAT 형식으로 응답

### Step 4: 로컬 문법 체크
```bash
python3 -m py_compile model_handler.py
python3 -m py_compile main.py
```

### Step 5: 배포 및 테스트

### Step 6: 문제 발생 시 롤백
```bash
cp model_handler.py.encoder-only model_handler.py
cp main.py.encoder-only main.py
./deploy_gpu.sh pytorch/facebookresearch/sam2/nuclio/
```

## 예상 이슈 및 해결

### Issue 1: Import Error
**증상:**
```
ImportError: cannot import name 'SAM2ImagePredictor'
```

**원인:** SAM2 패키지 버전 문제

**해결:**
```yaml
# function-gpu.yaml에 추가
- kind: RUN
  value: pip3 install --no-cache-dir git+https://github.com/facebookresearch/sam2.git
```

### Issue 2: Memory Error
**증상:**
```
RuntimeError: CUDA out of memory
```

**원인:** GPU 메모리 부족

**해결:**
1. 이전 이미지 캐시 제거
2. Batch size = 1 유지
3. 필요시 모델 크기 축소 (large → base+)

### Issue 3: 좌표계 불일치
**증상:** 마스크 위치가 이상함

**원인:** CVAT과 SAM2의 좌표계가 다를 수 있음

**해결:**
```python
# 좌표 변환 확인
# CVAT: (x, y) = (width, height)
# SAM2: (x, y) = (width, height) - 동일해야 함

# 필요시 디버깅 로그 추가
context.logger.info(f"Input points: {pos_points}")
context.logger.info(f"Image size: {image.size}")
context.logger.info(f"Mask shape: {mask.shape}")
```

### Issue 4: 빈 마스크
**증상:** 아무것도 segmentation 안 됨

**원인:**
- 잘못된 point 좌표
- 모델 예측 실패

**해결:**
```python
# 디버깅 추가
if not mask.any():
    context.logger.warn("Empty mask predicted!")
    context.logger.info(f"Points: {point_coords}")
    context.logger.info(f"Labels: {point_labels}")
```

## 다른 기기에서 적용

### 전제 조건
1. Nuclio ARM64 deployment 완료 (이전 가이드 참조)
2. SAM2 function 배포됨

### 적용 방법

```bash
#!/bin/bash
set -e

echo "=== SAM2 Interactor Fix ==="

cd ~/arobot_git/cvat/serverless/pytorch/facebookresearch/sam2/nuclio

# 1. 백업
cp model_handler.py model_handler.py.backup
cp main.py main.py.backup

# 2. model_handler.py 수정
cat > model_handler.py << 'EOF'
# (위의 수정된 코드 전체 복사)
EOF

# 3. main.py 수정
cat > main.py << 'EOF'
# (위의 수정된 코드 전체 복사)
EOF

# 4. 문법 체크
python3 -m py_compile model_handler.py || { echo "Syntax error in model_handler.py"; exit 1; }
python3 -m py_compile main.py || { echo "Syntax error in main.py"; exit 1; }

# 5. 기존 function 삭제
nuctl delete function pth-facebookresearch-sam2-hiera-large || true

# 6. 재배포
cd /home/spark/arobot_git/cvat/serverless
./deploy_gpu.sh pytorch/facebookresearch/sam2/nuclio/

echo "=== Deployment complete ==="

# 7. 테스트 대기
sleep 15

# 8. 로그 확인
echo "=== Checking logs ==="
docker logs nuclio-nuclio-pth-facebookresearch-sam2-hiera-large --tail 20

echo "=== Done ==="
echo "Test in CVAT UI: AI Tools → Segment Anything 2.1"
```

## 성공 기준

✅ **배포 성공:**
```
nuctl get function pth-facebookresearch-sam2-hiera-large
STATE: ready
REPLICAS: 1/1
```

✅ **로그에 에러 없음:**
```
docker logs nuclio-nuclio-pth-facebookresearch-sam2-hiera-large --tail 50
# No ERROR or WARN messages
```

✅ **CVAT UI 테스트:**
1. AI Tools 클릭
2. "Segment Anything 2.1" 선택
3. 이미지 클릭
4. **마스크가 표시됨** (이전에는 에러)

✅ **JavaScript 에러 사라짐:**
- 브라우저 콘솔에 "Cannot read properties of undefined" 없음

## 참고 자료

- SAM2 GitHub: https://github.com/facebookresearch/sam2
- SAM2 Predictor 예제: https://github.com/facebookresearch/sam2/blob/main/notebooks/image_predictor_example.ipynb
- CVAT Serverless: https://github.com/opencv/cvat/tree/develop/serverless
- CVAT Interactor 규격: `cvat-ui/src/components/annotation-page/standard-workspace/controls-side-bar/tools-control.tsx`

## 다음 단계

구현 완료 후:
1. 성능 테스트 (여러 이미지에서)
2. Edge case 테스트 (매우 작은/큰 객체)
3. 다양한 point 조합 테스트
4. 문서 업데이트
5. 다른 SAM2 모델 크기 테스트 (tiny, small, base+)
