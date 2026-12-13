# Giải Tích HUST — Hệ thống Ôn luyện & Sinh đề Giải tích (DevSecOps & Observability)

[![DevSecOps CI/CD Pipeline](https://github.com/HuangNotCool/Project-I-Calculus-Application/actions/workflows/ci-cd.yml/badge.svg)](https://github.com/HuangNotCool/Project-I-Calculus-Application/actions/workflows/ci-cd.yml)
![Python](https://img.shields.io/badge/Python-3.11-3776AB?logo=python&logoColor=white)
![Flask](https://img.shields.io/badge/Flask-3.1.3-000000?logo=flask&logoColor=white)
![Docker](https://img.shields.io/badge/Docker-Compose-2496ED?logo=docker&logoColor=white)
![Azure](https://img.shields.io/badge/Microsoft_Azure-2_VMs-0078D4?logo=microsoftazure&logoColor=white)
![Observability](https://img.shields.io/badge/Observability-Prometheus%20%7C%20Grafana%20%7C%20Loki-F46800?logo=grafana&logoColor=white)

> **Đồ án II — Khoa Toán - Tin, Đại học Bách Khoa Hà Nội (HUST)**  
> **Đề tài:** *Nghiên cứu và triển khai quy trình DevOps kết hợp hệ thống giám sát Observability cho ứng dụng web ôn luyện và sinh đề thi giải tích*

| Thông tin | Chi tiết |
| :--- | :--- |
| **Sinh viên thực hiện** | Nguyễn Ngọc Hoàng |
| **Mã số sinh viên** | `20237335` |
| **Lớp** | `MI1-01-K68` |
| **Giảng viên hướng dẫn** | TS. Vũ Thành Nam |
| **Đơn vị** | Khoa Toán - Tin — Đại học Bách Khoa Hà Nội |

---

## Môi trường triển khai trực tuyến

| Dịch vụ | Đường dẫn | Ghi chú |
| :--- | :--- | :--- |
| **Ứng dụng Web (HTTPS)** | [https://huangcalculus.me](https://huangcalculus.me) | Cloudflare Proxy HTTPS + Azure VM 1 |
| **Giám sát Grafana (SRE)** | [http://monitor.huangcalculus.me:3000](http://monitor.huangcalculus.me:3000) | Bộ 3 Dashboard SRE trên Azure VM 2 |
| **Pipeline DevSecOps CI/CD** | [GitHub Actions Workflows](https://github.com/HuangNotCool/Project-I-Calculus-Application/actions) | Tự động Lint, SAST, SCA, Test, Trivy & Deploy |

---

## Kiến trúc hệ thống (2-VM Cloud & Observability)

Hệ thống được tách độc lập thành **2 máy ảo trên Microsoft Azure** nhằm bảo đảm tính sẵn sàng của hạ tầng giám sát: ngay cả khi máy chủ ứng dụng (VM 1) gặp sự cố hoặc quá tải, máy chủ giám sát (VM 2) vẫn hoạt động độc lập để ghi nhận trạng thái và gửi cảnh báo tức thời về Telegram.

```mermaid
flowchart LR
    Dev["Lập trình viên<br/>(git push main)"] --> GHA["GitHub Actions<br/>DevSecOps CI/CD<br/>flake8 · Bandit · pip-audit<br/>Pytest · Docker · Trivy"]
    GHA -->|"Push Images"| DH["Docker Hub<br/>giaitich-app<br/>giaitich-latex-worker"]
    GHA -->|"SSH Deploy"| VM1

    User["Người dùng<br/>(GV / SV / Admin)"] -->|"HTTPS"| CF["Cloudflare Edge<br/>DNS · SSL/TLS"]
    CF --> VM1

    subgraph VM1["Azure VM 1 — Application Node (docker-compose.app.yml)"]
        App["Flask + Gunicorn<br/>(giaitich-app, non-root)"]
        Worker["LaTeX Worker<br/>(TeX Live pdflatex)"]
        PG[("PostgreSQL 16")]
        RD[("Redis 7<br/>Cache · Rate Limit<br/>Feature Flags")]
        NE["Node Exporter"]
        PT["Promtail"]

        App --> PG
        App --> RD
        App -->|"HTTP nội bộ"| Worker
    end

    subgraph VM2["Azure VM 2 — Monitoring & ChatOps Node (docker-compose.monitoring.yml)"]
        Prom["Prometheus<br/>(Metrics & Alert Rules)"]
        Loki["Loki<br/>(JSON Structured Logs)"]
        AM["Alertmanager"]
        Graf["Grafana<br/>(3 Dashboard SRE)"]
        Bot["ChatOps Telegram Bot<br/>(Private RBAC)"]

        Prom --> AM
        Prom --> Graf
        Loki --> Graf
        Prom --> Bot
        Loki --> Bot
    end

    Prom -.->|"Scrape /metrics"| App
    Prom -.->|"Scrape /metrics"| Worker
    Prom -.->|"Scrape /metrics"| NE
    PT -.->|"Push JSON logs"| Loki
    AM -->|"Cảnh báo sự cố"| TG["Telegram Admin"]
    Bot <-->|"Lệnh 2 chiều &<br/>Báo cáo định kỳ"| TG
```

---

## Tính năng nổi bật

### 1. Ứng dụng Web Ôn luyện & Sinh đề Giải tích
- **Giảng viên**: Sinh đề trắc nghiệm Giải tích tự động bằng **SymPy** theo 6 chuyên đề & 3 mức độ khó, tùy biến mẫu LaTeX, lưu **Ngân hàng đề thi**, xuất file `.tex` và biên dịch `.pdf` qua microservice `latex-worker`, quản lý lớp học, duyệt sinh viên, xác minh MSSV, giao bài và chấm điểm tự động.
- **Sinh viên**: Tham gia lớp bằng mã lớp, làm bài kiểm tra trắc nghiệm trực tuyến có đồng hồ đếm ngược và bộ đếm câu đã chọn, tra cứu **Cẩm nang công thức Giải tích I** hiển thị bằng MathJax, theo dõi lịch bài tập và huy hiệu thành tựu.
- **Quản trị viên**: Phê duyệt tài khoản giảng viên, kiểm tra trạng thái hệ thống, sao lưu dữ liệu và điều khiển **Dynamic Feature Flags** lưu trên Redis (`pdf_export_enabled`, `random_exam_enabled`, `registration_enabled`) để bật/tắt tính năng nóng không cần khởi động lại server.

### 2. Quy trình DevSecOps & Bảo mật ứng dụng
- **Pipeline tự động trên GitHub Actions** ([.github/workflows/ci-cd.yml](.github/workflows/ci-cd.yml)):
  1. `flake8` — kiểm tra lỗi cú pháp nghiêm trọng.
  2. `Bandit` (SAST) — quét tĩnh mã nguồn Python (đạt **0 lỗi Medium/High**).
  3. `pip-audit` (SCA) — rà soát lỗ hổng CVE trong thư viện phụ thuộc (đạt **0 CVE**).
  4. `pytest` — chạy bộ kiểm thử tự động bao gồm bảo mật, phân quyền, health probes, feature flags và tài nguyên offline.
  5. `Docker Buildx` + `Trivy` — đóng gói container non-root, quét lỗ hổng Container Image và tự động triển khai qua SSH lên Azure VM 1.
- **Gia cố tầng ứng dụng & hạ tầng**:
  - Bộ đánh giá biểu thức toán học dựa trên **AST an toàn** (`safe_eval_math_expr` & `safe_parse_sympy_expr`), loại bỏ hoàn toàn `eval()` và `sp.sympify()` trên input người dùng.
  - Khóa biên dịch LaTeX bằng cờ `-no-shell-escape` kết hợp bộ lọc chặn các macro đọc/ghi tệp và thực thi lệnh (`\write18`, `\openin`, `\openout`, `\input{/etc/...}`, `\directlua`, `\usepackage{shellesc}`).
  - Gắn đầy đủ **7 HTTP Security Headers** (`CSP`, `HSTS`, `X-Frame-Options`, `X-Content-Type-Options`, `Referrer-Policy`, `Permissions-Policy`, `COOP`), cookie phiên `Secure; HttpOnly; SameSite=Lax`, chống CSRF toàn cục, Rate Limiting dùng Redis đọc đúng IP thật sau Cloudflare (`CF-Connecting-IP` + `ProxyFix`).
  - Khóa truy cập công khai từ Internet vào `/metrics`, `/api/alerts/webhook` và `latex-worker /compile` (chỉ cho phép mạng nội bộ, IP Monitoring VM hoặc token xác thực).

### 3. Hệ thống Observability & ChatOps Telegram
- **Bộ 3 Dashboard Grafana chuẩn SRE** ([grafana/dashboards/](grafana/dashboards/)):
  - `01 · Trung tâm Giám sát`: Trạng thái dịch vụ, SLO %, Traffic HTTP theo mã `2xx/3xx/4xx/5xx`, độ trễ phân vị **`P50 / P95 / P99`**, tỷ lệ lỗi, Top API, chỉ số SymPy & LaTeX Worker, 4 đồng hồ tài nguyên và luồng log trực tiếp.
  - `02 · Hạ tầng & Tiến trình`: Phân tích theo phương pháp **USE** (CPU User/System/IOWait/Steal, RAM Used/Buffers/Cache/Available, Network RX/TX, Disk I/O, RAM RSS & Open FDs của tiến trình Python).
  - `03 · Nhật ký & Bảo mật`: Thống kê mật độ log theo mức độ (`INFO/WARNING/ERROR`), đếm sự kiện chặn bảo mật (`403`, `429`, payload bị từ chối) và luồng tra cứu log Loki.
- **Cảnh báo tự động & ChatOps Bot (`giaitich-telegram-bot`)**:
  - Alertmanager gửi cảnh báo sự cố (`InstanceDown`, `HighLatexCompileTime`, `HighHttpErrorRate`, `HighCPUUsage`, `HighMemoryUsage`) về Telegram.
  - Bot tương tác 2 chiều siêu nhẹ (~18 MB RAM) hỗ trợ Menu 3 gạch (`/`), nút bấm Inline, báo cáo định kỳ mỗi 30 phút (`/report`), giờ yên tĩnh ban đêm (`/quiet`), ẩn menu toàn cục với người lạ (**Private Menu Scope**), phân quyền Admin (`/users`, `/allow`, `/revoke`) và cảnh báo xâm nhập duyệt 1 chạm.

---

## Cấu trúc thư mục

```text
.
├── .github/workflows/ci-cd.yml      # Pipeline DevSecOps CI/CD (Lint, Bandit, pip-audit, Pytest, Trivy, SSH CD)
├── app.py                           # Ứng dụng Web Flask chính, API, RBAC, Security Headers, Prometheus Metrics
├── models.py                        # Mô hình dữ liệu SQLAlchemy (User, Class, ExamBank, Assignment, Submission...)
├── random_exam.py                   # Động cơ sinh đề Giải tích tự động bằng SymPy
├── latex_worker.py                  # Microservice biên dịch LaTeX -> PDF độc lập (TeX Live)
├── monitoring_bot/
│   ├── telegram_bot.py              # ChatOps Telegram SRE Bot (Private RBAC, Menu Scope, Scheduler)
│   └── Dockerfile.bot               # Container siêu nhẹ cho Telegram Bot (~18MB RAM)
├── templates/ & static/             # Giao diện Responsive (Light/Dark Mode, MathJax, Bootstrap, CodeMirror offline)
├── prometheus/                      # Cấu hình scrape Prometheus & bộ quy tắc cảnh báo alert_rules.yml
├── alertmanager/                    # Cấu hình định tuyến cảnh báo Alertmanager -> Telegram & Webhook
├── promtail/                        # Cấu hình thu thập log JSON từ ứng dụng đẩy sang Loki
├── grafana/
│   ├── provisioning/                # Tự động nạp Datasources (Prometheus, Loki) & Dashboards
│   └── dashboards/                  # 3 Dashboard SRE: giaitich_overview, giaitich_infra, giaitich_logs_security
├── tests/                           # Bộ kiểm thử tự động Pytest (78 test: bảo mật, bot, observability, nghiệp vụ)
├── simulate.py                      # Công cụ CLI sinh dữ liệu kiểm thử & đo Benchmark tải thực tế
├── simulate_gui.py                  # Giao diện Tkinter nhẹ điều khiển công cụ sinh tải
├── run_simulator_gui.bat            # Phím tắt mở nhanh Simulator GUI trên Windows
├── Dockerfile & Dockerfile.worker   # Docker image non-root cho Web App và LaTeX Worker
├── docker-compose.yml               # Triển khai toàn bộ stack trên 1 máy (Local Demo)
├── docker-compose.app.yml           # Triển khai nút Ứng dụng (Azure VM 1)
├── docker-compose.monitoring.yml    # Triển khai nút Giám sát & ChatOps Bot (Azure VM 2)
└── .env.example                     # Mẫu biến môi trường theo chuẩn 12-Factor App
```

---

## Hướng dẫn cài đặt & vận hành

### 1. Chạy đầy đủ toàn bộ hệ thống trên máy cục bộ (Docker Compose)

```bash
cp .env.example .env
# Chỉnh sửa SECRET_KEY và các thông tin cấu hình trong .env nếu cần
docker compose up -d --build
```

Sau khi khởi động:
- Ứng dụng Web: `http://localhost:5000` (kiểm tra sẵn sàng tại `/ready`)
- Grafana: `http://localhost:3000`
- Prometheus: `http://localhost:9090`

### 2. Triển khai mô hình 2 máy chủ độc lập (Production trên Cloud)

**Trên máy chủ Ứng dụng (VM 1):**
```bash
docker compose -f docker-compose.app.yml up -d --build
```

**Trên máy chủ Giám sát (VM 2):**
```bash
# Đặt token bot vào alertmanager/telegram_bot_token và cấu hình biến môi trường cần thiết
docker compose -f docker-compose.monitoring.yml up -d --build
```

### 3. Chạy phát triển cục bộ (không dùng Docker)

```bash
python -m venv env
# Windows PowerShell:
.\env\Scripts\Activate.ps1
# Linux / macOS:
# source env/bin/activate

pip install -r requirements.txt
python app.py
```

---

## Kiểm thử tự động, Quét bảo mật & Đo hiệu năng

### Chạy Lint, SAST, SCA và Unit Test

```bash
# Kiểm tra cú pháp nghiêm trọng
flake8 . --count --select=E9,F63,F7,F82 --show-source --statistics --exclude=env,tmp,.git,__pycache__,dist,build

# Quét bảo mật tĩnh mã nguồn Python (SAST)
bandit -r app.py latex_worker.py models.py random_exam.py monitoring_bot/telegram_bot.py -ll

# Kiểm tra lỗ hổng thư viện phụ thuộc (SCA)
pip-audit --local

# Chạy bộ kiểm thử tự động
pytest -v
```

### Chạy công cụ sinh tải & đo Benchmark (`simulate.py` / GUI)

```bash
# Chế độ Demo tổng hợp hướng vào môi trường Azure HTTPS
python simulate.py --azure --mode demo

# Chế độ chịu tải đồng thời (4 luồng trong 20 giây)
python simulate.py --azure --mode load --workers 4 --duration 20

# Hoặc mở giao diện đồ họa trên Windows:
.\run_simulator_gui.bat
```

### Tóm tắt kết quả kiểm chứng thực tế

| Hạng mục kiểm chứng | Kết quả ghi nhận |
| :--- | :--- |
| **Static Analysis (`Bandit -ll`)** | `0` lỗi Medium, `0` lỗi High (trên 7.680 dòng Python) |
| **Dependency Audit (`pip-audit`)** | `0` lỗ hổng CVE |
| **Automated Tests (`pytest`)** | Toàn bộ test bảo mật, observability, ChatOps bot và nghiệp vụ đạt **100%** |
| **Load Test trên Azure (`4 workers × 20s`)** | `111/111` yêu cầu thành công (**100%**), Throughput `4.84 req/s`, độ trễ trung bình `421.6 ms`, `P95 = 1158.6 ms` |
| **ChatOps Telegram Bot (VM 2)** | Hoạt động ổn định với `~18.5 MiB RAM` (giới hạn cứng `48 MiB`), `0.00%` CPU khi nhàn rỗi |
