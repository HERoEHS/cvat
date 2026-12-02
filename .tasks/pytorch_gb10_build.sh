#!/bin/bash
# PyTorch ARM64 CUDA Build for GB10 GPU (sm_121)
# 예상 시간: 2-4시간

set -e

echo "=== PyTorch ARM64 CUDA Build for GB10 GPU ==="
echo "This will take 2-4 hours"

# 빌드 디렉토리
BUILD_DIR="/tmp/pytorch_build"
INSTALL_DIR="/opt/pytorch-arm64-cuda"

mkdir -p $BUILD_DIR
cd $BUILD_DIR

# 필수 패키지 설치
echo "Installing build dependencies..."
sudo apt-get update
sudo apt-get install -y \
    build-essential \
    cmake \
    ninja-build \
    git \
    python3-dev \
    python3-pip \
    libopenblas-dev

# PyTorch 클론
echo "Cloning PyTorch v2.5.1..."
git clone --recursive --branch v2.5.1 https://github.com/pytorch/pytorch
cd pytorch

# 빌드 설정
echo "Configuring build..."
export USE_CUDA=1
export TORCH_CUDA_ARCH_LIST="8.0;8.6;8.9;9.0;12.1"  # GB10 sm_121 포함
export USE_CUDNN=1
export MAX_JOBS=4  # 병렬 빌드 (CPU 코어 수에 맞게 조정)
export CMAKE_PREFIX_PATH=${CONDA_PREFIX:-"$(dirname $(which conda))/../"}

# Python 의존성
pip3 install -r requirements.txt

# 빌드 시작
echo "Building PyTorch... (this will take 2-4 hours)"
echo "Started at: $(date)"
python3 setup.py install

echo "Build completed at: $(date)"

# 검증
echo "Verifying PyTorch installation..."
python3 -c "import torch; print(f'PyTorch: {torch.__version__}'); print(f'CUDA available: {torch.cuda.is_available()}')"

# Wheel 생성 (선택사항)
echo "Creating wheel package..."
python3 setup.py bdist_wheel
cp dist/*.whl /tmp/

echo "=== Build Complete ==="
echo "Wheel package saved to: /tmp/"
echo "To use in Nuclio, copy the wheel to function directory and install it"
