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
DEFAULT_STUDENT_USER = os.getenv('SIMULATE_STUDENT_USER', 'bot_student')
DEFAULT_STUDENT_PASS = os.getenv('SIMULATE_STUDENT_PASS', 'BotStudent123!')
DEFAULT_STUDENT_CODE = os.getenv('SIMULATE_STUDENT_CODE', '20990001')
DEFAULT_STUDENT_NAME = 'Sinh Viên Kiểm Thử Tự Động'
DEFAULT_ADMIN_USER = os.getenv('DEFAULT_ADMIN_USERNAME', 'admin')
DEFAULT_ADMIN_PASS = os.getenv('DEFAULT_ADMIN_PASSWORD', 'hustoneloveonefuture')

SCENARIO_CHOICES = [
    'smoke-verify',
    'e2e-classroom',
    'exam-rush',
    'ramp-up',
    'maintenance-flags',
    'security-probe',
    'all-scenarios',
]

REQUIRED_SECURITY_HEADERS = (
    'x-content-type-options',
    'x-frame-options',
    'referrer-policy',
    'permissions-policy',
    'cross-origin-opener-policy',
    'content-security-policy',
)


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


class ScenarioResult:
    """Structured PASS/FAIL SLA evaluation result for a real-world SRE test scenario."""

    def __init__(self, name, title):
        self.name = name
        self.title = title
        self.checks = []
        self.metrics = {}
        self.started_at = time.monotonic()
        self.duration_s = 0.0

    def add_check(self, check_name, passed, detail=''):
        self.checks.append({
            'name': check_name,
            'passed': bool(passed),
            'detail': str(detail or ''),
        })
        return bool(passed)

    @property
    def passed(self):
        return bool(self.checks) and all(item['passed'] for item in self.checks)

    def finish(self, metrics=None):
        self.duration_s = round(max(time.monotonic() - self.started_at, 0.001), 2)
        if metrics:
            self.metrics.update(metrics)
        return self

    def to_dict(self):
        passed_checks = sum(1 for item in self.checks if item['passed'])
        return {
            'name': self.name,
            'title': self.title,
            'status': 'PASS' if self.passed else 'FAIL',
            'passed': self.passed,
            'duration_s': self.duration_s,
            'checks_passed': passed_checks,
            'checks_total': len(self.checks),
            'checks': list(self.checks),
            'metrics': dict(self.metrics),
        }


def print_scenario_matrix(results, base_url):
    """Print an SRE-style PASS/FAIL scenario verification matrix."""
    if not results:
        return
    passed_count = sum(1 for r in results if r.passed)
    print('\n' + '=' * 82)
    print('  BẢNG TỔNG KẾT KỊCH BẢN KIỂM THỬ THỰC CHIẾN (SRE SCENARIO VERIFICATION MATRIX)')
    print('=' * 82)
    print(f'  Target URL : {base_url}')
    print(f'  Kết quả    : {passed_count}/{len(results)} kịch bản ĐẠT CHUẨN SLA (PASS)')
    print('-' * 82)
    print(f"  {'Kịch bản':<20} {'Trạng thái':<10} {'Checks':>8} {'T.gian':>8}  {'Tóm tắt thực đo'}")
    print('-' * 82)
    for res in results:
        data = res.to_dict()
        status_str = '[PASS]' if res.passed else '[FAIL]'
        checks_str = f"{data['checks_passed']}/{data['checks_total']}"
        summary_note = data['metrics'].get('headline', '')
        if not summary_note:
            failed = [c['name'] for c in data['checks'] if not c['passed']]
            summary_note = 'Tất cả tiêu chí đạt chuẩn' if not failed else f"Chưa đạt: {', '.join(failed[:2])}"
        print(
            f"  {res.name:<20} {status_str:<10} {checks_str:>8} {res.duration_s:>7.2f}s  {summary_note}"
        )
    print('=' * 82)


class RealAppTrigger:
    """HTTP client wrapper supporting CSRF, auth sessions, auto-bootstrap, and metrics."""

    def __init__(
        self,
        base_url=DEFAULT_BASE_URL,
        username=DEFAULT_TEACHER_USER,
        password=DEFAULT_TEACHER_PASS,
        admin_user=DEFAULT_ADMIN_USER,
        admin_password=DEFAULT_ADMIN_PASS,
        student_user=DEFAULT_STUDENT_USER,
        student_password=DEFAULT_STUDENT_PASS,
        student_code=DEFAULT_STUDENT_CODE,
        timeout=30,
        collector=None,
    ):
        self.base_url = base_url.rstrip('/')
        self.username = username
        self.password = password
        self.admin_user = admin_user
        self.admin_password = admin_password
        self.student_user = student_user
        self.student_password = student_password
        self.student_code = student_code
        self.timeout = timeout
        self.collector = collector or MetricsCollector()
        self.cookie_jar = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(self.cookie_jar))
        self.opener.addheaders = [('User-Agent', 'GiaiTich-HUST-Simulator/2.0')]
        self.csrf_token = None
        self.is_logged_in = False
        self.last_response_headers = {}
        self.last_set_cookies = []

    def clone_session(self):
        """Create a thread-isolated client sharing the authenticated Flask session cookies."""
        cloned = RealAppTrigger(
            base_url=self.base_url,
            username=self.username,
            password=self.password,
            admin_user=self.admin_user,
            admin_password=self.admin_password,
            student_user=self.student_user,
            student_password=self.student_password,
            student_code=self.student_code,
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
        self.last_response_headers = {}
        self.last_set_cookies = []
        t0 = time.monotonic()
        try:
            with self.opener.open(req, timeout=self.timeout) as resp:
                body = resp.read().decode('utf-8', errors='ignore')
                elapsed_ms = (time.monotonic() - t0) * 1000.0
                status = resp.status
                final_url = resp.geturl()
                self.last_response_headers = {k.lower(): v for k, v in resp.headers.items()}
                self.last_set_cookies = resp.headers.get_all('Set-Cookie') or []
                ok = status in expect_statuses
                self.collector.record(category, path, status, elapsed_ms, ok)
                return status, body, final_url, elapsed_ms
        except urllib.error.HTTPError as exc:
            body = exc.read().decode('utf-8', errors='ignore')
            elapsed_ms = (time.monotonic() - t0) * 1000.0
            if exc.headers:
                self.last_response_headers = {k.lower(): v for k, v in exc.headers.items()}
                self.last_set_cookies = exc.headers.get_all('Set-Cookie') or []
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

    def bootstrap_student_account(self):
        """Auto-register bot_student (students are approved automatically)."""
        print(f'[*] Đang tự động khởi tạo tài khoản sinh viên test "{self.student_user}"...')
        reg_client = RealAppTrigger(base_url=self.base_url, timeout=self.timeout, collector=self.collector)
        status, html, _, _ = reg_client._request('/register', category='bootstrap', expect_statuses=(200, 503))
        if status != 200:
            print(f'    [!] Không mở được /register (HTTP {status}).')
            return False
        csrf = reg_client._extract_csrf(html)
        if not csrf:
            return False
        reg_payload = urllib.parse.urlencode({
            '_csrf_token': csrf,
            'role': 'student',
            'full_name': DEFAULT_STUDENT_NAME,
            'username': self.student_user,
            'student_code': self.student_code,
            'school_name': 'Đại học Bách Khoa Hà Nội',
            'major': 'Toán - Tin',
            'password': self.student_password,
            'confirm_password': self.student_password,
        }).encode('utf-8')
        reg_status, _, _, _ = reg_client._request(
            '/register',
            method='POST',
            data=reg_payload,
            headers={'Content-Type': 'application/x-www-form-urlencoded'},
            category='bootstrap',
            expect_statuses=(200, 302, 409),
        )
        print(f'    -> Đăng ký sinh viên {self.student_user}: HTTP {reg_status}')
        return reg_status in (200, 302, 409)

    def create_student_session(self):
        """Return an authenticated student RealAppTrigger (auto-bootstrapping if needed)."""
        student_client = RealAppTrigger(
            base_url=self.base_url,
            username=self.student_user,
            password=self.student_password,
            student_user=self.student_user,
            student_password=self.student_password,
            student_code=self.student_code,
            timeout=self.timeout,
            collector=self.collector,
        )
        if student_client.login_credentials(
            self.student_user,
            self.student_password,
            expected_dashboard='student-dashboard',
            silent=True,
        ):
            print(f'[+] Đăng nhập sinh viên "{self.student_user}" THÀNH CÔNG.')
            return student_client
        if self.bootstrap_student_account() and student_client.login_credentials(
            self.student_user,
            self.student_password,
            expected_dashboard='student-dashboard',
            silent=True,
        ):
            print(f'[+] Đăng nhập sinh viên "{self.student_user}" THÀNH CÔNG sau khi khởi tạo.')
            return student_client
        print(f'[!] Không thể đăng nhập tài khoản sinh viên "{self.student_user}".')
        return None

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

    # ------------------------------------------------------------------
    # 6 KỊCH BẢN KIỂM THỬ THỰC CHIẾN (REAL-WORLD SRE / DEVOPS SCENARIOS)
    # ------------------------------------------------------------------

    def scenario_smoke_verify(self):
        """Kịch bản 1: Post-Deployment Smoke Test (Probes, Dependencies, Security Headers)."""
        print('\n' + '-' * 72)
        print('>>> [SCENARIO 1/6: smoke-verify] Kiểm thử khói sau triển khai (Smoke Test)')
        print('-' * 72)
        res = ScenarioResult('smoke-verify', 'Post-Deployment Smoke Test')
        is_https = self.base_url.lower().startswith('https://')

        home_st, _, _, home_ms = self._request('/', category='smoke_verify', expect_statuses=(200,))
        home_headers = dict(self.last_response_headers)
        res.add_check('Trang chủ HTTP 200', home_st == 200, f'HTTP {home_st} ({home_ms:.1f}ms)')

        live_st, live_body, _, live_ms = self._request('/live', category='smoke_verify', expect_statuses=(200,))
        try:
            live_ok = live_st == 200 and json.loads(live_body).get('status') == 'alive'
        except Exception:
            live_ok = False
        res.add_check('Liveness Probe /live', live_ok, f'HTTP {live_st} ({live_ms:.1f}ms)')

        ready_st, ready_body, _, ready_ms = self._request('/ready', category='smoke_verify', expect_statuses=(200,))
        checks = {}
        try:
            ready_json = json.loads(ready_body)
            checks = ready_json.get('checks', {})
            ready_ok = (
                ready_st == 200
                and ready_json.get('status') == 'ready'
                and checks.get('database') is True
                and checks.get('latex') is True
            )
            if 'redis' in checks and is_https:
                ready_ok = ready_ok and (checks.get('redis') is True)
        except Exception:
            ready_ok = False
        res.add_check('Readiness Probe /ready (DB/Redis/LaTeX)', ready_ok, f'HTTP {ready_st} checks={checks}')

        missing_headers = [hdr for hdr in REQUIRED_SECURITY_HEADERS if hdr not in home_headers]
        if is_https and 'strict-transport-security' not in home_headers:
            missing_headers.append('strict-transport-security')
        res.add_check(
            'HTTP Security Headers đầy đủ',
            len(missing_headers) == 0,
            'Đủ chuẩn' if not missing_headers else f'Thiếu: {", ".join(missing_headers)}',
        )

        expected_metrics = (403,) if is_https else (200, 403)
        met_st, _, _, _ = self._request('/metrics', category='smoke_verify', expect_statuses=expected_metrics)
        res.add_check(
            'Chính sách bảo vệ /metrics',
            met_st in expected_metrics,
            f'HTTP {met_st} (kỳ vọng {expected_metrics})',
        )

        for chk in res.checks:
            tag = 'OK' if chk['passed'] else 'FAIL'
            print(f"    [{tag}] {chk['name']}: {chk['detail']}")

        headline = f'live={live_st}, ready={ready_st}, headers={len(REQUIRED_SECURITY_HEADERS) + (1 if is_https else 0) - len(missing_headers)} OK'
        return res.finish({'headline': headline, 'ready_checks': checks, 'missing_headers': missing_headers})

    def scenario_e2e_classroom(self):
        """Kịch bản 2: Synthetic End-to-End Classroom Lifecycle (GV -> Đề -> PDF -> SV nộp bài -> Dọn dẹp)."""
        print('\n' + '-' * 72)
        print('>>> [SCENARIO 2/6: e2e-classroom] Chu trình lớp học khép kín (GV -> SV -> Chấm điểm)')
        print('-' * 72)
        res = ScenarioResult('e2e-classroom', 'Synthetic E2E Classroom Lifecycle')

        if not self.is_logged_in and not self.login():
            res.add_check('Đăng nhập Giảng viên', False, 'Không đăng nhập được bot_teacher')
            return res.finish({'headline': 'Lỗi đăng nhập giảng viên'})
        res.add_check('Đăng nhập Giảng viên', True, self.username)

        class_code = f'E2E{random.randint(10000, 99999)}'
        class_id = None
        bank_exam_id = None
        assignment_id = None

        try:
            # 1. GV tạo lớp học tạm (open join_policy)
            create_payload = urllib.parse.urlencode({
                '_csrf_token': self.csrf_token or '',
                'name': f'Lớp Kiểm Thử E2E {class_code}',
                'description': 'Lớp tạm phục vụ kiểm thử tự động SRE (tự xóa sau khi hoàn tất)',
                'code': class_code,
                'join_policy': 'open',
            }).encode('utf-8')
            st_cls, body_cls, _, _ = self._request(
                '/api/teacher/create-class',
                method='POST',
                data=create_payload,
                headers={
                    'Content-Type': 'application/x-www-form-urlencoded',
                    'X-CSRF-Token': self.csrf_token or '',
                },
                category='e2e_classroom',
                expect_statuses=(200,),
            )
            cls_ok = st_cls == 200 and '"success":true' in body_cls.replace(' ', '').lower()

            dash_st, dash_html, _, _ = self._request(
                '/teacher-dashboard',
                category='e2e_classroom',
                expect_statuses=(200,),
            )
            if dash_st == 200:
                new_csrf = self._extract_csrf(dash_html)
                if new_csrf:
                    self.csrf_token = new_csrf
                match = re.search(
                    r'deleteClass\((\d+)\)(?:(?!deleteClass\().)*?' + re.escape(class_code),
                    dash_html,
                    flags=re.DOTALL,
                )
                if match:
                    class_id = int(match.group(1))
            res.add_check('GV tạo lớp tạm & lấy class_id', bool(cls_ok and class_id), f'code={class_code}, id={class_id}')

            # 2. GV sinh đề SymPy (3 câu) + Finalize lưu ExamBank + Xuất PDF
            gen_ok = self.trigger_sympy_exam(difficulty='easy', quantity=3, variant_count=1, verbose=False)
            res.add_check('SymPy sinh đề 3 câu', gen_ok, 'POST /api/generate-exam')

            fin_st, fin_body, _, _ = self._request(
                '/api/generate-exam/finalize',
                method='POST',
                data=b'{}',
                headers={
                    'Content-Type': 'application/json',
                    'X-CSRF-Token': self.csrf_token or '',
                },
                category='e2e_classroom',
                expect_statuses=(200,),
            )
            content_tex = ''
            if fin_st == 200:
                try:
                    fin_json = json.loads(fin_body)
                    bank_exam_id = (fin_json.get('bank_exam') or {}).get('id')
                except Exception:
                    bank_exam_id = None
            if bank_exam_id:
                bk_st, bk_body, _, _ = self._request(
                    f'/api/exam-bank/{bank_exam_id}',
                    category='e2e_classroom',
                    expect_statuses=(200,),
                )
                if bk_st == 200:
                    try:
                        variants = (json.loads(bk_body).get('exam') or {}).get('variants') or []
                        if variants:
                            content_tex = str(variants[0].get('content') or '')
                    except Exception:
                        content_tex = ''
            if not content_tex:
                dl_st, dl_body, _, _ = self._request('/download/tex', category='e2e_classroom', expect_statuses=(200,))
                if dl_st == 200:
                    content_tex = dl_body
            res.add_check('Lưu ExamBank & lấy đề .tex', bool(bank_exam_id and content_tex), f'bank_exam_id={bank_exam_id}')

            pdf_ok = self.trigger_pdf_export(verbose=False)
            res.add_check('LaTeX Worker biên dịch PDF', pdf_ok, 'POST /api/export/current/pdf')

            # 3. GV giao bài tập cho lớp tạm
            if class_id and content_tex:
                assign_payload = json.dumps({
                    'class_id': class_id,
                    'title': f'Bài kiểm tra E2E {class_code}',
                    'description': 'Bài tập tự động kiểm chứng chu trình chấm điểm',
                    'content_tex': content_tex,
                    'result_release_policy': 'immediate',
                    'results_published': True,
                    'show_answers': True,
                }).encode('utf-8')
                as_st, as_body, _, _ = self._request(
                    '/api/teacher/assignments',
                    method='POST',
                    data=assign_payload,
                    headers={
                        'Content-Type': 'application/json',
                        'X-CSRF-Token': self.csrf_token or '',
                    },
                    category='e2e_classroom',
                    expect_statuses=(200,),
                )
                if as_st == 200:
                    try:
                        assignment_id = (json.loads(as_body).get('assignment') or {}).get('id')
                    except Exception:
                        assignment_id = None
            res.add_check('GV giao bài tập trắc nghiệm', bool(assignment_id), f'assignment_id={assignment_id}')

            # 4. SV đăng nhập -> vào lớp -> mở đề -> nộp bài -> hệ thống chấm điểm
            student_client = self.create_student_session()
            res.add_check('SV đăng nhập (auto-bootstrap)', student_client is not None, self.student_user)

            submitted_score = None
            if student_client and class_id and assignment_id:
                join_payload = urllib.parse.urlencode({
                    '_csrf_token': student_client.csrf_token or '',
                    'class_code': class_code,
                }).encode('utf-8')
                jn_st, jn_body, _, _ = student_client._request(
                    '/api/student/join-class',
                    method='POST',
                    data=join_payload,
                    headers={
                        'Content-Type': 'application/x-www-form-urlencoded',
                        'X-CSRF-Token': student_client.csrf_token or '',
                    },
                    category='e2e_classroom',
                    expect_statuses=(200,),
                )
                join_ok = jn_st == 200 and '"success":true' in jn_body.replace(' ', '').lower()
                res.add_check('SV tham gia lớp bằng mã', join_ok, f'code={class_code}')

                det_st, det_body, _, _ = student_client._request(
                    f'/api/student/assignments/{assignment_id}',
                    category='e2e_classroom',
                    expect_statuses=(200,),
                )
                attempt_id = None
                sub_token = ''
                q_count = 0
                if det_st == 200:
                    try:
                        det_json = json.loads(det_body)
                        attempt_info = det_json.get('attempt') or {}
                        attempt_id = attempt_info.get('id')
                        sub_token = str(attempt_info.get('submission_token') or '')
                        q_count = len(det_json.get('questions') or [])
                    except Exception:
                        pass

                submit_ok = False
                if attempt_id and sub_token:
                    choices = ['A', 'B', 'C', 'D']
                    answers = {str(idx): choices[idx % 4] for idx in range(max(q_count, 1))}
                    sub_payload = json.dumps({
                        'attempt_id': attempt_id,
                        'submission_token': sub_token,
                        'answers': answers,
                    }).encode('utf-8')
                    sub_st, sub_body, _, _ = student_client._request(
                        f'/api/student/assignments/{assignment_id}/submit',
                        method='POST',
                        data=sub_payload,
                        headers={
                            'Content-Type': 'application/json',
                            'X-CSRF-Token': student_client.csrf_token or '',
                        },
                        category='e2e_classroom',
                        expect_statuses=(200,),
                    )
                    if sub_st == 200:
                        try:
                            sub_json = json.loads(sub_body)
                            submitted_score = sub_json.get('score')
                            submit_ok = bool(sub_json.get('success')) and submitted_score is not None
                        except Exception:
                            submit_ok = False
                res.add_check(
                    'SV nộp bài & hệ thống tự chấm điểm',
                    submit_ok,
                    f'score={submitted_score}, questions={q_count}',
                )

                # 5. GV kiểm tra bảng điểm có ghi nhận bài nộp của SV
                res_st, res_body, _, _ = self._request(
                    f'/api/teacher/assignments/{assignment_id}/results',
                    category='e2e_classroom',
                    expect_statuses=(200,),
                )
                graded_recorded = False
                if res_st == 200:
                    try:
                        res_json = json.loads(res_body)
                        rows = res_json.get('results') or res_json.get('submissions') or []
                        graded_recorded = bool(res_json.get('success')) and (
                            len(rows) >= 1 or self.student_user in res_body
                        )
                    except Exception:
                        graded_recorded = False
                res.add_check('GV đối soát kết quả nộp bài', graded_recorded, f'HTTP {res_st}')
            else:
                res.add_check('SV tham gia lớp & nộp bài', False, 'Thiếu điều kiện tiên quyết từ bước trước')
        finally:
            # 6. Luôn dọn sạch dữ liệu tạm để không làm rác Production DB
            cleanup_ok = True
            if assignment_id:
                st_del_a, _, _, _ = self._request(
                    f'/api/teacher/assignments/{assignment_id}',
                    method='DELETE',
                    headers={'X-CSRF-Token': self.csrf_token or ''},
                    category='e2e_cleanup',
                    expect_statuses=(200,),
                )
                cleanup_ok = cleanup_ok and (st_del_a == 200)
            if class_id:
                st_del_c, _, _, _ = self._request(
                    f'/api/teacher/delete-class/{class_id}',
                    method='POST',
                    data=b'',
                    headers={'X-CSRF-Token': self.csrf_token or ''},
                    category='e2e_cleanup',
                    expect_statuses=(200,),
                )
                cleanup_ok = cleanup_ok and (st_del_c == 200)
            if bank_exam_id:
                st_del_b, _, _, _ = self._request(
                    f'/api/exam-bank/{bank_exam_id}',
                    method='DELETE',
                    headers={'X-CSRF-Token': self.csrf_token or ''},
                    category='e2e_cleanup',
                    expect_statuses=(200,),
                )
                cleanup_ok = cleanup_ok and (st_del_b == 200)
            res.add_check('Dọn sạch lớp/bài/đề tạm khỏi DB', cleanup_ok, f'class={class_id}, assign={assignment_id}, bank={bank_exam_id}')

        for chk in res.checks:
            tag = 'OK' if chk['passed'] else 'FAIL'
            print(f"    [{tag}] {chk['name']}: {chk['detail']}")

        headline = f'E2E 100% khép kín (class={class_code}, cleaned=True)' if res.passed else 'Có bước E2E chưa đạt'
        return res.finish({'headline': headline, 'class_code': class_code})

    def scenario_exam_rush(self, workers=4, duration_seconds=20, include_pdf=True, stop_event=None):
        """Kịch bản 3: Mixed-Workload Exam Rush (GV sinh đề/PDF + SV lướt bài đồng thời)."""
        workers = max(2, min(int(workers), 12))
        duration_seconds = max(8, int(duration_seconds))
        print('\n' + '-' * 72)
        print(f'>>> [SCENARIO 3/6: exam-rush] Giờ cao điểm kiểm tra ({workers} luồng × {duration_seconds}s)')
        print('-' * 72)
        res = ScenarioResult('exam-rush', 'Mixed-Workload Peak Exam Hour')

        if not self.is_logged_in:
            self.login()
        student_base = self.create_student_session()
        if self.is_logged_in:
            self.trigger_sympy_exam(difficulty='easy', quantity=3, verbose=False)

        stage_collector = MetricsCollector()
        stop_time = time.monotonic() + duration_seconds
        pdf_lock = threading.Lock()
        pdf_budget = {'remaining': max(2, duration_seconds // 8) if include_pdf else 0}

        def rush_worker(idx):
            # Nửa số luồng giả lập GV (SymPy + PDF), nửa còn lại giả lập SV (dashboard, lịch, trợ giúp)
            is_teacher_role = (idx % 2 == 0)
            if is_teacher_role:
                client = self.clone_session()
            elif student_base is not None:
                client = student_base.clone_session()
            else:
                client = RealAppTrigger(base_url=self.base_url, timeout=self.timeout, collector=stage_collector)
            client.collector = stage_collector

            student_pages = ['/student-dashboard', '/calendar', '/help', '/profile', '/']
            public_pages = ['/', '/help', '/live', '/ready']
            while time.monotonic() < stop_time and not (stop_event and stop_event.is_set()):
                if is_teacher_role and client.is_logged_in:
                    roll = random.random()
                    if roll < 0.45:
                        client.trigger_sympy_exam(difficulty='easy', quantity=3, verbose=False)
                    elif roll < 0.65:
                        client.trigger_sympy_exam(difficulty='medium', quantity=5, verbose=False)
                    elif roll < 0.80 and include_pdf:
                        do_pdf = False
                        with pdf_lock:
                            if pdf_budget['remaining'] > 0:
                                pdf_budget['remaining'] -= 1
                                do_pdf = True
                        if do_pdf:
                            client.trigger_pdf_export(verbose=False)
                        else:
                            client._request('/teacher-dashboard', category='rush_teacher', expect_statuses=(200,))
                    else:
                        client._request('/teacher-dashboard', category='rush_teacher', expect_statuses=(200,))
                else:
                    pages = student_pages if (student_base is not None and client.is_logged_in) else public_pages
                    client._request(random.choice(pages), category='rush_student', expect_statuses=(200,))

                sleep_step = random.uniform(0.12, 0.35)
                if stop_event is not None:
                    stop_event.wait(sleep_step)
                else:
                    time.sleep(sleep_step)

        t0 = time.monotonic()
        with ThreadPoolExecutor(max_workers=workers) as executor:
            futures = [executor.submit(rush_worker, idx) for idx in range(workers)]
            for future in as_completed(futures):
                future.result()
        elapsed = time.monotonic() - t0
        for rec in stage_collector.records:
            self.collector.record(
                rec['category'],
                rec['endpoint'],
                rec['status_code'],
                rec['latency_ms'],
                rec['ok'],
                rec['detail'],
            )
        summary = stage_collector.summarize(elapsed_seconds=elapsed)
        status_5xx = sum(cnt for code, cnt in summary['status_codes'].items() if code.startswith('5') or code == '0')
        p95 = summary['latency_ms']['p95']

        res.add_check('Số request thu thập > 0', summary['total_requests'] > 0, f"{summary['total_requests']} reqs")
        res.add_check('Không có lỗi HTTP 5xx / timeout', status_5xx == 0, f'5xx/timeout={status_5xx}')
        res.add_check('Tỷ lệ thành công >= 99%', summary['success_rate_pct'] >= 99.0, f"{summary['success_rate_pct']}%")
        res.add_check('Độ trễ P95 < 2500ms', p95 < 2500.0, f'P95={p95}ms (Avg={summary["latency_ms"]["avg"]}ms)')

        for chk in res.checks:
            tag = 'OK' if chk['passed'] else 'FAIL'
            print(f"    [{tag}] {chk['name']}: {chk['detail']}")

        headline = f"{summary['total_requests']} reqs | {summary['throughput_rps']} rps | P95={p95}ms | 5xx={status_5xx}"
        return res.finish({'headline': headline, 'benchmark': summary})

    def scenario_ramp_up(self, stages=(2, 5, 8), stage_duration=10, include_pdf=False, stop_event=None):
        """Kịch bản 4: Step-Load Capacity Planning (Tăng tải bậc thang 2 -> 5 -> 8 luồng)."""
        stage_duration = max(5, int(stage_duration))
        print('\n' + '-' * 72)
        print(f'>>> [SCENARIO 4/6: ramp-up] Kiểm thử tăng tải bậc thang ({stages} luồng × {stage_duration}s/bậc)')
        print('-' * 72)
        res = ScenarioResult('ramp-up', 'Step-Load Capacity Planning')

        if not self.is_logged_in:
            self.login()

        stage_reports = []
        total_5xx = 0
        for level in stages:
            if stop_event and stop_event.is_set():
                break
            level = max(1, min(int(level), 12))
            stage_collector = MetricsCollector()
            stage_trigger = RealAppTrigger(
                base_url=self.base_url,
                username=self.username,
                password=self.password,
                admin_user=self.admin_user,
                admin_password=self.admin_password,
                timeout=self.timeout,
                collector=stage_collector,
            )
            for cookie in self.cookie_jar:
                stage_trigger.cookie_jar.set_cookie(copy.copy(cookie))
            stage_trigger.csrf_token = self.csrf_token
            stage_trigger.is_logged_in = self.is_logged_in

            t0 = time.monotonic()
            stop_at = t0 + stage_duration

            def step_worker(w_idx):
                local_c = stage_trigger.clone_session()
                pages = ['/', '/login', '/help', '/live', '/ready']
                while time.monotonic() < stop_at and not (stop_event and stop_event.is_set()):
                    roll = random.random()
                    if roll < 0.72:
                        local_c._request(random.choice(pages), category=f'ramp_{level}w', expect_statuses=(200,))
                    elif local_c.is_logged_in and roll < 0.94:
                        local_c.trigger_sympy_exam(difficulty='easy', quantity=3, verbose=False)
                    elif local_c.is_logged_in and include_pdf:
                        local_c.trigger_pdf_export(verbose=False)
                    else:
                        local_c._request('/ready', category=f'ramp_{level}w', expect_statuses=(200,))
                    sleep_step = random.uniform(0.08, 0.22)
                    if stop_event is not None:
                        stop_event.wait(sleep_step)
                    else:
                        time.sleep(sleep_step)

            with ThreadPoolExecutor(max_workers=level) as executor:
                futs = [executor.submit(step_worker, idx) for idx in range(level)]
                for fut in as_completed(futs):
                    fut.result()

            elapsed = time.monotonic() - t0
            st_sum = stage_collector.summarize(elapsed_seconds=elapsed)
            # Forward records to global collector so final Benchmark Summary includes ramp-up traffic
            for rec in stage_collector.records:
                self.collector.record(
                    rec['category'],
                    rec['endpoint'],
                    rec['status_code'],
                    rec['latency_ms'],
                    rec['ok'],
                    rec['detail'],
                )

            st_5xx = sum(cnt for code, cnt in st_sum['status_codes'].items() if code.startswith('5') or code == '0')
            total_5xx += st_5xx
            stage_info = {
                'workers': level,
                'duration_s': st_sum['elapsed_seconds'],
                'total_requests': st_sum['total_requests'],
                'throughput_rps': st_sum['throughput_rps'],
                'success_rate_pct': st_sum['success_rate_pct'],
                'avg_ms': st_sum['latency_ms']['avg'],
                'p50_ms': st_sum['latency_ms']['p50'],
                'p95_ms': st_sum['latency_ms']['p95'],
                'max_ms': st_sum['latency_ms']['max'],
                'errors_5xx': st_5xx,
            }
            stage_reports.append(stage_info)
            print(
                f"    [Bậc {level:>2} luồng] {stage_info['total_requests']:>3} reqs | "
                f"{stage_info['throughput_rps']:>5.2f} req/s | "
                f"Avg={stage_info['avg_ms']:>6.1f}ms | P95={stage_info['p95_ms']:>6.1f}ms | "
                f"OK={stage_info['success_rate_pct']:>5.1f}% | 5xx={st_5xx}"
            )

        res.add_check('Hoàn tất đủ 3 bậc tải', len(stage_reports) == len(stages), f'{len(stage_reports)}/{len(stages)} bậc')
        res.add_check('Không phát sinh HTTP 5xx trên mọi bậc', total_5xx == 0, f'Tổng 5xx/timeout={total_5xx}')
        all_ok_rate = all(s['success_rate_pct'] >= 98.0 for s in stage_reports) if stage_reports else False
        res.add_check('Tỷ lệ thành công mỗi bậc >= 98%', all_ok_rate, ', '.join(f"{s['workers']}w:{s['success_rate_pct']}%" for s in stage_reports))

        peak_rps = max((s['throughput_rps'] for s in stage_reports), default=0.0)
        last_p95 = stage_reports[-1]['p95_ms'] if stage_reports else 0.0
        headline = f'Peak={peak_rps:.2f} rps | P95@max={last_p95:.1f}ms | 5xx={total_5xx}'
        return res.finish({'headline': headline, 'stages': stage_reports})

    def scenario_maintenance_flags(self):
        """Kịch bản 5: Graceful Degradation & Kill-Switch (tắt registration + tắt PDF nhưng giữ .tex)."""
        print('\n' + '-' * 72)
        print('>>> [SCENARIO 5/6: maintenance-flags] Ngắt tải có chọn lọc (Feature Flags Kill-Switch)')
        print('-' * 72)
        res = ScenarioResult('maintenance-flags', 'Graceful Degradation & Feature Flags')

        admin_client = RealAppTrigger(
            base_url=self.base_url,
            username=self.admin_user,
            password=self.admin_password,
            timeout=self.timeout,
            collector=self.collector,
        )
        if not admin_client.login_credentials(self.admin_user, self.admin_password, expected_dashboard='admin-dashboard', silent=True):
            res.add_check('Đăng nhập Admin', False, 'Không đăng nhập được Admin API')
            return res.finish({'headline': 'Lỗi đăng nhập Admin'})
        res.add_check('Đăng nhập Admin', True, self.admin_user)

        if not self.is_logged_in:
            self.login()
        if self.is_logged_in:
            self.trigger_sympy_exam(difficulty='easy', quantity=2, verbose=False)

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
        try:
            # 1. Kill-switch registration_enabled -> /register 503 -> restore 200
            st_off, _, _, _ = _toggle('registration_enabled', False)
            reg_503, _, _, _ = anon_client._request('/register', category='feature_flags', expect_statuses=(503,))
            res.add_check('Tắt registration_enabled -> /register 503', st_off == 200 and reg_503 == 503, f'toggle={st_off}, /register={reg_503}')
        finally:
            st_on, _, _, _ = _toggle('registration_enabled', True)
            reg_200, _, _, _ = anon_client._request('/register', category='feature_flags', expect_statuses=(200,))
            res.add_check('Bật lại registration_enabled -> /register 200', st_on == 200 and reg_200 == 200, f'toggle={st_on}, /register={reg_200}')

        try:
            # 2. Graceful degradation: tắt pdf_export_enabled -> PDF trả 503, nhưng .tex VẪN trả 200!
            st_pdf_off, _, _, _ = _toggle('pdf_export_enabled', False)
            pdf_503, _, _, _ = self._request(
                '/api/export/current/pdf',
                method='POST',
                data=b'',
                headers={'X-CSRF-Token': self.csrf_token or ''},
                category='feature_flags',
                expect_statuses=(503,),
            )
            tex_200, _, _, _ = self._request(
                '/api/export/current/tex',
                method='POST',
                data=b'',
                headers={'X-CSRF-Token': self.csrf_token or ''},
                category='feature_flags',
                expect_statuses=(200,),
            )
            res.add_check(
                'Tắt PDF -> /pdf 503 nhưng /tex vẫn 200',
                st_pdf_off == 200 and pdf_503 == 503 and tex_200 == 200,
                f'toggle={st_pdf_off}, pdf={pdf_503}, tex={tex_200}',
            )
        finally:
            st_pdf_on, _, _, _ = _toggle('pdf_export_enabled', True)
            pdf_200, _, _, _ = self._request(
                '/api/export/current/pdf',
                method='POST',
                data=b'',
                headers={'X-CSRF-Token': self.csrf_token or ''},
                category='feature_flags',
                expect_statuses=(200,),
            )
            res.add_check('Bật lại pdf_export_enabled -> /pdf 200', st_pdf_on == 200 and pdf_200 == 200, f'toggle={st_pdf_on}, pdf={pdf_200}')

        for chk in res.checks:
            tag = 'OK' if chk['passed'] else 'FAIL'
            print(f"    [{tag}] {chk['name']}: {chk['detail']}")

        headline = 'Registration 503/200 & PDF 503 (TEX vẫn 200) -> khôi phục 100%'
        return res.finish({'headline': headline})

    def scenario_security_probe(self):
        """Kịch bản 6: Dynamic Security Verification (DAST: Hardening, RBAC, RCE, LaTeX, Rate Limit)."""
        print('\n' + '-' * 72)
        print('>>> [SCENARIO 6/6: security-probe] Kiểm thử bảo mật động (DAST Security Probe)')
        print('-' * 72)
        res = ScenarioResult('security-probe', 'Dynamic Security Verification (DAST)')
        is_https = self.base_url.lower().startswith('https://')

        anon = RealAppTrigger(base_url=self.base_url, timeout=self.timeout, collector=self.collector)

        # 1. Endpoint nội bộ bị khóa từ Internet (/metrics & /api/alerts/webhook)
        exp_internal = (403,) if is_https else (200, 403)
        st_met, _, _, _ = anon._request('/metrics', category='security_probe', expect_statuses=exp_internal)
        st_wh, _, _, _ = anon._request(
            '/api/alerts/webhook',
            method='POST',
            data=b'{"status":"firing","alerts":[]}',
            headers={'Content-Type': 'application/json'},
            category='security_probe',
            expect_statuses=exp_internal,
        )
        res.add_check(
            'Khóa /metrics & /api/alerts/webhook công khai',
            st_met in exp_internal and st_wh in exp_internal,
            f'/metrics={st_met}, /webhook={st_wh}',
        )

        # 2. Chặn truy cập trái phép API quản trị (/api/admin/feature-flags)
        st_admin_unauth, _, _, _ = anon._request(
            '/api/admin/feature-flags',
            category='security_probe',
            expect_statuses=(401, 403),
        )
        res.add_check(
            'Chặn người lạ đọc /api/admin/feature-flags',
            st_admin_unauth in (401, 403),
            f'HTTP {st_admin_unauth}',
        )

        # 3. Kiểm tra 7 HTTP Security Headers trên /login
        st_login_get, login_html, _, _ = anon._request('/login', category='security_probe', expect_statuses=(200,))
        hdrs = dict(anon.last_response_headers)
        missing = [h for h in REQUIRED_SECURITY_HEADERS if h not in hdrs]
        if is_https and 'strict-transport-security' not in hdrs:
            missing.append('strict-transport-security')
        res.add_check(
            'HTTP Security Headers (CSP, HSTS, X-Frame...)',
            st_login_get == 200 and len(missing) == 0,
            'Đủ 7 headers' if (is_https and not missing) else ('Đủ 6 headers local' if not missing else f'Thiếu: {missing}'),
        )

        # 4. Kiểm thử AST RCE Guard & LaTeX Injection Guard (cần phiên GV đã đăng nhập)
        if not self.is_logged_in:
            self.login()

        rce_blocked = False
        rce_detail = 'Chưa đăng nhập được GV'
        latex_blocked = False
        latex_detail = 'Chưa đăng nhập được GV'
        if self.is_logged_in:
            rce_payload = urllib.parse.urlencode({
                '_csrf_token': self.csrf_token or '',
                'expr_type': 'custom',
                'custom_expr': "__import__('os').system('id')",
                'limit_val': '0',
            }).encode('utf-8')
            st_rce, body_rce, _, _ = self._request(
                '/api/custom-exam/add',
                method='POST',
                data=rce_payload,
                headers={
                    'Content-Type': 'application/x-www-form-urlencoded',
                    'X-CSRF-Token': self.csrf_token or '',
                },
                category='security_probe',
                expect_statuses=(200, 400),
            )
            try:
                rce_json = json.loads(body_rce)
                rce_blocked = (rce_json.get('success') is False)
                rce_detail = f"HTTP {st_rce} | {str(rce_json.get('message', ''))[:70]}"
            except Exception:
                rce_blocked = (st_rce == 400)
                rce_detail = f'HTTP {st_rce}'

            # LaTeX Injection: thêm 1 câu hợp lệ -> gộp đề với tiêu đề chứa \immediate\write18{id} -> xuất PDF phải bị chặn (400)
            valid_q = urllib.parse.urlencode({
                '_csrf_token': self.csrf_token or '',
                'expr_type': 'template_2',
                'a': '2',
                'b': '3',
                'limit_val': '0',
            }).encode('utf-8')
            self._request(
                '/api/custom-exam/add',
                method='POST',
                data=valid_q,
                headers={
                    'Content-Type': 'application/x-www-form-urlencoded',
                    'X-CSRF-Token': self.csrf_token or '',
                },
                category='security_probe',
                expect_statuses=(200,),
            )
            mal_gen = urllib.parse.urlencode({
                '_csrf_token': self.csrf_token or '',
                'exam_title': r'Security Probe \immediate\write18{id}',
            }).encode('utf-8')
            self._request(
                '/api/custom-exam/generate',
                method='POST',
                data=mal_gen,
                headers={
                    'Content-Type': 'application/x-www-form-urlencoded',
                    'X-CSRF-Token': self.csrf_token or '',
                },
                category='security_probe',
                expect_statuses=(200,),
            )
            st_tex_mal, body_tex_mal, _, _ = self._request(
                '/api/export/current/pdf',
                method='POST',
                data=b'',
                headers={'X-CSRF-Token': self.csrf_token or ''},
                category='security_probe',
                expect_statuses=(400,),
            )
            latex_blocked = (st_tex_mal == 400)
            try:
                latex_detail = f"HTTP {st_tex_mal} | {str(json.loads(body_tex_mal).get('message', ''))[:70]}"
            except Exception:
                latex_detail = f'HTTP {st_tex_mal}'
            # Khôi phục đề sạch cho session bot_teacher
            self.trigger_sympy_exam(difficulty='easy', quantity=2, verbose=False)

        res.add_check('Chặn RCE qua AST SymPy (__import__)', rce_blocked, rce_detail)
        res.add_check('Chặn LaTeX Injection (\\write18 -> HTTP 400)', latex_blocked, latex_detail)

        # 5. Kiểm thử Rate Limiting HTTP 429 trên username giả dùng 1 lần (an toàn, không ảnh hưởng tài khoản thật)
        fake_user = f'rl_probe_{random.randint(100000, 999999)}'
        csrf_login = anon._extract_csrf(login_html) or ''
        rl_statuses = []
        hit_429 = False
        for attempt_idx in range(7):
            payload = urllib.parse.urlencode({
                'username': fake_user,
                'password': 'WrongPassword123!',
                '_csrf_token': csrf_login,
            }).encode('utf-8')
            st_rl, _, _, _ = anon._request(
                '/login',
                method='POST',
                data=payload,
                headers={'Content-Type': 'application/x-www-form-urlencoded'},
                category='security_probe',
                expect_statuses=(200, 401, 429),
            )
            rl_statuses.append(st_rl)
            if st_rl == 429:
                hit_429 = True
                break
        res.add_check(
            'Rate Limiting đăng nhập (HTTP 429)',
            hit_429,
            f'user={fake_user} statuses={rl_statuses}',
        )

        for chk in res.checks:
            tag = 'OK' if chk['passed'] else 'FAIL'
            print(f"    [{tag}] {chk['name']}: {chk['detail']}")

        passed_c = sum(1 for c in res.checks if c['passed'])
        headline = f'{passed_c}/{len(res.checks)} lớp phòng thủ đạt (RCE/LaTeX/429/Headers/403)'
        return res.finish({'headline': headline, 'rate_limit_statuses': rl_statuses})

    def run_scenario(self, name, workers=4, duration_seconds=20, stage_duration=10, include_pdf=True, stop_event=None):
        """Run one named SRE scenario or all 6 scenarios in sequence."""
        if name == 'all-scenarios':
            return self.run_all_scenarios(
                workers=workers,
                duration_seconds=duration_seconds,
                stage_duration=stage_duration,
                include_pdf=include_pdf,
                stop_event=stop_event,
            )
        mapping = {
            'smoke-verify': lambda: self.scenario_smoke_verify(),
            'e2e-classroom': lambda: self.scenario_e2e_classroom(),
            'exam-rush': lambda: self.scenario_exam_rush(
                workers=workers,
                duration_seconds=duration_seconds,
                include_pdf=include_pdf,
                stop_event=stop_event,
            ),
            'ramp-up': lambda: self.scenario_ramp_up(
                stages=(2, 5, 8),
                stage_duration=stage_duration,
                include_pdf=False,
                stop_event=stop_event,
            ),
            'maintenance-flags': lambda: self.scenario_maintenance_flags(),
            'security-probe': lambda: self.scenario_security_probe(),
        }
        if name not in mapping:
            raise ValueError(f'Kịch bản không hợp lệ: {name}')
        return [mapping[name]()]

    def run_all_scenarios(self, workers=4, duration_seconds=20, stage_duration=10, include_pdf=True, stop_event=None):
        """Execute all 6 real-world SRE scenarios sequentially and return ScenarioResult list."""
        print('\n' + '=' * 82)
        print(f'  KHỞI CHẠY BỘ 6 KỊCH BẢN KIỂM THỬ THỰC CHIẾN SRE ({self.base_url})')
        print('=' * 82)
        order = [
            'smoke-verify',
            'e2e-classroom',
            'exam-rush',
            'ramp-up',
            'maintenance-flags',
            'security-probe',
        ]
        results = []
        for sc_name in order:
            if stop_event and stop_event.is_set():
                print(f'    [!] Dừng sớm trước kịch bản {sc_name} theo yêu cầu người dùng.')
                break
            results.extend(
                self.run_scenario(
                    sc_name,
                    workers=workers,
                    duration_seconds=duration_seconds,
                    stage_duration=stage_duration,
                    include_pdf=include_pdf,
                    stop_event=stop_event,
                )
            )
        return results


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
        choices=['interactive', 'demo', 'load', 'feature-flags', 'health', 'scenario'],
        default='interactive',
        help='Chế độ chạy: interactive (menu), demo, load, feature-flags, health, scenario',
    )
    parser.add_argument(
        '--scenario',
        choices=SCENARIO_CHOICES,
        default='',
        help='Chạy kịch bản kiểm thử thực chiến SRE có đánh giá PASS/FAIL (vd: all-scenarios, e2e-classroom, ramp-up)',
    )
    parser.add_argument('--auto', action='store_true', help='Tương thích bản cũ: chạy nhanh chế độ demo')
    parser.add_argument('--demo', action='store_true', help='Tương thích bản cũ: chạy nhanh chế độ demo')
    parser.add_argument('--workers', type=int, default=4, help='Số luồng đồng thời cho chế độ load / exam-rush (1-12, mặc định: 4)')
    parser.add_argument('--duration', type=int, default=30, help='Thời gian chạy chế độ load / exam-rush tính bằng giây (mặc định: 30)')
    parser.add_argument('--stage-duration', type=int, default=10, help='Thời gian mỗi bậc tải cho kịch bản ramp-up (giây, mặc định: 10)')
    parser.add_argument('--no-pdf', action='store_true', help='Bỏ qua bước biên dịch PDF trong chế độ load / exam-rush')
    parser.add_argument('--username', default=DEFAULT_TEACHER_USER, help='Tài khoản giảng viên test')
    parser.add_argument('--password', default=DEFAULT_TEACHER_PASS, help='Mật khẩu giảng viên test')
    parser.add_argument('--student-user', default=DEFAULT_STUDENT_USER, help='Tài khoản sinh viên test')
    parser.add_argument('--student-password', default=DEFAULT_STUDENT_PASS, help='Mật khẩu sinh viên test')
    parser.add_argument('--student-code', default=DEFAULT_STUDENT_CODE, help='Mã số sinh viên test')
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
    if args.scenario:
        mode = 'scenario'
    elif args.auto or args.demo:
        mode = 'demo'
    else:
        mode = args.mode

    collector = MetricsCollector()
    trigger = RealAppTrigger(
        base_url=target_url,
        username=args.username,
        password=args.password,
        admin_user=args.admin_user,
        admin_password=args.admin_password,
        student_user=args.student_user,
        student_password=args.student_password,
        student_code=args.student_code,
        collector=collector,
    )

    t_start = time.monotonic()
    scenario_results = []
    if mode == 'scenario':
        chosen = args.scenario or 'all-scenarios'
        scenario_results = trigger.run_scenario(
            chosen,
            workers=args.workers,
            duration_seconds=args.duration,
            stage_duration=args.stage_duration,
            include_pdf=not args.no_pdf,
        )
    elif mode == 'health':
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
            print(f'   CÔNG CỤ SINH DỮ LIỆU KIỂM THỬ & BENCHMARK v3 ({target_url})')
            print('=' * 66)
            print(' [1] Kiểm tra Health Probes (/live, /ready, /metrics)')
            print(' [2] SymPy sinh 5 câu DỄ (Đo độ trễ nhanh)')
            print(' [3] SymPy sinh 8 câu KHÓ (Đo tải CPU SymPy)')
            print(' [4] Biên dịch đề thi sang PDF qua LaTeX Worker')
            print(' [5] Bắn 30 lượt truy cập web + 5 lỗi 404')
            print(' [6] Kiểm thử Dynamic Feature Flags E2E (tắt 503 -> bật 200)')
            print(' [7] Chạy LOAD TEST đa luồng (mặc định 4 luồng x 30 giây)')
            print(' [8] CHẠY TỔNG HỢP DEMO TOÀN DIỆN')
            print(' [9] CHẠY BỘ 6 KỊCH BẢN KIỂM THỬ THỰC CHIẾN SRE (PASS/FAIL)')
            print(' [0] Thoát & in bảng tổng kết Benchmark')
            print('=' * 66)
            choice = input('Chon (0-9): ').strip()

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
            elif choice == '9':
                scenario_results = trigger.run_all_scenarios(
                    workers=args.workers,
                    duration_seconds=min(args.duration, 20),
                    stage_duration=args.stage_duration,
                    include_pdf=not args.no_pdf,
                )
                print_scenario_matrix(scenario_results, target_url)
            elif choice == '0':
                break
            else:
                print('Vui lòng chọn từ 0 đến 9.')

    summary = collector.summarize(elapsed_seconds=time.monotonic() - t_start)
    if scenario_results:
        summary['scenarios'] = [r.to_dict() for r in scenario_results]
        summary['scenarios_passed'] = sum(1 for r in scenario_results if r.passed)
        summary['scenarios_total'] = len(scenario_results)
        print_scenario_matrix(scenario_results, target_url)
    print_summary_report(summary, target_url)
    save_json_report(summary, args.export_json)


if __name__ == '__main__':
    main()
