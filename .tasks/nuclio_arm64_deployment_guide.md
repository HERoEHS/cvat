# Nuclio ARM64 Deployment Guide

## 목표
ARM64 시스템에서 CVAT의 SAM2 serverless function을 Nuclio를 통해 성공적으로 배포

## 문제 상황

### 초기 에러
```
no matching manifest for linux/arm64/v8 in the manifest list entries
```
- `nuctl` CLI가 amd64 바이너리였고, ARM64 시스템에서 amd64 Docker 이미지를 요청함

### 두 번째 에러
```
ERROR: Could not find a version that satisfies the requirement msgpack (from versions: none)
ERROR: No matching distribution found for msgpack
```
- ARM64용 nuctl로 교체 후 발생
- `quay.io/nuclio/handler-builder-python-onbuild:1.15.13-arm64` 이미지에 ARM64용 msgpack wheel이 없음
- Nuclio가 `pip install --no-index`로 설치하려고 해서 PyPI에서 다운로드할 수 없음

## 해결 과정

### 1. ARM64 nuctl 설치

**시도했던 방법들:**
- ❌ amd64 nuctl 사용 → 아키텍처 불일치
- ✅ ARM64 nuctl 다운로드 및 설치

**최종 방법:**
```bash
# ARM64 nuctl 다운로드
cd /tmp
wget https://github.com/nuclio/nuclio/releases/download/1.15.13/nuctl-1.15.13-linux-arm64

# 설치
sudo mv nuctl-1.15.13-linux-arm64 /usr/local/bin/nuctl
sudo chmod +x /usr/local/bin/nuctl

# 확인
nuctl version
```

### 2. ARM64 Python Onbuild 이미지 빌드

**문제:**
- 공식 `quay.io/nuclio/handler-builder-python-onbuild:1.15.13-arm64` 이미지에 msgpack wheel이 없음
- 로컬에서 빌드해도 base 이미지가 `gcr.io/iguazio/python:3.10`인데, 이게 ARM64를 지원하지 않아서 amd64 wheel을 다운로드함

**시도했던 방법들:**
1. ❌ 기본 설정으로 로컬 빌드 → base 이미지가 amd64
2. ❌ `--platform linux/arm64` 추가 → 여전히 base 이미지 문제
3. ✅ 공식 `python` 이미지 사용 + `--no-cache` + `--platform linux/arm64`

**최종 방법:**
```bash
# Go 설치 (nuctl 빌드에 필요)
sudo snap install go --classic

# Docker 캐시 제거 (중요!)
docker system prune -a -f --volumes

# ARM64 onbuild 이미지 빌드
cd ~/arobot_git/nuclio
docker build \
  --no-cache \
  --platform linux/arm64 \
  --build-arg NUCLIO_DOCKER_IMAGE_TAG=latest-arm64 \
  --build-arg NUCLIO_DOCKER_REPO=quay.io/nuclio \
  --build-arg NUCLIO_PYTHON_BASE_IMAGE_NAME=library/python \
  --file pkg/processor/build/runtime/python/docker/onbuild/Dockerfile \
  --tag quay.io/nuclio/handler-builder-python-onbuild:latest-arm64 \
  .

# nuctl이 찾을 수 있도록 버전 태그 추가
docker tag quay.io/nuclio/handler-builder-python-onbuild:latest-arm64 \
           quay.io/nuclio/handler-builder-python-onbuild:1.15.13-arm64
```

**주의사항:**
- `NUCLIO_PYTHON_BASE_IMAGE_NAME=library/python`을 반드시 지정해야 함 (기본값인 `gcr.io/iguazio/python`은 ARM64 미지원)
- `--no-cache` 사용으로 amd64 캐시 사용 방지
- `--platform linux/arm64` 명시

### 3. Nuclio Python Runtime 수정

**근본 원인:**
- Nuclio의 Python runtime이 `nuclio-sdk`와 `msgpack`을 `--no-index` 플래그로 설치
- 로컬 wheel 디렉토리에 ARM64용 msgpack이 없으면 설치 실패

**시도했던 방법들:**
1. ❌ `function-gpu.yaml`의 `preCopy`에서 msgpack 설치 → Nuclio의 `--force-reinstall`이 덮어씀
2. ❌ `postCopy`에서 msgpack 설치 → Nuclio의 자동 설치가 먼저 실패
3. ✅ Nuclio runtime 코드 수정

**최종 방법:**

`~/arobot_git/nuclio/pkg/processor/build/runtime/python/runtime.go` 수정:

```go
// Before (라인 59-62 제거):
pythonCommonModules := []string{
    nuclioSDKRequirement,
    msgPackRequirement,
}

// After (라인 101-104):
// Install nuclio-sdk from local wheels with --no-index, but install msgpack from PyPI to support ARM64
installSDKDependenciesCommand = fmt.Sprintf("%s && python -m pip install --force-reinstall nuclio-sdk %s && python -m pip install msgpack",
    installPipCommand,
    strings.Join(pipInstallArgs, " "))
```

**변경 이유:**
- `nuclio-sdk`는 계속 로컬 wheel에서 설치 (버전 일관성)
- `msgpack`만 PyPI에서 설치 (ARM64 호환성)

### 4. 커스텀 nuctl 빌드

```bash
cd ~/arobot_git/nuclio
NUCLIO_ARCH=arm64 make nuctl

# 빌드된 바이너리 설치
sudo cp /home/spark/go/bin/nuctl-latest-linux-arm64 /usr/local/bin/nuctl

# 확인
nuctl version
# Output: Label: latest, Git commit: ..., OS: linux, Arch: arm64
```

### 5. SAM2 Function 배포

```bash
cd ~/arobot_git/cvat/serverless
./deploy_gpu.sh pytorch/facebookresearch/sam2/nuclio/
```

**성공 결과:**
```
Function deploy complete
functionName: pth-facebookresearch-sam2-hiera-large
httpPort: 32768
state: ready
replicas: 1/1
```

## 다른 기기에서 작업하기

### 필수 사전 준비
```bash
# 1. Git 저장소 클론
git clone <nuclio-repo-url> ~/arobot_git/nuclio
git clone <cvat-repo-url> ~/arobot_git/cvat

# 2. Go 설치
sudo snap install go --classic

# 3. Docker 설치 및 설정
# (시스템에 맞게 Docker 설치)
```

### 빠른 설정 스크립트

```bash
#!/bin/bash
set -e

echo "=== Nuclio ARM64 Setup ==="

# 1. ARM64 nuctl 다운로드
echo "Downloading ARM64 nuctl..."
cd /tmp
wget https://github.com/nuclio/nuclio/releases/download/1.15.13/nuctl-1.15.13-linux-arm64
sudo mv nuctl-1.15.13-linux-arm64 /usr/local/bin/nuctl
sudo chmod +x /usr/local/bin/nuctl

# 2. Docker 캐시 제거
echo "Cleaning Docker cache..."
docker system prune -a -f --volumes

# 3. Nuclio runtime 수정
echo "Modifying Nuclio Python runtime..."
cd ~/arobot_git/nuclio

# runtime.go 수정 (sed 사용)
# 라인 59-62 제거 (pythonCommonModules 변수)
sed -i '59,62d' pkg/processor/build/runtime/python/runtime.go

# 라인 101-104 수정 (installSDKDependenciesCommand)
sed -i '101,104s/.*/\t\/\/ Install nuclio-sdk from local wheels with --no-index, but install msgpack from PyPI to support ARM64\n\tinstallSDKDependenciesCommand = fmt.Sprintf("%s \&\& python -m pip install --force-reinstall nuclio-sdk %s \&\& python -m pip install msgpack",\n\t\tinstallPipCommand,\n\t\tstrings.Join(pipInstallArgs, " "))/' pkg/processor/build/runtime/python/runtime.go

# 4. ARM64 Python onbuild 이미지 빌드
echo "Building ARM64 Python onbuild image..."
docker build \
  --no-cache \
  --platform linux/arm64 \
  --build-arg NUCLIO_DOCKER_IMAGE_TAG=latest-arm64 \
  --build-arg NUCLIO_DOCKER_REPO=quay.io/nuclio \
  --build-arg NUCLIO_PYTHON_BASE_IMAGE_NAME=library/python \
  --file pkg/processor/build/runtime/python/docker/onbuild/Dockerfile \
  --tag quay.io/nuclio/handler-builder-python-onbuild:latest-arm64 \
  .

docker tag quay.io/nuclio/handler-builder-python-onbuild:latest-arm64 \
           quay.io/nuclio/handler-builder-python-onbuild:1.15.13-arm64

# 5. 커스텀 nuctl 빌드
echo "Building custom nuctl..."
NUCLIO_ARCH=arm64 make nuctl
sudo cp /home/spark/go/bin/nuctl-latest-linux-arm64 /usr/local/bin/nuctl

# 6. 배포
echo "Deploying SAM2 function..."
cd ~/arobot_git/cvat/serverless
./deploy_gpu.sh pytorch/facebookresearch/sam2/nuclio/

echo "=== Setup complete ==="
```

## 주요 교훈

### 1. Docker 캐시 주의
- ARM64 이미지를 빌드할 때 amd64 캐시가 재사용될 수 있음
- `--no-cache` 플래그 사용 권장
- `docker system prune -a -f --volumes`로 완전히 정리

### 2. Base 이미지 선택
- `gcr.io/iguazio/python`은 ARM64를 제대로 지원하지 않음
- 공식 `docker.io/library/python` 사용 권장
- `--platform linux/arm64` 명시적 지정

### 3. Nuclio의 의존성 관리
- Nuclio는 보안/일관성을 위해 `--no-index` 사용
- ARM64 환경에서는 특정 패키지가 없을 수 있음
- Runtime 코드 수정이 가장 확실한 해결책

### 4. 버전 태그 매칭
- nuctl이 찾는 이미지 태그: `<version>-<arch>` (예: `1.15.13-arm64`)
- 로컬 빌드 시 올바른 태그를 붙여야 함
- `docker tag`로 추가 태그 생성

## 트러블슈팅

### "Location '/home/nuclio/bin/py3.10-whl' is ignored" 경고
- 이는 onbuild 이미지에 해당 경로가 없다는 의미
- ARM64 base 이미지로 빌드했는지 확인
- `docker image inspect <image>` 로 아키텍처 확인

### "no matching manifest" 에러
- nuctl 바이너리 아키텍처 확인: `nuctl version`
- 시스템 아키텍처와 일치해야 함

### msgpack 설치 계속 실패
1. Docker 캐시 완전 제거
2. `NUCLIO_PYTHON_BASE_IMAGE_NAME=library/python` 확인
3. `--platform linux/arm64` 확인
4. Runtime 코드 수정 확인

## 참고 자료
- Nuclio GitHub: https://github.com/nuclio/nuclio
- CVAT Serverless: https://github.com/opencv/cvat/tree/develop/serverless
- Docker Multi-platform: https://docs.docker.com/build/building/multi-platform/
