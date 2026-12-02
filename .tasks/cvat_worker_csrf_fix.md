# CVAT Worker CSRF_TRUSTED_ORIGINS 문제 해결

## 문제 현상

CVAT에서 파일 업로드 후 작업이 **"Queued" 상태에서 무한 반복**되며 진행되지 않음

### 증상
- 프로젝트/태스크 생성 가능
- 파일 업로드는 성공
- 업로드 후 처리가 시작되지 않고 큐에 계속 대기

## 원인 분석

### 1단계: 컨테이너 상태 확인
```bash
docker ps --filter "name=cvat" --format "table {{.Names}}\t{{.Status}}"
```

**결과:** 모든 워커 컨테이너가 "Up" 상태로 표시됨
- `cvat_worker_import`
- `cvat_worker_export`
- `cvat_worker_chunks`
- `cvat_worker_annotation`
- `cvat_worker_quality_reports`
- `cvat_worker_webhooks`
- `cvat_worker_utils`
- `cvat_worker_consensus`

### 2단계: 워커 로그 확인
```bash
docker logs cvat_worker_import --tail 50
```

**발견한 에러:**
```
SystemCheckError: System check identified some issues:

ERRORS:
?: (4_0.E001) As of Django 4.0, the values in the CSRF_TRUSTED_ORIGINS setting
must start with a scheme (usually http:// or https://) but found .
See the release notes for details.
```

**의미:**
- 워커가 시작조차 하지 못하고 반복적으로 실패
- Django가 `CSRF_TRUSTED_ORIGINS` 환경 변수가 비어있거나 스키마가 없어서 거부
- 컨테이너는 "Up"이지만 실제로는 작동하지 않음

## 근본 원인

### 설정 확인 결과

✅ **`.env` 파일** - 올바르게 설정됨
```bash
CSRF_TRUSTED_ORIGINS=http://100.112.85.13,http://100.112.85.13:8080,http://localhost,http://127.0.0.1,http://localhost:8080
```

✅ **`cvat/settings/production.py`** - 환경변수 로드 코드 있음
```python
CSRF_TRUSTED_ORIGINS = os.getenv("CSRF_TRUSTED_ORIGINS", "").split(",")
```

✅ **`docker-compose.yml` - cvat_server** - env_file 설정됨
```yaml
cvat_server:
  env_file:
    - .env
```

✅ **`docker-compose.yml` - production.py** - volume 매핑됨
```yaml
volumes:
  - ./cvat/settings/production.py:/home/django/cvat/settings/production.py
```

❌ **`docker-compose.yml` - 워커들** - **env_file 설정 없음!**
```yaml
cvat_worker_import:
  container_name: cvat_worker_import
  image: cvat/server:${CVAT_VERSION:-dev}
  restart: always
  depends_on: *backend-deps
  environment:     # ← env_file 없음!
    <<: *backend-env
    NUMPROCS: 2
```

**핵심 문제:**
- `cvat_server`는 `.env` 파일을 로드하여 `CSRF_TRUSTED_ORIGINS`를 가져옴
- **워커 컨테이너들은 `.env` 파일을 로드하지 않음**
- 결과: 워커들의 `CSRF_TRUSTED_ORIGINS`가 빈 문자열
- Django가 빈 값을 거부하고 시작 실패

## 해결 방법

### 수정 사항

`docker-compose.yml`의 **모든 워커 컨테이너**에 `env_file` 추가:

```yaml
cvat_worker_utils:
  container_name: cvat_worker_utils
  image: cvat/server:${CVAT_VERSION:-dev}
  restart: always
  depends_on: *backend-deps
  env_file:           # ← 추가
    - .env            # ← 추가
  environment:
    <<: *backend-env
    CVAT_REDIS_INMEM_PASSWORD: ''
    NUMPROCS: 1
  command: run worker notifications cleaning
```

**적용 대상 (총 8개 워커):**
1. `cvat_worker_utils`
2. `cvat_worker_import`
3. `cvat_worker_export`
4. `cvat_worker_annotation`
5. `cvat_worker_webhooks`
6. `cvat_worker_quality_reports`
7. `cvat_worker_chunks`
8. `cvat_worker_consensus`

### 적용 방법

#### 1. docker-compose.yml 수정
각 워커 섹션에서 `depends_on` 다음에 `env_file` 추가:

```yaml
depends_on: *backend-deps
env_file:
  - .env
environment:
```

#### 2. 워커 컨테이너 재생성
**주의:** `restart`가 아닌 **`--force-recreate`** 사용 필수!

```bash
cd /home/spark/arobot_git/cvat

docker compose up -d --force-recreate \
  cvat_worker_utils \
  cvat_worker_import \
  cvat_worker_chunks \
  cvat_worker_export \
  cvat_worker_annotation \
  cvat_worker_quality_reports \
  cvat_worker_webhooks \
  cvat_worker_consensus
```

**왜 `--force-recreate`인가?**
- `docker compose restart`는 기존 컨테이너를 재시작만 함
- 설정 변경(env_file 추가)은 컨테이너 재생성이 필요
- `--force-recreate`는 컨테이너를 삭제하고 새로 생성

### 3. 검증

#### 워커 로그 확인
```bash
docker logs cvat_worker_import --tail 20
```

**성공 시 출력:**
```
[2026-01-21 12:01:19] INFO rq.worker: import: Job OK (action=create&target=task&target_id=1)
[2026-01-21 12:01:19] DEBUG rq.worker: *** Listening on import...
[2026-01-21 12:01:19] DEBUG rq.worker: Dequeueing jobs on queues import and timeout 405
```

**실패 시 출력 (수정 전):**
```
SystemCheckError: System check identified some issues:
ERRORS:
?: (4_0.E001) As of Django 4.0, the values in the CSRF_TRUSTED_ORIGINS setting...
```

#### 모든 워커 상태 확인
```bash
# import 워커
docker logs cvat_worker_import --tail 10

# chunks 워커
docker logs cvat_worker_chunks --tail 10

# export 워커
docker logs cvat_worker_export --tail 10

# 모두 "*** Listening on <queue_name>..." 메시지가 보여야 함
```

## 다른 기기에서 적용하기

### 빠른 적용 스크립트

```bash
#!/bin/bash
set -e

echo "=== CVAT Worker CSRF Fix ==="

# 1. docker-compose.yml 백업
cd ~/arobot_git/cvat
cp docker-compose.yml docker-compose.yml.backup

# 2. 8개 워커에 env_file 추가
# cvat_worker_utils (라인 125 부근)
sed -i '/cvat_worker_utils:/,/environment:/ {
  /depends_on: \*backend-deps/a\    env_file:\n      - .env
}' docker-compose.yml

# cvat_worker_import (라인 144 부근)
sed -i '/cvat_worker_import:/,/environment:/ {
  /depends_on: \*backend-deps/a\    env_file:\n      - .env
}' docker-compose.yml

# cvat_worker_export (라인 162 부근)
sed -i '/cvat_worker_export:/,/environment:/ {
  /depends_on: \*backend-deps/a\    env_file:\n      - .env
}' docker-compose.yml

# cvat_worker_annotation (라인 180 부근)
sed -i '/cvat_worker_annotation:/,/environment:/ {
  /depends_on: \*backend-deps/a\    env_file:\n      - .env
}' docker-compose.yml

# cvat_worker_webhooks (라인 198 부근)
sed -i '/cvat_worker_webhooks:/,/environment:/ {
  /depends_on: \*backend-deps/a\    env_file:\n      - .env
}' docker-compose.yml

# cvat_worker_quality_reports (라인 216 부근)
sed -i '/cvat_worker_quality_reports:/,/environment:/ {
  /depends_on: \*backend-deps/a\    env_file:\n      - .env
}' docker-compose.yml

# cvat_worker_chunks (라인 234 부근)
sed -i '/cvat_worker_chunks:/,/environment:/ {
  /depends_on: \*backend-deps/a\    env_file:\n      - .env
}' docker-compose.yml

# cvat_worker_consensus (라인 252 부근)
sed -i '/cvat_worker_consensus:/,/environment:/ {
  /depends_on: \*backend-deps/a\    env_file:\n      - .env
}' docker-compose.yml

# 3. 워커 재생성
echo "Recreating worker containers..."
docker compose up -d --force-recreate \
  cvat_worker_utils \
  cvat_worker_import \
  cvat_worker_chunks \
  cvat_worker_export \
  cvat_worker_annotation \
  cvat_worker_quality_reports \
  cvat_worker_webhooks \
  cvat_worker_consensus

# 4. 검증
echo "Waiting for workers to start..."
sleep 10

echo "Checking worker logs..."
for worker in import chunks export annotation; do
  echo "--- cvat_worker_$worker ---"
  docker logs cvat_worker_$worker --tail 5 2>&1 | grep -i "listening\|error" || true
done

echo "=== Fix complete ==="
```

### 수동 적용 (더 안전)

1. **docker-compose.yml 백업**
   ```bash
   cd ~/arobot_git/cvat
   cp docker-compose.yml docker-compose.yml.backup
   ```

2. **에디터로 docker-compose.yml 열기**
   ```bash
   nano docker-compose.yml
   # 또는
   vim docker-compose.yml
   ```

3. **각 워커 섹션 찾아서 수정**

   검색: `cvat_worker_`

   수정 전:
   ```yaml
   cvat_worker_XXX:
     container_name: cvat_worker_XXX
     image: cvat/server:${CVAT_VERSION:-dev}
     restart: always
     depends_on: *backend-deps
     environment:
   ```

   수정 후:
   ```yaml
   cvat_worker_XXX:
     container_name: cvat_worker_XXX
     image: cvat/server:${CVAT_VERSION:-dev}
     restart: always
     depends_on: *backend-deps
     env_file:
       - .env
     environment:
   ```

4. **저장 후 적용**
   ```bash
   docker compose up -d --force-recreate \
     cvat_worker_utils \
     cvat_worker_import \
     cvat_worker_chunks \
     cvat_worker_export \
     cvat_worker_annotation \
     cvat_worker_quality_reports \
     cvat_worker_webhooks \
     cvat_worker_consensus
   ```

## 주요 교훈

### 1. 컨테이너 상태 != 실제 작동
- `docker ps`로 "Up" 상태여도 내부 프로세스가 실패할 수 있음
- 반드시 `docker logs`로 실제 로그 확인 필요

### 2. 환경변수 상속 문제
- Docker Compose에서 `environment` 섹션은 상위에서 상속받지 않음
- 각 서비스마다 명시적으로 `env_file` 또는 `environment` 지정 필요
- YAML anchor (`*backend-env`)를 사용해도 `env_file`은 별도로 필요

### 3. 설정 변경 시 재시작 vs 재생성
- **`restart`**: 기존 컨테이너 프로세스만 재시작
- **`up -d`**: 설정이 바뀐 경우에만 재생성
- **`up -d --force-recreate`**: 무조건 재생성 (설정 변경 확실히 반영)

### 4. Django의 엄격한 보안 검사
- Django 4.0부터 `CSRF_TRUSTED_ORIGINS`는 스키마 필수
- 빈 문자열이나 스키마 없는 값은 즉시 거부
- 애플리케이션이 시작조차 안 되므로 조기 발견 가능

## 트러블슈팅

### "여전히 CSRF 에러 발생"

1. **env_file이 제대로 추가되었는지 확인**
   ```bash
   grep -A 10 "cvat_worker_import:" docker-compose.yml | grep "env_file"
   ```

   출력이 있어야 함:
   ```yaml
   env_file:
     - .env
   ```

2. **컨테이너가 재생성되었는지 확인**
   ```bash
   docker ps --format "{{.Names}}\t{{.CreatedAt}}"
   ```

   워커들의 Created 시간이 최근이어야 함

3. **환경변수가 실제로 로드되었는지 확인**
   ```bash
   docker exec cvat_worker_import printenv | grep CSRF_TRUSTED_ORIGINS
   ```

   출력 예:
   ```
   CSRF_TRUSTED_ORIGINS=http://100.112.85.13,http://100.112.85.13:8080,...
   ```

### "일부 워커만 작동함"

- 모든 8개 워커에 `env_file` 추가했는지 재확인
- 특정 워커만 빠뜨렸을 가능성
- `grep -n "cvat_worker_" docker-compose.yml`로 모든 워커 위치 확인

### "재생성 후에도 동일 에러"

1. **.env 파일 확인**
   ```bash
   cat .env | grep CSRF_TRUSTED_ORIGINS
   ```

2. **production.py 확인**
   ```bash
   grep CSRF_TRUSTED_ORIGINS cvat/settings/production.py
   ```

3. **Docker 캐시 문제일 수 있음**
   ```bash
   docker compose down
   docker compose up -d
   ```

## 예방 방법

### 템플릿 작성
새로운 워커 추가 시 항상 포함할 기본 템플릿:

```yaml
cvat_worker_<name>:
  container_name: cvat_worker_<name>
  image: cvat/server:${CVAT_VERSION:-dev}
  restart: always
  depends_on: *backend-deps
  env_file:              # ← 필수!
    - .env               # ← 필수!
  environment:
    <<: *backend-env
    NUMPROCS: 1
  command: run worker <queue_name>
  volumes:
    - cvat_data:/home/django/data
    - cvat_keys:/home/django/keys
    - cvat_logs:/home/django/logs
  networks:
    - cvat
```

### CI/CD 검증
Docker Compose 변경 시 자동 검증:

```bash
#!/bin/bash
# check-worker-env.sh

echo "Checking all workers have env_file..."

for worker in utils import export annotation webhooks quality_reports chunks consensus; do
  if ! grep -A 10 "cvat_worker_$worker:" docker-compose.yml | grep -q "env_file:"; then
    echo "ERROR: cvat_worker_$worker is missing env_file!"
    exit 1
  fi
done

echo "All workers have env_file ✓"
```

## 참고 자료
- Django CSRF Documentation: https://docs.djangoproject.com/en/4.0/ref/settings/#csrf-trusted-origins
- Docker Compose env_file: https://docs.docker.com/compose/environment-variables/set-environment-variables/#use-the-env_file-attribute
- CVAT GitHub: https://github.com/opencv/cvat
