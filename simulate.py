"""
CÔNG CỤ SINH DỮ LIỆU KIỂM THỬ & ĐO HIỆU NĂNG THỰC TẾ (LOAD & OBSERVABILITY GENERATOR v2)
----------------------------------------------------------------------------------------
Hỗ trợ cả môi trường Local (http://127.0.0.1:5000) và Azure Cloud Production.
Hoàn toàn dùng thư viện chuẩn Python (không cần cài thêm package ngoài).

Chức năng chính:
1. Auto-Bootstrap: Tự động đăng ký & nhờ Admin duyệt tài khoản giảng viên test nếu chưa tồn tại.
2. Health Probes Check: Kiểm tra /live, /ready (DB, Redis, LaTeX Worker) và /metrics.
3. Multi-threaded Load / Soak Generator: Giả lập nhiều người dùng đồng thời bằng ThreadPoolExecutor
   (Web traffic 200, SymPy sinh đề dễ/khó, biên dịch PDF qua latex-worker, lỗi 404 có kiểm soát).
4. Dynamic Feature Flags E2E Verification: Dùng Admin API bật/tắt cờ runtime -> xác minh HTTP 503
   và tự động bật lại HTTP 200 không cần restart server.
5. Benchmark Summary Report: Tính toán Throughput (RPS), tỷ lệ thành công, độ trễ Min/Avg/P50/P95/Max,
   phân bố HTTP status code và xuất báo cáo JSON phục vụ phân tích / báo cáo đồ án.
"""

import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
import copy
from datetime import datetime, timezone
import http.cookiejar
import json
import math
import os
import random
import re
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

if sys.platform == 'win32':
    try:
        sys.stdout.reconfigure(encoding='utf-8', errors='replace')
        sys.stderr.reconfigure(encoding='utf-8', errors='replace')
    except Exception:
        pass

DEFAULT_BASE_URL = os.getenv('GIAITICH_URL', 'http://127.0.0.1:5000').rstrip('/')
AZURE_DEFAULT_URL = 'https://huangcalculus.me'
DEFAULT_TEACHER_USER = os.getenv('SIMULATE_TEACHER_USER', 'bot_teacher')
DEFAULT_TEACHER_PASS = os.getenv('SIMULATE_TEACHER_PASS', 'BotTeacher123!')
DEFAULT_TEACHER_NAME = 'Giảng Viên Kiểm Thử Tự Động'
DEFAULT_ADMIN_USER = os.getenv('DEFAULT_ADMIN_USERNAME', 'admin')
DEFAULT_ADMIN_PASS = os.getenv('DEFAULT_ADMIN_PASSWORD', 'hustoneloveonefuture')


def percentile(sorted_values, pct):
    """Compute linear-interpolated percentile from a sorted list of floats."""
    if not sorted_values:
        return 0.0
    if len(sorted_values) == 1:
        return float(sorted_values[0])
    rank = (pct / 100.0) * (len(sorted_values) - 1)
    low = math.floor(rank)
    high = math.ceil(rank)
    if low == high:
        return float(sorted_values[int(rank)])
    weight = rank - low
    return float(sorted_values[low] * (1.0 - weight) + sorted_values[high] * weight)


class MetricsCollector:
    """Thread-safe collector for real HTTP benchmark metrics."""

    def __init__(self):
        self._lock = threading.Lock()
        self.started_at = time.monotonic()
        self.started_iso = datetime.now(timezone.utc).isoformat()
        self.records = []

    def record(self, category, endpoint, status_code, latency_ms, ok, detail=''):
        with self._lock:
            self.records.append({
                'category': category,
                'endpoint': endpoint,
                'status_code': int(status_code),
                'latency_ms': round(float(latency_ms), 2),
                'ok': bool(ok),
                'detail': str(detail or ''),
            })

    def summarize(self, elapsed_seconds=None):
        with self._lock:
            items = list(self.records)

        total_elapsed = max(
            float(elapsed_seconds if elapsed_seconds is not None else (time.monotonic() - self.started_at)),
            0.001,
        )
        total = len(items)
        ok_count = sum(1 for item in items if item['ok'])
        latencies = sorted(item['latency_ms'] for item in items)
        status_counts = Counter(str(item['status_code']) for item in items)

        by_category = {}
        categories = sorted({item['category'] for item in items})
        for cat in categories:
            cat_items = [item for item in items if item['category'] == cat]
            cat_lats = sorted(item['latency_ms'] for item in cat_items)
            cat_ok = sum(1 for item in cat_items if item['ok'])
            by_category[cat] = {
                'count': len(cat_items),
                'ok_count': cat_ok,
                'success_rate_pct': round((cat_ok / len(cat_items)) * 100.0, 2) if cat_items else 0.0,
                'avg_ms': round(sum(cat_lats) / len(cat_lats), 2) if cat_lats else 0.0,
                'p50_ms': round(percentile(cat_lats, 50), 2),
                'p95_ms': round(percentile(cat_lats, 95), 2),
                'max_ms': round(max(cat_lats), 2) if cat_lats else 0.0,
            }

        return {
            'started_at': self.started_iso,
            'finished_at': datetime.now(timezone.utc).isoformat(),
            'elapsed_seconds': round(total_elapsed, 2),
            'total_requests': total,
            'ok_requests': ok_count,
            'success_rate_pct': round((ok_count / total) * 100.0, 2) if total else 0.0,
            'throughput_rps': round(total / total_elapsed, 2),
            'latency_ms': {
                'min': round(min(latencies), 2) if latencies else 0.0,
                'avg': round(sum(latencies) / total, 2) if total else 0.0,
                'p50': round(percentile(latencies, 50), 2),
                'p95': round(percentile(latencies, 95), 2),
                'p99': round(percentile(latencies, 99), 2),
                'max': round(max(latencies), 2) if latencies else 0.0,
            },
            'status_codes': dict(sorted(status_counts.items())),
            'by_category': by_category,
        }


def print_summary_report(summary, base_url):
    lat = summary['latency_ms']
    print('\n' + '=' * 72)
    print('  BÁO CÁO TỔNG KẾT KIỂM THỬ & ĐO HIỆU NĂNG (BENCHMARK SUMMARY)')
    print('=' * 72)
    print(f"  Target URL      : {base_url}")
    print(f"  Thời gian chạy  : {summary['elapsed_seconds']}s")
    print(f"  Tổng requests   : {summary['total_requests']} (Thành công theo kỳ vọng: {summary['ok_requests']} | {summary['success_rate_pct']}%)")
    print(f"  Thông lượng     : {summary['throughput_rps']} req/s")
    print(f"  Độ trễ (ms)     : min={lat['min']} | avg={lat['avg']} | p50={lat['p50']} | p95={lat['p95']} | p99={lat['p99']} | max={lat['max']}")
    print(f"  Mã HTTP         : {summary['status_codes']}")
    if summary['by_category']:
        print('-' * 72)
        print(f"  {'Nhóm tác vụ':<22} {'SL':>5} {'OK%':>7} {'Avg(ms)':>9} {'P95(ms)':>9} {'Max(ms)':>9}")
        print('-' * 72)
        for cat, stats in summary['by_category'].items():
            print(
                f"  {cat:<22} {stats['count']:>5} {stats['success_rate_pct']:>6.1f}% "
                f"{stats['avg_ms']:>9.1f} {stats['p95_ms']:>9.1f} {stats['max_ms']:>9.1f}"
            )
    print('=' * 72)


class RealAppTrigger:
    """HTTP client wrapper supporting CSRF, auth sessions, auto-bootstrap, and metrics."""

    def __init__(
        self,
        base_url=DEFAULT_BASE_URL,
        username=DEFAULT_TEACHER_USER,
        password=DEFAULT_TEACHER_PASS,
        admin_user=DEFAULT_ADMIN_USER,
        admin_password=DEFAULT_ADMIN_PASS,
        timeout=30,
        collector=None,
    ):
        self.base_url = base_url.rstrip('/')
        self.username = username
        self.password = password
        self.admin_user = admin_user
        self.admin_password = admin_password
        self.timeout = timeout
        self.collector = collector or MetricsCollector()
        self.cookie_jar = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(self.cookie_jar))
        self.opener.addheaders = [('User-Agent', 'GiaiTich-HUST-Simulator/2.0')]
        self.csrf_token = None
        self.is_logged_in = False

    def clone_session(self):
        """Create a thread-isolated client sharing the authenticated Flask session cookies."""
        cloned = RealAppTrigger(
            base_url=self.base_url,
            username=self.username,
            password=self.password,
            admin_user=self.admin_user,
            admin_password=self.admin_password,
            timeout=self.timeout,
            collector=self.collector,
        )
        for cookie in self.cookie_jar:
            cloned.cookie_jar.set_cookie(copy.copy(cookie))
        cloned.csrf_token = self.csrf_token
        cloned.is_logged_in = self.is_logged_in
        return cloned

    @staticmethod
    def _extract_csrf(html):
        match = re.search(r'name=["\']_csrf_token["\']\s+value=["\']([^"\']+)["\']', html)
        if match:
            return match.group(1)
        match_meta = re.search(r'name=["\']csrf-token["\']\s+content=["\']([^"\']+)["\']', html)
        if match_meta:
            return match_meta.group(1)
        return None

    def _request(self, path, method='GET', data=None, headers=None, category='http', expect_statuses=(200,)):
        url = f'{self.base_url}{path}'
        req = urllib.request.Request(url, data=data, method=method)
        for key, value in (headers or {}).items():
            req.add_header(key, value)
        t0 = time.monotonic()
        try:
            with self.opener.open(req, timeout=self.timeout) as resp:
                body = resp.read().decode('utf-8', errors='ignore')
                elapsed_ms = (time.monotonic() - t0) * 1000.0
                status = resp.status
                final_url = resp.geturl()
                ok = status in expect_statuses
                self.collector.record(category, path, status, elapsed_ms, ok)
                return status, body, final_url, elapsed_ms
        except urllib.error.HTTPError as exc:
            body = exc.read().decode('utf-8', errors='ignore')
            elapsed_ms = (time.monotonic() - t0) * 1000.0
            ok = exc.code in expect_statuses
            self.collector.record(category, path, exc.code, elapsed_ms, ok, detail=str(exc))
            return exc.code, body, url, elapsed_ms
        except Exception as exc:
            elapsed_ms = (time.monotonic() - t0) * 1000.0
            self.collector.record(category, path, 0, elapsed_ms, False, detail=str(exc))
            return 0, str(exc), url, elapsed_ms

    def check_health_probes(self):
        """Check /live, /ready, and /metrics endpoints."""
        print(f'\n>>> [HEALTH] Kiểm tra độ sẵn sàng của hệ thống tại {self.base_url}...')
        live_status, live_body, _, live_ms = self._request('/live', category='health_probes', expect_statuses=(200,))
        ready_status, ready_body, _, ready_ms = self._request('/ready', category='health_probes', expect_statuses=(200,))
        metrics_status, metrics_body, _, metrics_ms = self._request('/metrics', category='health_probes', expect_statuses=(200, 403))

        try:
            ready_json = json.loads(ready_body)
            checks = ready_json.get('checks', {})
        except Exception:
            checks = {}

        print(f'    /live    -> HTTP {live_status} ({live_ms:.1f}ms)')
        print(f'    /ready   -> HTTP {ready_status} ({ready_ms:.1f}ms) | checks={checks}')
        if metrics_status == 403:
            print(f'    /metrics -> HTTP 403 ({metrics_ms:.1f}ms) | Đã khóa truy cập công khai từ Internet (Bảo mật OK)')
        else:
            print(f'    /metrics -> HTTP {metrics_status} ({metrics_ms:.1f}ms) | {len(metrics_body.splitlines())} dòng metric')
        return live_status == 200 and ready_status == 200

    def login_credentials(self, username, password, expected_dashboard=None, silent=False):
        """Log in with arbitrary credentials and refresh CSRF token."""
        status, html, _, _ = self._request('/login', category='auth', expect_statuses=(200,))
        if status != 200:
            if not silent:
                print(f'[!] Không truy cập được trang /login (HTTP {status}).')
            return False

        csrf = self._extract_csrf(html)
        if not csrf:
            if not silent:
                print('[!] Không tìm thấy CSRF token trên trang /login.')
            return False
        self.csrf_token = csrf

        form_data = urllib.parse.urlencode({
            'username': username,
            'password': password,
            '_csrf_token': self.csrf_token,
        }).encode('utf-8')

        status, body, final_url, _ = self._request(
            '/login',
            method='POST',
            data=form_data,
            headers={'Content-Type': 'application/x-www-form-urlencoded'},
            category='auth',
            expect_statuses=(200,),
        )
        if status != 200 or '/login' in final_url:
            if not silent:
                print(f'[!] Đăng nhập "{username}" không thành công (URL cuối: {final_url}).')
            return False

        if expected_dashboard and expected_dashboard not in final_url:
            if not silent:
                print(f'[!] Tài khoản "{username}" không vào đúng trang {expected_dashboard} (URL: {final_url}).')
            return False

        new_csrf = self._extract_csrf(body)
        if new_csrf:
            self.csrf_token = new_csrf
        self.is_logged_in = True
        if not silent:
            print(f'[+] Đăng nhập "{username}" THÀNH CÔNG -> {final_url}')
        return True

    def bootstrap_teacher_account(self):
        """Auto-register bot_teacher and approve via admin account if missing on target server."""
        print(f'[*] Đang tự động khởi tạo & duyệt tài khoản giảng viên test "{self.username}"...')
        # 1. Register teacher (ignore 409 if already registered and waiting for approval)
        reg_client = RealAppTrigger(base_url=self.base_url, timeout=self.timeout, collector=self.collector)
        status, html, _, _ = reg_client._request('/register', category='bootstrap', expect_statuses=(200, 503))
        if status == 503:
            print('[!] Tính năng đăng ký đang bị tắt qua Feature Flag nên không thể tự tạo bot_teacher.')
            return False
        csrf = reg_client._extract_csrf(html)
        if csrf:
            reg_payload = urllib.parse.urlencode({
                '_csrf_token': csrf,
                'role': 'teacher',
                'full_name': DEFAULT_TEACHER_NAME,
                'username': self.username,
                'password': self.password,
                'confirm_password': self.password,
            }).encode('utf-8')
            reg_status, _, _, _ = reg_client._request(
                '/register',
                method='POST',
                data=reg_payload,
                headers={'Content-Type': 'application/x-www-form-urlencoded'},
                category='bootstrap',
                expect_statuses=(200, 302, 409),
            )
            print(f'    -> Đăng ký {self.username}: HTTP {reg_status}')

        # 2. Log in as admin and approve the teacher account if pending
        admin_client = RealAppTrigger(
            base_url=self.base_url,
            username=self.admin_user,
            password=self.admin_password,
            timeout=self.timeout,
            collector=self.collector,
        )
        if not admin_client.login_credentials(self.admin_user, self.admin_password, expected_dashboard='admin-dashboard', silent=True):
            print('[!] Không đăng nhập được bằng tài khoản Admin để tự duyệt bot_teacher.')
            return False

        dash_status, dash_html, _, _ = admin_client._request('/admin-dashboard', category='bootstrap', expect_statuses=(200,))
        if dash_status != 200:
            return False
        admin_csrf = admin_client._extract_csrf(dash_html) or admin_client.csrf_token

        pattern = (
            r'<code>' + re.escape(self.username) + r'</code>'
            r'.*?action=["\'](/admin/teachers/\d+/approve)["\']'
        )
        match = re.search(pattern, dash_html, flags=re.DOTALL)
        if match:
            approve_path = match.group(1)
            approve_data = urllib.parse.urlencode({'_csrf_token': admin_csrf or ''}).encode('utf-8')
            ap_status, _, _, _ = admin_client._request(
                approve_path,
                method='POST',
                data=approve_data,
                headers={'Content-Type': 'application/x-www-form-urlencoded'},
                category='bootstrap',
                expect_statuses=(200, 302),
            )
            print(f'    -> Admin duyệt {self.username} ({approve_path}): HTTP {ap_status}')
        else:
            print(f'    -> Tài khoản {self.username} không nằm trong danh sách chờ duyệt (có thể đã được duyệt).')
        return True

    def login(self, allow_bootstrap=True):
        print(f'[*] Đang kết nối tới Web {self.base_url}...')
        if self.login_credentials(self.username, self.password, expected_dashboard='teacher-dashboard'):
            return True
        if allow_bootstrap and self.bootstrap_teacher_account():
            return self.login_credentials(self.username, self.password, expected_dashboard='teacher-dashboard')
        return False

    def trigger_sympy_exam(self, difficulty='hard', quantity=5, variant_count=1, verbose=True):
        """Kích hoạt SymPy giải toán và sinh đề thi thật trên server."""
        if not self.is_logged_in and not self.login():
            return False

        if verbose:
            print(f'\n>>> [SYMPY] Sinh {quantity} câu Giải tích (độ khó: {difficulty.upper()}, {variant_count} mã đề)...')

        data = urllib.parse.urlencode({
            '_csrf_token': self.csrf_token or '',
            'exam_title': f'Đề thi Thực nghiệm {difficulty.capitalize()}',
            'difficulty': difficulty,
            'quantity': quantity,
            'seed': random.randint(1, 99999),
            'variant_count': variant_count,
            'topics': ['inverse_trig_domain', 'equivalent_infinitesimal', 'limit_zero'],
        }, doseq=True).encode('utf-8')

        status, body, _, elapsed_ms = self._request(
            '/api/generate-exam',
            method='POST',
            data=data,
            headers={
                'Content-Type': 'application/x-www-form-urlencoded',
                'X-CSRF-Token': self.csrf_token or '',
            },
            category=f'sympy_{difficulty}',
            expect_statuses=(200,),
        )
        if verbose:
            if status == 200:
                try:
                    result = json.loads(body)
                    print(
                        f"    [OK] SymPy hoàn tất: {result.get('total_variants', variant_count)} mã đề "
                        f"({result.get('total_questions', quantity)} câu) trong {elapsed_ms / 1000:.3f}s"
                    )
                except Exception:
                    print(f'    [OK] SymPy hoàn tất trong {elapsed_ms / 1000:.3f}s')
            else:
                print(f'    [!] SymPy phản hồi HTTP {status}: {body[:160]}')
        return status == 200

    def trigger_pdf_export(self, verbose=True):
        """Kích hoạt LaTeX Worker biên dịch đề thi hiện tại thành PDF thật."""
        if not self.is_logged_in and not self.login():
            return False
        if verbose:
            print('\n>>> [LATEX-WORKER] Gọi biên dịch đề thi sang PDF thật...')

        status, body, _, elapsed_ms = self._request(
            '/api/export/current/pdf',
            method='POST',
            data=b'',
            headers={'X-CSRF-Token': self.csrf_token or ''},
            category='pdf_export',
            expect_statuses=(200,),
        )
        if verbose:
            if status == 200:
                try:
                    result = json.loads(body)
                    print(f"    [OK] PDF biên dịch xong ({result.get('filename')}) trong {elapsed_ms / 1000:.3f}s")
                except Exception:
                    print(f'    [OK] PDF biên dịch xong trong {elapsed_ms / 1000:.3f}s')
            else:
                print(f'    [!] PDF export phản hồi HTTP {status}: {body[:160]}')
        return status == 200

    def trigger_web_traffic(self, count=10, verbose=True):
        """Gửi các request tải trang công khai để tạo lưu lượng HTTP 200."""
        if verbose:
            print(f'\n>>> [WEB TRAFFIC] Gửi {count} lượt truy cập thực tế...')
        pages = ['/', '/login', '/register', '/help', '/live', '/ready']
        for _ in range(count):
            page = random.choice(pages)
            status, _, _, _ = self._request(page, category='web_public', expect_statuses=(200,))
            if verbose:
                sys.stdout.write('.' if status == 200 else 'x')
                sys.stdout.flush()
            time.sleep(0.03)
        if verbose:
            print(f'\n    [OK] Hoàn tất {count} requests!')

    def trigger_error_traffic(self, count=5, verbose=True):
        """Gửi request 404 có chủ đích để kiểm chứng đồ thị lỗi trên Grafana."""
        if verbose:
            print(f'\n>>> [ERROR 404] Gửi {count} requests 404 có chủ đích...')
        for _ in range(count):
            bad_path = f'/trang-khong-ton-tai-{random.randint(1000, 9999)}'
            status, _, _, _ = self._request(bad_path, category='error_404', expect_statuses=(404,))
            if verbose:
                sys.stdout.write(f'{status} ')
                sys.stdout.flush()
            time.sleep(0.05)
        if verbose:
            print('\n    [OK] Đã kích hoạt lưu lượng HTTP 404!')

    def test_dynamic_feature_flags_e2e(self):
        """Kiểm thử tự động Feature Flags: tắt -> xác minh 503 -> bật lại -> xác minh 200."""
        print('\n>>> [FEATURE FLAGS E2E] Kiểm thử bật/tắt tính năng runtime qua Admin API...')
        admin_client = RealAppTrigger(
            base_url=self.base_url,
            username=self.admin_user,
            password=self.admin_password,
            timeout=self.timeout,
            collector=self.collector,
        )
        if not admin_client.login_credentials(self.admin_user, self.admin_password, expected_dashboard='admin-dashboard'):
            print('    [!] Không đăng nhập được Admin để test Feature Flags.')
            return False

        get_status, get_body, _, _ = admin_client._request(
            '/api/admin/feature-flags',
            category='feature_flags',
            expect_statuses=(200,),
        )
        if get_status != 200:
            print(f'    [!] Không đọc được /api/admin/feature-flags (HTTP {get_status}).')
            return False

        info = json.loads(get_body)
        print(f"    -> Storage backend: {info.get('storage')} | Flags ban đầu: {info.get('flags')}")

        def _toggle(flag_name, enabled):
            payload = json.dumps({'flag': flag_name, 'enabled': enabled}).encode('utf-8')
            return admin_client._request(
                '/api/admin/feature-flags',
                method='POST',
                data=payload,
                headers={
                    'Content-Type': 'application/json',
                    'X-CSRF-Token': admin_client.csrf_token or '',
                },
                category='feature_flags',
                expect_statuses=(200,),
            )

        anon_client = RealAppTrigger(base_url=self.base_url, timeout=self.timeout, collector=self.collector)
        all_ok = True
        try:
            # 1. Tắt registration_enabled -> /register phải trả 503
            st_off, _, _, _ = _toggle('registration_enabled', False)
            reg_blocked, _, _, _ = anon_client._request('/register', category='feature_flags', expect_statuses=(503,))
            print(f'    -> Tắt registration_enabled (HTTP {st_off}) -> GET /register = HTTP {reg_blocked} (kỳ vọng 503)')
            all_ok = all_ok and (st_off == 200 and reg_blocked == 503)
        finally:
            # Luôn đảm bảo bật lại registration_enabled
            st_on, _, _, _ = _toggle('registration_enabled', True)
            reg_ok, _, _, _ = anon_client._request('/register', category='feature_flags', expect_statuses=(200,))
            print(f'    -> Bật lại registration_enabled (HTTP {st_on}) -> GET /register = HTTP {reg_ok} (kỳ vọng 200)')
            all_ok = all_ok and (st_on == 200 and reg_ok == 200)

        print(f"    [{'OK' if all_ok else 'FAIL'}] Kiểm thử Feature Flags runtime hoàn tất!")
        return all_ok

    def run_concurrent_load(self, workers=4, duration_seconds=30, include_pdf=True, stop_event=None):
        """Chạy giả lập đa luồng có kiểm soát (an toàn cho VM Azure B2ats_v2)."""
        workers = max(1, min(int(workers), 12))
        duration_seconds = max(5, int(duration_seconds))
        print(
            f'\n>>> [LOAD TEST] Chạy {workers} luồng đồng thời trong {duration_seconds}s '
            f'(PDF export: {"BẬT" if include_pdf else "TẮT"})...'
        )

        # Đảm bảo đã có ít nhất 1 đề thi được sinh trước khi các worker gọi PDF
        if self.is_logged_in and not (stop_event and stop_event.is_set()):
            self.trigger_sympy_exam(difficulty='easy', quantity=3, verbose=False)

        stop_time = time.monotonic() + duration_seconds
        pdf_lock = threading.Lock()
        pdf_budget = {'remaining': max(2, duration_seconds // 10) if include_pdf else 0}

        def worker_loop(worker_idx):
            local_client = self.clone_session()
            public_pages = ['/', '/login', '/help', '/live', '/ready']
            iteration = 0
            while time.monotonic() < stop_time and not (stop_event and stop_event.is_set()):
                iteration += 1
                roll = random.random()
                if roll < 0.62:
                    page = random.choice(public_pages)
                    local_client._request(page, category='web_public', expect_statuses=(200,))
                elif roll < 0.80 and local_client.is_logged_in:
                    diff = 'easy' if random.random() < 0.7 else 'medium'
                    qty = 3 if diff == 'easy' else 5
                    local_client.trigger_sympy_exam(difficulty=diff, quantity=qty, verbose=False)
                elif roll < 0.90 and local_client.is_logged_in and include_pdf:
                    do_pdf = False
                    with pdf_lock:
                        if pdf_budget['remaining'] > 0:
                            pdf_budget['remaining'] -= 1
                            do_pdf = True
                    if do_pdf:
                        local_client.trigger_pdf_export(verbose=False)
                    else:
                        local_client._request('/ready', category='health_probes', expect_statuses=(200,))
                else:
                    bad_path = f'/load-probe-404-{worker_idx}-{iteration}'
                    local_client._request(bad_path, category='error_404', expect_statuses=(404,))
                sleep_step = random.uniform(0.15, 0.45)
                if stop_event is not None:
                    stop_event.wait(sleep_step)
                else:
                    time.sleep(sleep_step)

        with ThreadPoolExecutor(max_workers=workers) as executor:
            futures = [executor.submit(worker_loop, idx) for idx in range(workers)]
            for future in as_completed(futures):
                future.result()
        if stop_event and stop_event.is_set():
            print('    [!] Đã dừng sớm phiên chạy tải theo yêu cầu người dùng.')
        else:
            print('    [OK] Hoàn tất phiên chạy tải đa luồng!')


def build_arg_parser():
    parser = argparse.ArgumentParser(
        description='Công cụ sinh dữ liệu kiểm thử & đo hiệu năng cho Giải Tích HUST (Local & Azure Cloud).'
    )
    parser.add_argument(
        '--url',
        default=DEFAULT_BASE_URL,
        help=f'URL máy chủ mục tiêu (mặc định: {DEFAULT_BASE_URL}; Azure: {AZURE_DEFAULT_URL})',
    )
    parser.add_argument(
        '--azure',
        action='store_true',
        help=f'Trỏ nhanh tới máy chủ Azure Cloud ({AZURE_DEFAULT_URL})',
    )
    parser.add_argument(
        '--mode',
        choices=['interactive', 'demo', 'load', 'feature-flags', 'health'],
        default='interactive',
        help='Chế độ chạy: interactive (menu), demo, load, feature-flags, health',
    )
    parser.add_argument('--auto', action='store_true', help='Tương thích bản cũ: chạy nhanh chế độ demo')
    parser.add_argument('--demo', action='store_true', help='Tương thích bản cũ: chạy nhanh chế độ demo')
    parser.add_argument('--workers', type=int, default=4, help='Số luồng đồng thời cho chế độ load (1-12, mặc định: 4)')
    parser.add_argument('--duration', type=int, default=30, help='Thời gian chạy chế độ load tính bằng giây (mặc định: 30)')
    parser.add_argument('--no-pdf', action='store_true', help='Bỏ qua bước biên dịch PDF trong chế độ load')
    parser.add_argument('--username', default=DEFAULT_TEACHER_USER, help='Tài khoản giảng viên test')
    parser.add_argument('--password', default=DEFAULT_TEACHER_PASS, help='Mật khẩu giảng viên test')
    parser.add_argument('--admin-user', default=DEFAULT_ADMIN_USER, help='Tài khoản admin (dùng cho bootstrap & feature-flags)')
    parser.add_argument('--admin-password', default=DEFAULT_ADMIN_PASS, help='Mật khẩu admin')
    parser.add_argument('--export-json', default='', help='Đường dẫn lưu file JSON báo cáo kết quả benchmark')
    return parser


def run_demo_suite(trigger):
    print('\n=== ĐANG CHẠY KỊCH BẢN DEMO TOÀN DIỆN (OBSERVABILITY + 12-FACTOR) ===')
    trigger.check_health_probes()
    trigger.trigger_web_traffic(20)
    if trigger.login():
        trigger.trigger_sympy_exam(difficulty='easy', quantity=5)
        time.sleep(0.5)
        trigger.trigger_sympy_exam(difficulty='hard', quantity=8)
        time.sleep(0.5)
        trigger.trigger_pdf_export()
    trigger.trigger_error_traffic(5)
    trigger.test_dynamic_feature_flags_e2e()
    print('\n>>> DEMO HOÀN TẤT! Toàn bộ Metrics và Logs thật đã đẩy lên Prometheus & Loki!')


def save_json_report(summary, path_str):
    if not path_str:
        return
    with open(path_str, 'w', encoding='utf-8') as fp:
        json.dump(summary, fp, ensure_ascii=False, indent=2)
    print(f'[+] Đã xuất báo cáo JSON benchmark tại: {path_str}')


def main(argv=None):
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    target_url = AZURE_DEFAULT_URL if args.azure else args.url
    mode = 'demo' if (args.auto or args.demo) else args.mode

    collector = MetricsCollector()
    trigger = RealAppTrigger(
        base_url=target_url,
        username=args.username,
        password=args.password,
        admin_user=args.admin_user,
        admin_password=args.admin_password,
        collector=collector,
    )

    t_start = time.monotonic()
    if mode == 'health':
        trigger.check_health_probes()
    elif mode == 'feature-flags':
        trigger.test_dynamic_feature_flags_e2e()
    elif mode == 'demo':
        run_demo_suite(trigger)
    elif mode == 'load':
        trigger.check_health_probes()
        trigger.login()
        trigger.run_concurrent_load(
            workers=args.workers,
            duration_seconds=args.duration,
            include_pdf=not args.no_pdf,
        )
    else:
        trigger.check_health_probes()
        trigger.login()
        while True:
            print('\n' + '=' * 66)
            print(f'   CÔNG CỤ SINH DỮ LIỆU KIỂM THỬ & BENCHMARK v2 ({target_url})')
            print('=' * 66)
            print(' [1] Kiểm tra Health Probes (/live, /ready, /metrics)')
            print(' [2] SymPy sinh 5 câu DỄ (Đo độ trễ nhanh)')
            print(' [3] SymPy sinh 8 câu KHÓ (Đo tải CPU SymPy)')
            print(' [4] Biên dịch đề thi sang PDF qua LaTeX Worker')
            print(' [5] Bắn 30 lượt truy cập web + 5 lỗi 404')
            print(' [6] Kiểm thử Dynamic Feature Flags E2E (tắt 503 -> bật 200)')
            print(' [7] Chạy LOAD TEST đa luồng (mặc định 4 luồng x 30 giây)')
            print(' [8] CHẠY TỔNG HỢP DEMO TOÀN DIỆN')
            print(' [0] Thoát & in bảng tổng kết Benchmark')
            print('=' * 66)
            choice = input('Chon (0-8): ').strip()

            if choice == '1':
                trigger.check_health_probes()
            elif choice == '2':
                trigger.trigger_sympy_exam(difficulty='easy', quantity=5)
            elif choice == '3':
                trigger.trigger_sympy_exam(difficulty='hard', quantity=8)
            elif choice == '4':
                trigger.trigger_pdf_export()
            elif choice == '5':
                trigger.trigger_web_traffic(count=30)
                trigger.trigger_error_traffic(count=5)
            elif choice == '6':
                trigger.test_dynamic_feature_flags_e2e()
            elif choice == '7':
                w_raw = input('Số luồng đồng thời (1-12, mặc định 4): ').strip()
                d_raw = input('Thời gian chạy (giây, mặc định 30): ').strip()
                w = int(w_raw) if w_raw.isdigit() else 4
                d = int(d_raw) if d_raw.isdigit() else 30
                trigger.run_concurrent_load(workers=w, duration_seconds=d, include_pdf=True)
            elif choice == '8':
                run_demo_suite(trigger)
            elif choice == '0':
                break
            else:
                print('Vui lòng chọn từ 0 đến 8.')

    summary = collector.summarize(elapsed_seconds=time.monotonic() - t_start)
    print_summary_report(summary, target_url)
    save_json_report(summary, args.export_json)


if __name__ == '__main__':
    main()
