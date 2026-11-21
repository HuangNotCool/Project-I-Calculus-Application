"""
CÔNG CỤ KÍCH HOẠT DỮ LIỆU THẬT CHO HỆ THỐNG GIÁM SÁT (METRICS TRIGGER TOOL)
--------------------------------------------------------------------------
Tool này KHÔNG sinh số liệu giả! Nó hoạt động như một Robot người dùng:
Gửi các yêu cầu HTTP thật vào Web Server để:
1. Ép thư viện SymPy tính toán tích phân/đạo hàm thật -> Đo thời gian thật.
2. Gọi tiến trình pdflatex dịch PDF thật.
3. Tạo lưu lượng truy cập thật (mã 200, 304, 404).
"""

import sys
import time
import random
import re
import urllib.request
import urllib.parse
import http.cookiejar
import json

if sys.platform == 'win32':
    try:
        sys.stdout.reconfigure(encoding='utf-8', errors='replace')
        sys.stderr.reconfigure(encoding='utf-8', errors='replace')
    except Exception:
        pass

BASE_URL = "http://127.0.0.1:5000"
USERNAME = "bot_teacher"
PASSWORD = "bot123456"

class RealAppTrigger:
    def __init__(self, base_url=BASE_URL):
        self.base_url = base_url
        self.cookie_jar = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(self.cookie_jar))
        self.csrf_token = None
        self.is_logged_in = False

    def _extract_csrf(self, html):
        match = re.search(r'name=["\']_csrf_token["\']\s+value=["\']([^"\']+)["\']', html)
        if match:
            return match.group(1)
        match_meta = re.search(r'name=["\']csrf-token["\']\s+content=["\']([^"\']+)["\']', html)
        if match_meta:
            return match_meta.group(1)
        return None

    def login(self):
        print(f"[*] Đang kết nối tới Web {self.base_url}...")
        try:
            req = urllib.request.Request(f"{self.base_url}/login")
            with self.opener.open(req) as resp:
                html = resp.read().decode('utf-8', errors='ignore')
                self.csrf_token = self._extract_csrf(html)
        except Exception as e:
            print(f"[!] Không kết nối được Web Server ({e}). Hãy đảm bảo Docker đang chạy!")
            return False

        if not self.csrf_token:
            print("[!] Không tìm thấy mã CSRF token!")
            return False

        login_data = urllib.parse.urlencode({
            'username': USERNAME,
            'password': PASSWORD,
            '_csrf_token': self.csrf_token
        }).encode('utf-8')

        req = urllib.request.Request(f"{self.base_url}/login", data=login_data, method='POST')
        req.add_header('Content-Type', 'application/x-www-form-urlencoded')

        try:
            with self.opener.open(req) as resp:
                final_url = resp.geturl()
                if 'teacher-dashboard' in final_url or 'student-dashboard' in final_url or resp.status == 200:
                    self.is_logged_in = True
                    # Lấy CSRF token mới sau khi đăng nhập thành công
                    try:
                        req_dash = urllib.request.Request(f"{self.base_url}/teacher-dashboard")
                        with self.opener.open(req_dash) as resp_dash:
                            html_dash = resp_dash.read().decode('utf-8', errors='ignore')
                            new_csrf = self._extract_csrf(html_dash)
                            if new_csrf:
                                self.csrf_token = new_csrf
                    except Exception:
                        pass
                    print(f"[+] Đăng nhập Giảng viên ({USERNAME}) THÀNH CÔNG!")
                    return True
                print(f"[!] Đăng nhập thất bại (URL: {final_url}).")
                return False
        except Exception as e:
            print(f"[!] Lỗi khi gửi đăng nhập: {e}")
            return False

    def trigger_sympy_exam(self, difficulty="hard", quantity=5, variant_count=1):
        """Kích hoạt SymPy giải toán và sinh đề thi thật trên server"""
        if not self.is_logged_in:
            if not self.login():
                return

        print(f"\n>>> [SYM-PY] Đang gửi yêu cầu sinh {quantity} câu hỏi Giải Tích (Độ khó: {difficulty.upper()})...")
        t0 = time.monotonic()

        data = urllib.parse.urlencode({
            '_csrf_token': self.csrf_token or '',
            'exam_title': f'Đề thi Thực nghiệm {difficulty.capitalize()}',
            'difficulty': difficulty,
            'quantity': quantity,
            'seed': random.randint(1, 99999),
            'variant_count': variant_count,
            'topics': ['inverse_trig_domain', 'equivalent_infinitesimal', 'limit_zero']
        }, doseq=True).encode('utf-8')

        req = urllib.request.Request(f"{self.base_url}/api/generate-exam", data=data, method='POST')
        req.add_header('Content-Type', 'application/x-www-form-urlencoded')
        req.add_header('X-CSRF-Token', self.csrf_token or '')

        try:
            with self.opener.open(req) as resp:
                elapsed = time.monotonic() - t0
                body = resp.read().decode('utf-8')
                result = json.loads(body)
                if result.get('success'):
                    total_variants = result.get('total_variants', 1)
                    total_questions = result.get('total_questions', quantity)
                    print(f"    [OK] SymPy đã hoàn tất giải toán: sinh {total_variants} mã đề ({total_questions} câu) trong {elapsed:.3f} giây!")
                    print(f"    [>] Số liệu THẬT từ SymPy đã ghi vào metric: giaitich_exam_generation_seconds")
                else:
                    print(f"    [!] Server phản hồi: {result.get('message')}")
        except urllib.error.HTTPError as e:
            err_body = e.read().decode('utf-8', errors='ignore')
            print(f"    [!] Lỗi khi gọi SymPy: HTTP {e.code} - {err_body}")
        except Exception as e:
            print(f"    [!] Lỗi khi gọi SymPy: {e}")

    def trigger_pdf_export(self):
        """Kích hoạt pdflatex biên dịch file TeX của đề hiện tại thành PDF"""
        if not self.is_logged_in:
            if not self.login():
                return
        print("\n>>> [PDFLATEX] Đang gọi pdflatex biên dịch đề thi sang PDF thật...")
        t0 = time.monotonic()
        req = urllib.request.Request(f"{self.base_url}/api/export/current/pdf", data=b'', method='POST')
        req.add_header('X-CSRF-Token', self.csrf_token or '')
        try:
            with self.opener.open(req) as resp:
                elapsed = time.monotonic() - t0
                body = resp.read().decode('utf-8')
                result = json.loads(body)
                if result.get('success'):
                    print(f"    [OK] pdflatex đã biên dịch xong: {result.get('filename')} trong {elapsed:.3f} giây!")
                    print(f"    [>] File PDF đã lưu tại: {result.get('path')} và ghi vào metric: giaitich_pdf_compilation_seconds")
                else:
                    print(f"    [!] Phản hồi từ server: {result.get('message')}")
        except urllib.error.HTTPError as e:
            print(f"    [!] Lỗi khi gọi PDF: HTTP {e.code} - {e.read().decode('utf-8', errors='ignore')}")
        except Exception as e:
            print(f"    [!] Lỗi khi gọi PDF: {e}")

    def trigger_web_traffic(self, count=10):
        """Gửi các request tải trang thật để tạo lưu lượng HTTP 200/304"""
        print(f"\n>>> [TRAFFIC] Đang gửi {count} lượt truy cập thật vào các trang web...")
        pages = ['/', '/login', '/register', '/help']
        for i in range(count):
            page = random.choice(pages)
            try:
                req = urllib.request.Request(f"{self.base_url}{page}")
                with self.opener.open(req) as resp:
                    pass
                sys.stdout.write(".")
                sys.stdout.flush()
                time.sleep(0.05)
            except Exception:
                sys.stdout.write("x")
                sys.stdout.flush()
        print(f"\n    [OK] Đã hoàn thành {count} requests! Mở Grafana xem đường sóng HTTP.")

    def trigger_error_traffic(self, count=5):
        """Gửi các request vào trang không tồn tại để kiểm tra đồ thị lỗi (HTTP 404)"""
        print(f"\n>>> [ERROR TEST] Đang gửi {count} requests lỗi (404) để kiểm tra đồ thị cảnh báo...")
        for i in range(count):
            bad_path = f"/trang-khong-ton-tai-{random.randint(100, 999)}"
            try:
                req = urllib.request.Request(f"{self.base_url}{bad_path}")
                with self.opener.open(req):
                    pass
            except urllib.error.HTTPError as e:
                if e.code == 404:
                    sys.stdout.write("404 ")
                    sys.stdout.flush()
            except Exception:
                pass
            time.sleep(0.1)
        print(f"\n    [OK] Đã kích hoạt các mã 404! Xem đường màu xanh dương trên Grafana.")

def main():
    trigger = RealAppTrigger()
    if not trigger.login():
        print("[!] Không thể tiếp tục. Hãy kiểm tra xem container web có đang chạy ở port 5000 không.")
        if '--auto' not in sys.argv:
            input("\nBấm Enter để thoát...")
        return

    if '--auto' in sys.argv or '--demo' in sys.argv:
        print("\n=== ĐANG CHẠY KỊCH BẢN DEMO TOÀN DIỆN (AUTOMATED) ===")
        trigger.trigger_web_traffic(25)
        trigger.trigger_sympy_exam(difficulty="easy", quantity=5)
        time.sleep(1)
        trigger.trigger_sympy_exam(difficulty="hard", quantity=10)
        time.sleep(1)
        trigger.trigger_pdf_export()
        trigger.trigger_error_traffic(5)
        print("\n>>> DEMO HOÀN TẤT! Toàn bộ Metrics và Logs thật đã được đẩy lên Prometheus và Loki!")
        return

    while True:
        print("\n" + "="*60)
        print("   CÔNG CỤ KÍCH HOẠT DỮ LIỆU THẬT CHO HỆ THỐNG OBSERVABILITY")
        print("="*60)
        print(" [1] Kích hoạt SymPy giải toán & sinh 5 câu DỄ (Đo độ trễ nhanh)")
        print(" [2] Kích hoạt SymPy giải toán & sinh 10 câu KHÓ (Đo độ trễ cao - ngốn CPU)")
        print(" [3] Kích hoạt pdflatex biên dịch đề thi sang PDF thật (Đo tiến trình LaTeX)")
        print(" [4] Bắn 30 lượt truy cập trang web (Tạo sóng lưu lượng HTTP 200/304)")
        print(" [5] Bắn 5 request lỗi (Kích hoạt sóng lỗi HTTP 404)")
        print(" [6] CHẠY TỔNG HỢP DEMO (Tự động chạy toàn bộ các kịch bản trên)")
        print(" [0] Thoát")
        print("="*60)
        choice = input("👉 Mời bạn chọn (0-6): ").strip()

        if choice == '1':
            trigger.trigger_sympy_exam(difficulty="easy", quantity=5)
        elif choice == '2':
            trigger.trigger_sympy_exam(difficulty="hard", quantity=10)
        elif choice == '3':
            trigger.trigger_pdf_export()
        elif choice == '4':
            qty = input("Số lượng request muốn gửi (mặc định 30): ").strip()
            qty = int(qty) if qty.isdigit() else 30
            trigger.trigger_web_traffic(count=qty)
        elif choice == '5':
            trigger.trigger_error_traffic(count=5)
        elif choice == '6':
            print("\n=== ĐANG CHẠY KỊCH BẢN DEMO TOÀN DIỆN ===")
            trigger.trigger_web_traffic(20)
            trigger.trigger_sympy_exam(difficulty="easy", quantity=5)
            time.sleep(1)
            trigger.trigger_sympy_exam(difficulty="hard", quantity=10)
            time.sleep(1)
            trigger.trigger_pdf_export()
            trigger.trigger_error_traffic(4)
            print("\n>>> DEMO HOÀN TẤT! Mở Grafana để xem các biểu đồ nhảy số liệu thật!")
        elif choice == '0':
            print("Tạm biệt!")
            break
        else:
            print("[!] Lựa chọn không hợp lệ.")

        time.sleep(0.5)

if __name__ == '__main__':
    main()
