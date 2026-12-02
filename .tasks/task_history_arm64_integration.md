# CVAT ARM64 및 Nuclio 통합 작업 내역

본 문서는 ARM64 환경에서 CVAT 및 Nuclio를 네이티브로 구동하기 위한 상세 작업 내역 및 실행 명령어를 기록합니다.

## 1. 개요
- **목표**: ARM64 호스트에서 CVAT Core와 Nuclio(Serverless)를 에뮬레이션 없이 네이티브 이미지로 실행.
- **주요 장애물**:
    - 공식 CVAT 이미지가 ARM64를 지원하지 않음.
    - `datumaro` 빌드 시 Rust `edition2024` 요구로 인한 빌드 실패.
    - OPA(Open Policy Agent) 이미지가 ARM64 에뮬레이션 중 크래시 발생.
    - Django 4.0의 CSRF 보안 정책으로 인한 서버 기동 실패.
    - Nuclio 함수(SAM2 등) 배포 시 기반 이미지의 ARM64 매니페스트 부재.

## 2. 수행 작업 및 실행 명령어

### 2.1 CVAT Core ARM64 네이티브 빌드
- **Dockerfile 패치**: `cvat/Dockerfile`에 Rust nightly 툴체인 설치 단계를 추가하여 `datumaro` 빌드 문제 해결.
- **빌드 명령어**:
    ```bash
    cd ~/arobot_git/cvat
    # .env 파일 설정 (CVAT_VERSION=local-arm64 확인)
    docker compose -f docker-compose.yml -f docker-compose.arm64-build.yml build
    ```

### 2.2 Nuclio ARM64 통합
- **대시보드 빌드**: Nuclio 소스에서 ARM64용 대시보드 이미지를 로컬에서 빌드.
    ```bash
    cd ~/arobot_git/nuclio
    # Makefile 이용 (NUCLIO_ARCH=arm64 설정)
    make dashboard-image
    # 또는 직접 태그 지정하여 빌드
    docker build -t local/nuclio-dashboard:arm64 -f cmd/dashboard/docker/Dockerfile .
    ```
- **오버라이드 설정**: `docker-compose.nuclio-arm64-override.yml`을 통해 로컬 이미지를 사용하도록 지정.

### 2.3 시스템 초기화 및 안정화
- **DB 마이그레이션 및 슈퍼유저 생성**:
    ```bash
    docker exec -it cvat_server bash -ic 'python3 ~/manage.py migrate'
    docker exec -it cvat_server bash -ic 'python3 ~/manage.py createsuperuser'
    ```
- **CSRF 설정**: `.env`에 `CSRF_TRUSTED_ORIGINS` 및 `CVAT_BASE_URL` 추가 (스킴 포함 필수).
- **OPA ARM64 최적화**: `-static` 이미지(`0.63.0-static`)로 교체 및 DNS 해석을 위한 `hostname`, `links` 오버라이드 적용.

### 2.4 전체 시스템 실행 명령어
모든 오버라이드 파일을 포함하여 실행해야 합니다:
```bash
cd ~/arobot_git/cvat
docker compose \
  -f docker-compose.yml \
  -f components/serverless/docker-compose.serverless.yml \
  -f docker-compose.nuclio-arm64-override.yml \
  -f docker-compose.opa-hostname.yml \
  -f docker-compose.opa-link.yml \
  up -d
```

## 3. 현재 상태
- **CVAT Core**: 정상 작동 중 (ARM64 Native).
- **Nuclio Dashboard**: 정상 작동 중 (ARM64 Native).
- **OPA**: 정상 작동 중 (ARM64 Native, `0.63.0-static`).
- **접속 주소**:
    - CVAT UI: [http://100.112.85.13:8080](http://100.112.85.13:8080)
    - Nuclio Dashboard: [http://100.112.85.13:8070](http://100.112.85.13:8070)
- **헬스체크**: `curl -s http://100.112.85.13:8080/api/server/health/?format=json` 호출 시 모든 항목 "working" 확인.

## 4. 알려진 이슈 및 해결 예정 사항
- **Nuclio 함수 배포 실패**: `deploy_gpu.sh` 실행 시 `gcr.io/iguazio/uhttpc:0.0.3-amd64` 이미지의 ARM64 매니페스트 부재로 빌드 에러 발생.
    - **원인**: Nuclio가 내부적으로 사용하는 헬퍼 이미지들이 amd64 전용인 경우가 있음.
    - **해결 방안**: 해당 이미지들을 ARM64로 빌드하여 로컬 레지스트리에 등록하거나, 빌드 시 베이스 이미지를 ARM64용으로 명시적으로 변경하는 패치 필요.
- **시스템 안정성**: 재부팅 후 컨테이너 간 네트워크(특히 OPA DNS) 연결의 항상성 확인 필요.
