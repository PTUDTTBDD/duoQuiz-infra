# DuoQuiz Infrastructure (`duoQuiz-infra`)

Kho điều phối hạ tầng Docker, **Docling PDF OCR Sidecar (Python)**, **Shared OpenAPI Contract** và hướng dẫn triển khai Production trên Cloud cho hệ thống **DuoQuiz** (tổ chức `PTUDTTBDD`).

## Hệ sinh thái 3 kho mã nguồn (`PTUDTTBDD`)

| Kho mã nguồn                                                        | Vai trò                                                                     |
| ------------------------------------------------------------------- | --------------------------------------------------------------------------- |
| [`duoQuiz-frontend`](https://github.com/PTUDTTBDD/duoQuiz-frontend) | Ứng dụng di động React Native / Expo                                        |
| [`duoQuiz-backend`](https://github.com/PTUDTTBDD/duoQuiz-backend)   | Backend API & BullMQ Worker (Node.js + Prisma)                              |
| [`duoQuiz-infra`](https://github.com/PTUDTTBDD/duoQuiz-infra)       | Docker Compose, Docling Sidecar, Shared OpenAPI Contract & Cloud Deployment |

---

## Kiến trúc triển khai tổng thể

```mermaid
flowchart TD
  APK["Android APK (DuoQuiz)"] -->|HTTPS 443| Caddy["Caddy Reverse Proxy (Auto SSL)"]
  APK -->|Presigned PUT/GET| R2["Cloudflare R2 (PDF & WebP)"]
  Caddy -->|127.0.0.1:4000| API["backend-api (Express)"]
  API --> PG["PostgreSQL 16"]
  API --> Redis["Redis 7 (BullMQ)"]
  Redis --> Worker["backend-worker (BullMQ)"]
  Worker --> PG
  Worker -->|HTTP 8001| Docling["docling-service (Python + PyTorch CPU + Tesseract)"]
  Docling --> R2
  Docling -->|Vision Math Refine| LLM["Gemini / OpenRouter"]
  Worker -->|Quiz Gen & Flag Verify| LLM
```

---

## Danh sách dịch vụ & Quy ước Port

| Container / Service          | Image / Nguồn build          | Port nội bộ (`duoquiz-net`) |     Port trên Host (Dev / Prod)      | Vai trò                                                             |
| ---------------------------- | ---------------------------- | :-------------------------: | :----------------------------------: | ------------------------------------------------------------------- |
| `duoquiz-postgres`           | `postgres:16-alpine`         |       `postgres:5432`       | Dev: `5434` · Prod: `127.0.0.1:5434` | Cơ sở dữ liệu chính (Prisma ORM)                                    |
| `duoquiz-redis`              | `redis:7-alpine` (AOF)       |        `redis:6379`         | Dev: `6379` · Prod: `127.0.0.1:6379` | Hàng đợi BullMQ & theo dõi tiến độ OCR                              |
| `duoquiz-docling`            | `./services/docling-service` |   `docling-service:8001`    |           `127.0.0.1:8001`           | Trích xuất PDF, OCR tiếng Việt/Anh, bounding box, render trang WebP |
| `duoquiz-api`                | `../duoQuiz-backend`         |     `backend-api:4000`      | Dev: `4000` · Prod: `127.0.0.1:4000` | REST API & Swagger Docs (`/api/v1/docs`)                            |
| `duoquiz-worker`             | `../duoQuiz-backend`         |              —              |            Không mở port             | BullMQ Worker xử lý PDF và sinh bộ Quiz nền                         |
| `duoquiz-minio` _(tùy chọn)_ | `cgr.dev/chainguard/minio`   |        `minio:9000`         |   `9000` (API) / `9001` (Console)    | Object Storage dự phòng khi chạy offline (`--profile minio`)        |

---

## Cấu trúc thư mục

```text
duoQuiz-infra/
├── docker-compose.yml            # Stack chính (Postgres, Redis, Docling, Backend API & Worker)
├── docker-compose.minio.yml      # Override chạy Object Storage cục bộ bằng MinIO (offline/CI)
├── .env.example                  # Mẫu toàn bộ biến môi trường cho hệ thống
├── contracts/
│   ├── openapi.json              # Đặc tả OpenAPI 3.1 dùng chung giữa Backend và Frontend
│   └── sync-frontend-types.mjs   # Script sinh src/api/generated/schema.d.ts cho duoQuiz-frontend
├── scripts/
│   ├── smoke-test.mjs            # Kiểm tra nhanh endpoint /api/v1/health
│   └── run-docling-build.ps1     # Hỗ trợ build image docling-service trên Windows
└── services/docling-service/     # FastAPI sidecar: PyTorch CPU, Docling, Poppler, Tesseract (vie+eng)
    ├── Dockerfile
    ├── pyproject.toml
    ├── app/                      # main.py, parser.py, page_renderer.py, math_vision_refiner.py, storage_client.py
    └── tests/                    # Unit test pytest (chunk merging, page classifier, math refiner, validation)
```

---

## Hướng dẫn cài đặt, build và chạy cục bộ (Mục 3.6)

### 1. Yêu cầu môi trường

- **Docker Engine** và **Docker Compose v2** (`docker compose version`).
- **RAM khuyến nghị:** tối thiểu **4 GB RAM** (khuyến nghị 8 GB+ hoặc có 4 GB swap) cho `docling-service` khi OCR tài liệu PDF dài.
- Đặt 2 kho mã nguồn **`duoQuiz-backend`** và **`duoQuiz-infra`** nằm **ngang hàng nhau** trong cùng thư mục cha (vì `docker-compose.yml` tham chiếu `../duoQuiz-backend`):
  ```text
  workspace/
  ├── duoQuiz-backend/
  ├── duoQuiz-infra/
  └── duoQuiz-frontend/
  ```

### 2. Cấu hình biến môi trường

```bash
cp .env.example .env
```

Điền đầy đủ các khóa dịch vụ trong `.env` _(không commit `.env` lên Git)_:

- **Object Storage (Cloudflare R2 mặc định):** `S3_ENDPOINT`, `S3_PUBLIC_ENDPOINT`, `S3_BUCKET`, `S3_ACCESS_KEY`, `S3_SECRET_KEY`.
- **LLM:** `GEMINI_API_KEY` và/hoặc `OPENROUTER_API_KEY`.
- **Auth & Email:** `JWT_ACCESS_SECRET`, `JWT_REFRESH_SECRET` (mỗi chuỗi ≥ 32 ký tự), `GOOGLE_CLIENT_ID`, cấu hình `SMTP_*`.

### 3. Khởi chạy toàn bộ hệ thống backend và infra bằng Docker

```bash
# Build và khởi động cả 5 service (lần đầu build docling-service mất ~4–7 phút)
docker compose up -d --build

# Chạy Prisma migration để khởi tạo bảng trong PostgreSQL
docker compose exec backend-api npx prisma migrate deploy

# Kiểm tra trạng thái healthy của tất cả container
docker compose ps
```

### 4. Các chế độ chạy bổ trợ

- **Chỉ bật hạ tầng nền (để chạy** `duoQuiz-backend` **trực tiếp bằng** `pnpm dev` **trên máy host):**
  Lệnh build dưới đây chỉ để chạy các image thuộc mục /infra. Còn mục /backend có thể chạy bằng lệnh pnpm dev tại relative path: /duoQuiz-backend

  ```bash
  docker compose up -d postgres redis docling-service
  ```

- **Chế độ offline / CI dùng MinIO thay Cloudflare R2:**
  - Ở chế độ này, khi upload file pdf lên hệ thống thì file .pdf cùng các hình ảnh hệ thống trích xuất trong file này sẽ được lưu tại minio cục bộ trong máy, tức là lưu local.
  - Lệnh build:

  ```bash
  docker compose --profile minio -f docker-compose.yml -f docker-compose.minio.yml up -d --build
  ```

  > _Lưu ý:_ Tránh upload PDF bằng MinIO vào cùng cơ sở dữ liệu PostgreSQL đang trỏ tới Cloudflare R2 để không tạo bản ghi trỏ tới tệp không tồn tại trên R2.

### 5. Kiểm tra nhanh (Smoke Test) & Kiểm thử Docling Service

```bash
# Smoke test API local (hoặc truyền API_URL cho server Cloud)
node scripts/smoke-test.mjs
API_URL=https://duoquiz-api-hcmut.duckdns.org/api/v1 node scripts/smoke-test.mjs

# Chạy unit test cho docling-service (Python 3.12+)
cd services/docling-service
python -m venv .venv
# Windows: .venv\Scripts\activate  |  Linux/macOS: source .venv/bin/activate
pip install -e . pytest
pytest
```

---

## Đồng bộ Shared OpenAPI Contract

Quy trình chuẩn mỗi khi API Backend thay đổi:

1. Xuất contract mới từ `duoQuiz-backend`:

   ```bash
   cd ../duoQuiz-backend && pnpm openapi:export
   ```

   _(Cập nhật tệp `duoQuiz-infra/contracts/openapi.json`.)_

2. Sinh lại TypeScript types ở `duoQuiz-frontend`:

   ```bash
   cd ../duoQuiz-frontend && pnpm api:sync
   ```

---

## Hướng dẫn triển khai Production trên Cloud VM (Oracle Cloud + Caddy HTTPS)

Hệ thống hiện được triển khai thực tế trên **Oracle Cloud (Singapore – `ap-singapore-1`)** chạy **Ubuntu LTS + Docker Compose + Caddy HTTPS** kết hợp **Cloudflare R2**, giúp ứng dụng `.apk` hoạt động ổn định 24/7 độc lập với máy cục bộ:

1. **Chuẩn bị VM & Tường lửa:**
   - Khuyến nghị tối thiểu **2 vCPU / 8 GB RAM / 100 GB đĩa** + tạo **4 GB swap** chống tràn RAM khi OCR PDF lớn.
   - Chỉ mở công khai cổng **`22` (SSH), `80` (HTTP), `443` (HTTPS)** trên cả Cloud Security List lẫn `iptables` nội bộ (`netfilter-persistent save`).

2. **Bảo mật cổng nội bộ trong `.env` Production:**
   - Đặt `NODE_ENV=production`, sinh mới `JWT_ACCESS_SECRET` & `JWT_REFRESH_SECRET` bằng `openssl rand -hex 32`.
   - Bắt buộc thêm tiền tố `127.0.0.1:` để Docker không lộ Postgres/Redis/API ra Internet:
     ```env
     POSTGRES_HOST_PORT=127.0.0.1:5434
     REDIS_HOST_PORT=127.0.0.1:6379
     BACKEND_PORT=127.0.0.1:4000
     ```

3. **Khởi chạy & Migration:**

   ```bash
   docker compose up -d --build
   docker compose exec backend-api npx prisma migrate deploy
   ```

4. **Cấu hình HTTPS tự động bằng Caddy (`/etc/caddy/Caddyfile`):**

   ```caddy
   duoquiz-api-hcmut.duckdns.org {
       reverse_proxy 127.0.0.1:4000
   }
   ```

   Chạy `sudo systemctl enable --now caddy && sudo systemctl reload caddy`, sau đó kiểm tra `https://duoquiz-api-hcmut.duckdns.org/api/v1/health`.

5. **Sao lưu, khôi phục & Giám sát an toàn:**
   - **Backup/Restore PostgreSQL chuẩn UTF-8 (không dùng chuyển hướng `>` trên PowerShell 5.1):** xuất định dạng nhị phân `pg_dump -Fc` bên trong container rồi chuyển bằng `docker cp` và nạp bằng `pg_restore`.
   - **Backup tự động hằng ngày (`crontab`):** chạy `pg_dump | gzip` lúc 02:00 sáng và tự xoay vòng giữ 7 ngày gần nhất.
   - **Giám sát Database & Container qua SSH Tunnel:** nối cổng `127.0.0.1:5434` (DBeaver / Prisma Studio) hoặc `127.0.0.1:9443` (Portainer CE) qua SSH để theo dõi trực quan mà không phải mở port ra ngoài.

---

## Bảo mật & Tài liệu dự án

- Tuyệt đối không commit `.env`, khóa SSH (`*.key`), khóa API hay thông tin đăng nhập vào Git.
