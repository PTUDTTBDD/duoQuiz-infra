# Khai báo sử dụng AI trong kho mã nguồn `duoQuiz-infra`

> **Môn học:** CO3043 -- Phát triển Ứng dụng trên Thiết bị Di động (HK261)
> **Nhóm thực hiện:** Nhóm 05 -- _Thanh tịnh gặp 5 yêu tinh_ (Lớp L01)
> **Kho mã nguồn:** [`PTUDTTBDD/duoQuiz-infra`](https://github.com/PTUDTTBDD/duoQuiz-infra)
> **Căn cứ:** Mục 5.1--5.4 (_Sử dụng AI, quyền tác giả và đóng góp của sinh viên_), Đề Bài tập lớn 3.

---

## 1. Quy ước mức độ đóng góp của AI

| Mức    | Mô tả                                                                                                                                                                    |
| ------ | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| **L0** | **Thực hiện độc lập:** Sinh viên tự hoàn thành toàn bộ công việc không dùng AI.                                                                                          |
| **L1** | **Có AI hỗ trợ:** AI gợi ý, giải thích, rà soát hoặc hỗ trợ gỡ lỗi; sinh viên thực hiện phần việc chính.                                                                 |
| **L2** | **AI tạo nội dung với đóng góp đáng kể của sinh viên:** AI tạo khung mã/test ban đầu; sinh viên thiết kế, phát triển phần logic còn lại, tích hợp thực tế và kiểm chứng. |
| **L3** | **Phần lớn công việc do AI tạo:** AI tạo phần lớn kết quả với chỉnh sửa hạn chế từ sinh viên.                                                                            |

---

## 2. Bảng khai báo chi tiết theo mô-đun và hạng mục

_(Lưu ý: Bỏ qua các gợi ý tự động hoàn thành mã thông thường và chỉnh sửa định dạng nhỏ theo Mục 5.3. Thành viên phụ trách đối chiếu theo lịch sử commit/PR thực tế của kho mã nguồn; nhóm có thể rà soát và bổ sung tên thành viên phối hợp nếu cần trước khi nộp.)_

| Mô-đun / Tệp liên quan                                                                                                                                | Công cụ AI & Mức độ        | Đóng góp của AI                                                                                                                                              | Đóng góp của sinh viên                                                                                                                                                                                                           | Thành viên phụ trách                                 | Bằng chứng Commit / PR & Kiểm chứng                                                                                                   |
| ----------------------------------------------------------------------------------------------------------------------------------------------------- | -------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------ | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ---------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------- |
| **Điều phối Docker Compose & Môi trường triển khai (`docker-compose.yml`, `docker-compose.minio.yml`, `.env.example`)**                               | ChatGPT / Claude -- **L1** | Gợi ý cấu hình healthcheck container, mạng nội bộ `duoquiz-net`, profile MinIO cho offline/CI và cấu hình bind `127.0.0.1` bảo mật cổng production.          | Tự dựng và vận hành toàn bộ stack 5 service trên Oracle Cloud VM (`ap-singapore-1`), cấu hình tường lửa `iptables`, 4 GB swap, Caddy Auto-HTTPS (`duoquiz-api-hcmut.duckdns.org`) và `crontab` backup PostgreSQL lúc 02:00 sáng. | Hồ Chí Công (`2310370`), Nguyễn Huy Phúc (`2312696`) | Nhánh `feat/m2-pdf-pipeline`, `scripts/smoke-test.mjs` trả `HTTP 200 OK` (4/4 dịch vụ `"ok"`).                                        |
| **Dịch vụ Docling OCR Sidecar (`services/docling-service/app/main.py`, `parser.py`, `page_renderer.py`, `progress_tracker.py`, `storage_client.py`)** | Claude / Codex -- **L2**   | Hỗ trợ viết khung FastAPI sidecar, cấu hình Dockerfile cài PyTorch CPU + Poppler + Tesseract và gợi ý logic gộp chunk/tính tọa độ `bbox` chuẩn hóa `[0..1]`. | Tự nâng cấp `tessdata_best` (`vie+eng`) cải thiện OCR tiếng Việt, thiết kế cơ chế chia đợt Docling chống tràn RAM cho PDF tới 250 trang, tối ưu render & upload WebP song song (10 workers) và báo cáo tiến độ qua Redis.        | Hồ Chí Công (`2310370`)                              | Commit `eef8ecf`, `8493d9d`, PR `#2`; `tests/test_pdf_validation.py`, `tests/test_chunk_merging.py`, `tests/test_page_classifier.py`. |
| **Bộ lọc cứu công thức toán học (`services/docling-service/app/math_vision_refiner.py`)**                                                             | Claude / Codex -- **L2**   | Tạo khung gọi Vision LLM qua OpenRouter, parser bóc tách khối LaTeX và gợi ý unit test nhận diện trang lỗi font MathType.                                    | Tự phát hiện vấn đề slide môn kỹ thuật bị lỗi font công thức khi trích xuất PDF, tinh chỉnh ngưỡng chống kích hoạt nhầm trên đề thi CS/báo cáo tiếng Việt thường và đảm bảo giữ nguyên `bbox`/ảnh gốc của Docling.               | Hồ Chí Công (`2310370`)                              | Commit `f56c1d4`, PR `#2`; `tests/test_math_vision_refiner.py` (6/6 test PASS).                                                       |
| **Đồng bộ hợp đồng OpenAPI & Script kiểm tra (`contracts/sync-frontend-types.mjs`, `scripts/smoke-test.mjs`, `scripts/run-docling-build.ps1`)**       | ChatGPT / Codex -- **L2**  | Tạo khung script sinh TypeScript types từ `contracts/openapi.json` và script smoke test endpoint `/health`.                                                  | Tự duy trì quy trình đồng bộ hợp đồng qua các cột mốc M1--M4, kiểm chứng loại bỏ sai lệch schema giữa `duoQuiz-backend` và `duoQuiz-frontend`.                                                                                   | Hồ Chí Công (`2310370`), Nguyễn Huy Phúc (`2312696`) | Commit `0162627`, `d2754a8`, PR `#3`, `#4`, `#5`.                                                                                     |
| **Tài liệu triển khai & `README.md`**                                                                                                                 | ChatGPT / Gemini -- **L1** | Gợi ý sơ đồ Mermaid tổng quan hạ tầng và rà soát trình bày hướng dẫn triển khai Cloud/backup UTF-8.                                                          | Tự kiểm chứng từng lệnh triển khai thực tế trên Ubuntu LTS, Oracle Cloud, Caddy và Windows PowerShell.                                                                                                                           | Hồ Chí Công (`2310370`)                              | Commit `17dca5f`.                                                                                                                     |

---

## 3. Quy trình kiểm chứng của nhóm

1. **Kiểm thử đơn vị cho Docling Sidecar (`pytest`):**
   - Bộ kiểm thử gồm 4 tệp: `test_math_vision_refiner.py` (**6/6 PASS** độc lập bằng Python 3.12), cùng `test_chunk_merging.py`, `test_page_classifier.py`, `test_pdf_validation.py` (chạy bên trong môi trường có đầy đủ `docling` và `pdf2image` của container `duoquiz-docling`).
2. **Smoke Test trên môi trường Production thực tế:**
   - Chạy `API_URL=https://duoquiz-api-hcmut.duckdns.org/api/v1 node scripts/smoke-test.mjs` trả về `Health status: 200` xác nhận `postgres: "ok"`, `redis: "ok"`, `storage: "ok"`, `docling: "ok"`, `maxPdfPages: 250`, `maxPdfSizeBytes: 26214400`.
3. **Kiểm chứng vận hành độc lập:** Xác minh tệp APK Android cài trên điện thoại Android thật có thể upload PDF, sau đó hệ thống chạy OCR thông qua `duoquiz-docling`, lưu trữ trên Cloudflare R2 và truy xuất ảnh WebP ổn định không phụ thuộc máy cục bộ (local).
