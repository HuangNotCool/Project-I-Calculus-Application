"""
GIAO DIỆN ĐIỀU KHIỂN CÔNG CỤ SINH DỮ LIỆU KIỂM THỬ & BENCHMARK (TKINTER GUI)
----------------------------------------------------------------------------
Cực nhẹ (~15-25 MB RAM), dùng 100% thư viện chuẩn Python (tkinter + simulate.py),
không ảnh hưởng tài nguyên máy chủ Azure và không cần cài thêm bất kỳ gói nào.
"""

from datetime import datetime
import json
import queue
import sys
import threading
import time
import tkinter as tk
from tkinter import filedialog, messagebox, scrolledtext, ttk
import webbrowser

import simulate

GRAFANA_URL = 'http://monitor.huangcalculus.me:3000'
LOCAL_URL = 'http://127.0.0.1:5000'


class QueueWriter:
    """Thread-safe stdout proxy forwarding print() output to Tkinter UI queue."""

    def __init__(self, log_queue):
        self.log_queue = log_queue

    def write(self, text):
        if text:
            self.log_queue.put(text)

    def flush(self):
        pass


class SimulatorGUI:
    def __init__(self, root):
        self.root = root
        self.root.title('Giải Tích HUST — Công cụ Kiểm thử & Benchmark Observability')
        self.root.geometry('980x780')
        self.root.minsize(840, 680)
        self.root.configure(bg='#f1f5f9')

        self.log_queue = queue.Queue()
        self.orig_stdout = sys.stdout
        self.orig_stderr = sys.stderr
        sys.stdout = QueueWriter(self.log_queue)
        sys.stderr = QueueWriter(self.log_queue)

        self.collector = simulate.MetricsCollector()
        self.last_scenario_results = []
        self.trigger = None
        self.trigger_url = None
        self.is_busy = False
        self.stop_event = threading.Event()
        self.action_buttons = []

        self.url_var = tk.StringVar(value=simulate.AZURE_DEFAULT_URL)
        self.workers_var = tk.IntVar(value=4)
        self.duration_var = tk.IntVar(value=25)
        self.include_pdf_var = tk.BooleanVar(value=True)
        self.status_var = tk.StringVar(value='Sẵn sàng — chọn tác vụ để bắt đầu.')

        self.stat_total_var = tk.StringVar(value='0')
        self.stat_ok_var = tk.StringVar(value='0.0%')
        self.stat_rps_var = tk.StringVar(value='0.00 req/s')
        self.stat_latency_var = tk.StringVar(value='0 / 0 ms')

        self._configure_styles()
        self._build_ui()

        self.root.protocol('WM_DELETE_WINDOW', self._on_close)
        self._poll_queues()
        self._append_log(
            f'[{self._now()}] Công cụ Kiểm thử Giải Tích HUST đã sẵn sàng.\n'
            f'Mục tiêu mặc định: {self.url_var.get()}\n'
            'Mẹo: Bấm nút "Mở Grafana" để xem đồ thị nhảy realtime khi bấm các nút bên dưới!\n'
        )

    @staticmethod
    def _now():
        return datetime.now().strftime('%H:%M:%S')

    def _configure_styles(self):
        style = ttk.Style()
        try:
            style.theme_use('clam')
        except tk.TclError:
            pass
        style.configure('Card.TFrame', background='#ffffff', relief='flat')
        style.configure('Bg.TFrame', background='#f1f5f9')
        style.configure('Title.TLabel', background='#0f172a', foreground='#f8fafc', font=('Segoe UI', 14, 'bold'))
        style.configure('Sub.TLabel', background='#0f172a', foreground='#94a3b8', font=('Segoe UI', 9))
        style.configure('Section.TLabelframe', background='#ffffff', borderwidth=1, relief='solid')
        style.configure('Section.TLabelframe.Label', background='#ffffff', foreground='#1e293b', font=('Segoe UI', 10, 'bold'))

    def _make_btn(self, parent, text, command, bg='#2563eb', fg='#ffffff', active_bg='#1d4ed8', register=True, width=None):
        btn = tk.Button(
            parent,
            text=text,
            command=command,
            bg=bg,
            fg=fg,
            activebackground=active_bg,
            activeforeground=fg,
            relief='flat',
            bd=0,
            padx=12,
            pady=7,
            cursor='hand2',
            font=('Segoe UI', 9, 'bold'),
        )
        if width is not None:
            btn.configure(width=width)
        if register:
            self.action_buttons.append(btn)
        return btn

    def _build_ui(self):
        # 1. Header Banner
        header = tk.Frame(self.root, bg='#0f172a', padx=18, pady=12)
        header.pack(fill='x')

        left_hdr = tk.Frame(header, bg='#0f172a')
        left_hdr.pack(side='left', fill='x', expand=True)
        ttk.Label(left_hdr, text='Giải Tích HUST — Load & Observability Simulator', style='Title.TLabel').pack(anchor='w')
        ttk.Label(
            left_hdr,
            text='Công cụ sinh dữ liệu Test',
            style='Sub.TLabel',
        ).pack(anchor='w', pady=(2, 0))

        right_hdr = tk.Frame(header, bg='#0f172a')
        right_hdr.pack(side='right')
        self._make_btn(
            right_hdr,
            'Mở Web App',
            lambda: webbrowser.open(self.url_var.get().strip() or simulate.AZURE_DEFAULT_URL),
            bg='#334155',
            active_bg='#475569',
            register=False,
        ).pack(side='left', padx=(0, 8))
        self._make_btn(
            right_hdr,
            'Mở Grafana',
            lambda: webbrowser.open(GRAFANA_URL),
            bg='#f97316',
            active_bg='#ea580c',
            register=False,
        ).pack(side='left')

        # Main container
        main = tk.Frame(self.root, bg='#f1f5f9', padx=14, pady=10)
        main.pack(fill='both', expand=True)

        # 2. Target Server Bar
        target_frame = tk.LabelFrame(
            main,
            text=' Môi trường máy chủ mục tiêu ',
            bg='#ffffff',
            fg='#1e293b',
            font=('Segoe UI', 9, 'bold'),
            padx=10,
            pady=8,
            relief='groove',
        )
        target_frame.pack(fill='x', pady=(0, 10))

        tk.Label(target_frame, text='URL:', bg='#ffffff', fg='#334155', font=('Segoe UI', 9, 'bold')).pack(side='left')
        url_entry = tk.Entry(target_frame, textvariable=self.url_var, font=('Consolas', 10), relief='solid', bd=1)
        url_entry.pack(side='left', fill='x', expand=True, padx=8, ipady=4)

        self._make_btn(
            target_frame,
            'Azure Cloud',
            lambda: self._switch_url(simulate.AZURE_DEFAULT_URL),
            bg='#0284c7',
            active_bg='#0369a1',
        ).pack(side='left', padx=(0, 6))
        self._make_btn(
            target_frame,
            'Localhost',
            lambda: self._switch_url(LOCAL_URL),
            bg='#64748b',
            active_bg='#475569',
        ).pack(side='left')

        # 3. Action Buttons Grid
        actions_frame = tk.LabelFrame(
            main,
            text=' Các thao tác kiểm thử ',
            bg='#ffffff',
            fg='#1e293b',
            font=('Segoe UI', 9, 'bold'),
            padx=10,
            pady=10,
            relief='groove',
        )
        actions_frame.pack(fill='x', pady=(0, 10))

        for col in range(4):
            actions_frame.columnconfigure(col, weight=1, uniform='btn')

        btn_specs = [
            ('Health Probes\n(/live, /ready)', self._act_health, '#0d9488', '#0f766e', 0, 0),
            ('SymPy Dễ\n(5 câu nhanh)', self._act_sympy_easy, '#2563eb', '#1d4ed8', 0, 1),
            ('SymPy Khó\n(8 câu nặng CPU)', self._act_sympy_hard, '#4f46e5', '#4338ca', 0, 2),
            ('Xuất PDF\n(LaTeX Worker)', self._act_pdf, '#7c3aed', '#6d28d9', 0, 3),
            ('Web Traffic\n(25 req + 5 lỗi 404)', self._act_traffic, '#0284c7', '#0369a1', 1, 0),
            ('Test Feature Flags\n(Tắt 503 → Bật 200)', self._act_feature_flags, '#d97706', '#b45309', 1, 1),
            ('CHẠY DEMO\nTOÀN DIỆN', self._act_demo, '#16a34a', '#15803d', 1, 2),
            ('In Bảng Tổng Kết\nBenchmark', self._act_print_summary, '#334155', '#1e293b', 1, 3),
        ]
        for text, cmd, bg, active_bg, r, c in btn_specs:
            b = self._make_btn(actions_frame, text, cmd, bg=bg, active_bg=active_bg)
            b.grid(row=r, column=c, sticky='nsew', padx=4, pady=4)

        # 3b. Real-world SRE Scenarios Grid
        sre_frame = tk.LabelFrame(
            main,
            text=' Bộ 6 kịch bản kiểm thử thực chiến (SRE Scenarios · PASS/FAIL) ',
            bg='#ffffff',
            fg='#1e293b',
            font=('Segoe UI', 9, 'bold'),
            padx=10,
            pady=8,
            relief='groove',
        )
        sre_frame.pack(fill='x', pady=(0, 10))
        for col in range(4):
            sre_frame.columnconfigure(col, weight=1, uniform='srebtn')

        sre_specs = [
            ('1. Smoke Verify\n(Probes + Headers)', lambda: self._act_scenario('smoke-verify', '1. Smoke Verify'), '#0f766e', '#115e59', 0, 0),
            ('2. E2E Classroom\n(GV -> SV -> Điểm)', lambda: self._act_scenario('e2e-classroom', '2. E2E Classroom'), '#1d4ed8', '#1e40af', 0, 1),
            ('3. Exam Rush\n(Giờ cao điểm)', lambda: self._act_scenario('exam-rush', '3. Exam Rush'), '#7e22ce', '#6b21a8', 0, 2),
            ('4. Ramp-Up\n(Tải 2 -> 5 -> 8)', lambda: self._act_scenario('ramp-up', '4. Ramp-Up'), '#b45309', '#92400e', 0, 3),
            ('5. Maintenance Flags\n(PDF 503 / TEX 200)', lambda: self._act_scenario('maintenance-flags', '5. Maintenance Flags'), '#c2410c', '#9a3412', 1, 0),
            ('6. Security Probe\n(RCE/LaTeX/429/403)', lambda: self._act_scenario('security-probe', '6. Security Probe'), '#be123c', '#9f1239', 1, 1),
        ]
        for text, cmd, bg, active_bg, r, c in sre_specs:
            b = self._make_btn(sre_frame, text, cmd, bg=bg, active_bg=active_bg)
            b.grid(row=r, column=c, sticky='nsew', padx=4, pady=3)

        run_all_btn = self._make_btn(
            sre_frame,
            '▶ CHẠY TOÀN BỘ 6 KỊCH BẢN SRE (ĐÁNH GIÁ SLA PASS/FAIL)',
            lambda: self._act_scenario('all-scenarios', 'Bộ 6 kịch bản SRE'),
            bg='#15803d',
            active_bg='#166534',
        )
        run_all_btn.grid(row=1, column=2, columnspan=2, sticky='nsew', padx=4, pady=3)

        # 4. Concurrent Load Test Bar
        load_frame = tk.LabelFrame(
            main,
            text=' Giả lập tải đa luồng ',
            bg='#ffffff',
            fg='#1e293b',
            font=('Segoe UI', 9, 'bold'),
            padx=10,
            pady=8,
            relief='groove',
        )
        load_frame.pack(fill='x', pady=(0, 10))

        tk.Label(load_frame, text='Số luồng (1-12):', bg='#ffffff', fg='#334155', font=('Segoe UI', 9)).pack(side='left')
        tk.Spinbox(load_frame, from_=1, to=12, textvariable=self.workers_var, width=5, font=('Segoe UI', 9)).pack(side='left', padx=(4, 14))

        tk.Label(load_frame, text='Thời gian (giây):', bg='#ffffff', fg='#334155', font=('Segoe UI', 9)).pack(side='left')
        tk.Spinbox(load_frame, from_=5, to=300, increment=5, textvariable=self.duration_var, width=6, font=('Segoe UI', 9)).pack(side='left', padx=(4, 14))

        tk.Checkbutton(
            load_frame,
            text='Gồm xuất PDF',
            variable=self.include_pdf_var,
            bg='#ffffff',
            activebackground='#ffffff',
            font=('Segoe UI', 9),
        ).pack(side='left', padx=(0, 14))

        self._make_btn(
            load_frame,
            '▶ Bắt đầu Load Test',
            self._act_load_test,
            bg='#dc2626',
            active_bg='#b91c1c',
        ).pack(side='left', padx=(0, 8))

        self.stop_btn = self._make_btn(
            load_frame,
            '■ Dừng ngay',
            self._act_stop,
            bg='#94a3b8',
            active_bg='#64748b',
            register=False,
        )
        self.stop_btn.configure(state='disabled')
        self.stop_btn.pack(side='left')

        # 5. Live Stat Cards
        stats_row = tk.Frame(main, bg='#f1f5f9')
        stats_row.pack(fill='x', pady=(0, 10))
        for col in range(4):
            stats_row.columnconfigure(col, weight=1, uniform='stat')

        cards = [
            ('Tổng Requests', self.stat_total_var, '#2563eb'),
            ('Tỷ lệ đạt kỳ vọng', self.stat_ok_var, '#16a34a'),
            ('Thông lượng (RPS)', self.stat_rps_var, '#7c3aed'),
            ('Độ trễ Avg / P95', self.stat_latency_var, '#ea580c'),
        ]
        for idx, (label, var, accent) in enumerate(cards):
            card = tk.Frame(stats_row, bg='#ffffff', highlightbackground='#cbd5e1', highlightthickness=1)
            card.grid(row=0, column=idx, sticky='nsew', padx=(0 if idx == 0 else 4, 0 if idx == 3 else 4))
            tk.Frame(card, bg=accent, height=3).pack(fill='x')
            tk.Label(card, text=label, bg='#ffffff', fg='#64748b', font=('Segoe UI', 8)).pack(anchor='w', padx=10, pady=(6, 0))
            tk.Label(card, textvariable=var, bg='#ffffff', fg='#0f172a', font=('Segoe UI', 12, 'bold')).pack(anchor='w', padx=10, pady=(2, 8))

        # 6. Realtime Log Console
        log_frame = tk.LabelFrame(
            main,
            text=' Nhật ký chạy trực tiếp (Realtime Output) ',
            bg='#ffffff',
            fg='#1e293b',
            font=('Segoe UI', 9, 'bold'),
            padx=8,
            pady=8,
            relief='groove',
        )
        log_frame.pack(fill='both', expand=True)

        self.log_text = scrolledtext.ScrolledText(
            log_frame,
            wrap='word',
            bg='#0f172a',
            fg='#e2e8f0',
            insertbackground='#ffffff',
            font=('Consolas', 9),
            relief='flat',
            height=12,
        )
        self.log_text.pack(fill='both', expand=True)
        self.log_text.tag_config('ok', foreground='#4ade80')
        self.log_text.tag_config('err', foreground='#f87171')
        self.log_text.tag_config('hdr', foreground='#38bdf8')
        self.log_text.configure(state='disabled')

        # 7. Footer Controls & Status Bar
        footer = tk.Frame(self.root, bg='#e2e8f0', padx=14, pady=7)
        footer.pack(fill='x')

        self.progress = ttk.Progressbar(footer, mode='indeterminate', length=110)
        self.progress.pack(side='left', padx=(0, 10))

        tk.Label(footer, textvariable=self.status_var, bg='#e2e8f0', fg='#1e293b', font=('Segoe UI', 9)).pack(side='left', fill='x', expand=True, anchor='w')

        self._make_btn(footer, 'Xuất JSON', self._act_export_json, bg='#0f766e', active_bg='#115e59', register=False).pack(side='right', padx=(6, 0))
        self._make_btn(footer, 'Reset Bộ Đếm', self._act_reset_stats, bg='#475569', active_bg='#334155', register=False).pack(side='right', padx=(6, 0))
        self._make_btn(footer, 'Xóa Log', self._act_clear_log, bg='#64748b', active_bg='#475569', register=False).pack(side='right')

    def _switch_url(self, new_url):
        self.url_var.set(new_url)
        self.trigger = None
        self.trigger_url = None
        self._append_log(f'\n[{self._now()}] Đã chuyển máy chủ mục tiêu sang: {new_url}\n')

    def _get_trigger(self):
        target = self.url_var.get().strip().rstrip('/')
        if not target:
            target = simulate.AZURE_DEFAULT_URL
            self.url_var.set(target)
        if self.trigger is None or self.trigger_url != target:
            self.trigger = simulate.RealAppTrigger(base_url=target, collector=self.collector)
            self.trigger_url = target
        return self.trigger

    def _set_busy(self, busy, status_text):
        self.is_busy = busy
        self.status_var.set(status_text)
        state = 'disabled' if busy else 'normal'
        for btn in self.action_buttons:
            btn.configure(state=state)
        self.stop_btn.configure(state='normal' if busy else 'disabled', bg='#ef4444' if busy else '#94a3b8')
        if busy:
            self.progress.start(12)
        else:
            self.progress.stop()

    def _run_async(self, label, fn):
        if self.is_busy:
            return
        self.stop_event.clear()
        self._set_busy(True, f'Đang chạy: {label}...')

        def runner():
            t0 = time.monotonic()
            try:
                fn(self._get_trigger())
            except Exception as exc:
                print(f'\n[!] Lỗi ngoài ý muốn khi chạy "{label}": {exc}')
            finally:
                elapsed = time.monotonic() - t0
                self.root.after(0, lambda: self._on_task_done(label, elapsed))

        threading.Thread(target=runner, daemon=True).start()

    def _on_task_done(self, label, elapsed):
        self._refresh_stats()
        self._set_busy(False, f'Hoàn tất "{label}" ({elapsed:.1f}s) — Sẵn sàng.')

    def _act_health(self):
        self._run_async('Kiểm tra Health Probes', lambda t: t.check_health_probes())

    def _act_sympy_easy(self):
        self._run_async('SymPy 5 câu Dễ', lambda t: t.trigger_sympy_exam(difficulty='easy', quantity=5))

    def _act_sympy_hard(self):
        self._run_async('SymPy 8 câu Khó', lambda t: t.trigger_sympy_exam(difficulty='hard', quantity=8))

    def _act_pdf(self):
        def task(t):
            if not t.is_logged_in:
                t.login()
            if not t.trigger_pdf_export():
                print('[*] Chưa có đề thi hiện tại trên phiên này -> tự sinh 3 câu rồi xuất PDF lại...')
                if t.trigger_sympy_exam(difficulty='easy', quantity=3):
                    t.trigger_pdf_export()
        self._run_async('Biên dịch PDF (LaTeX Worker)', task)

    def _act_traffic(self):
        def task(t):
            t.trigger_web_traffic(count=25)
            t.trigger_error_traffic(count=5)
        self._run_async('Web Traffic + 404', task)

    def _act_feature_flags(self):
        self._run_async('Kiểm thử Dynamic Feature Flags E2E', lambda t: t.test_dynamic_feature_flags_e2e())

    def _act_demo(self):
        self._run_async('Demo Toàn Diện', lambda t: simulate.run_demo_suite(t))

    def _act_scenario(self, scenario_name, label):
        try:
            workers = max(2, min(int(self.workers_var.get()), 12))
            duration = max(8, min(int(self.duration_var.get()), 120))
        except (TypeError, ValueError, tk.TclError):
            workers, duration = 4, 20
        include_pdf = bool(self.include_pdf_var.get())

        def task(t):
            results = t.run_scenario(
                scenario_name,
                workers=workers,
                duration_seconds=min(duration, 25),
                stage_duration=10,
                include_pdf=include_pdf,
                stop_event=self.stop_event,
            )
            self.last_scenario_results = [r.to_dict() for r in results]
            simulate.print_scenario_matrix(results, t.base_url)

        self._run_async(label, task)

    def _act_load_test(self):
        try:
            workers = max(1, min(int(self.workers_var.get()), 12))
            duration = max(5, min(int(self.duration_var.get()), 300))
        except (TypeError, ValueError, tk.TclError):
            messagebox.showwarning('Thông số chưa hợp lệ', 'Số luồng (1-12) và thời gian (5-300s) phải là số nguyên.')
            return
        include_pdf = bool(self.include_pdf_var.get())

        def task(t):
            t.check_health_probes()
            t.login()
            t.run_concurrent_load(
                workers=workers,
                duration_seconds=duration,
                include_pdf=include_pdf,
                stop_event=self.stop_event,
            )
            summary = self.collector.summarize()
            simulate.print_summary_report(summary, t.base_url)

        self._run_async(f'Load Test ({workers} luồng × {duration}s)', task)

    def _act_stop(self):
        if self.is_busy:
            self.stop_event.set()
            self.status_var.set('Đang gửi tín hiệu dừng an toàn...')

    def _act_print_summary(self):
        summary = self.collector.summarize()
        simulate.print_summary_report(summary, self.url_var.get().strip())
        self._refresh_stats()

    def _act_reset_stats(self):
        self.collector = simulate.MetricsCollector()
        if self.trigger is not None:
            self.trigger.collector = self.collector
        self._refresh_stats()
        self._append_log(f'\n[{self._now()}] Đã đặt lại bộ đếm thống kê về 0.\n')

    def _act_clear_log(self):
        self.log_text.configure(state='normal')
        self.log_text.delete('1.0', 'end')
        self.log_text.configure(state='disabled')

    def _act_export_json(self):
        summary = self.collector.summarize()
        if summary['total_requests'] == 0:
            messagebox.showinfo('Chưa có dữ liệu', 'Hãy chạy ít nhất 1 tác vụ kiểm thử trước khi xuất JSON.')
            return
        if self.last_scenario_results:
            summary['scenarios'] = list(self.last_scenario_results)
        path = filedialog.asksaveasfilename(
            title='Lưu báo cáo Benchmark JSON',
            defaultextension='.json',
            initialfile=f"benchmark_{datetime.now().strftime('%Y%m%d_%H%M%S')}.json",
            filetypes=[('JSON files', '*.json'), ('All files', '*.*')],
        )
        if path:
            with open(path, 'w', encoding='utf-8') as fp:
                json.dump(summary, fp, ensure_ascii=False, indent=2)
            self._append_log(f'\n[+] Đã lưu báo cáo Benchmark JSON tại: {path}\n')

    def _append_log(self, text):
        self.log_text.configure(state='normal')
        for chunk in text.splitlines(keepends=True):
            tag = None
            if '[OK]' in chunk or '[+]' in chunk:
                tag = 'ok'
            elif '[!]' in chunk or 'FAIL' in chunk:
                tag = 'err'
            elif '>>>' in chunk or '===' in chunk:
                tag = 'hdr'
            if tag:
                self.log_text.insert('end', chunk, tag)
            else:
                self.log_text.insert('end', chunk)
        self.log_text.see('end')
        self.log_text.configure(state='disabled')

    def _refresh_stats(self):
        summary = self.collector.summarize()
        lat = summary['latency_ms']
        self.stat_total_var.set(str(summary['total_requests']))
        self.stat_ok_var.set(f"{summary['success_rate_pct']:.1f}%")
        self.stat_rps_var.set(f"{summary['throughput_rps']:.2f} req/s")
        self.stat_latency_var.set(f"{lat['avg']:.0f} / {lat['p95']:.0f} ms")

    def _poll_queues(self):
        drained = []
        try:
            while True:
                drained.append(self.log_queue.get_nowait())
        except queue.Empty:
            pass
        if drained:
            self._append_log(''.join(drained))
            self._refresh_stats()
        self.root.after(120, self._poll_queues)

    def _on_close(self):
        self.stop_event.set()
        sys.stdout = self.orig_stdout
        sys.stderr = self.orig_stderr
        self.root.destroy()


def main():
    root = tk.Tk()
    SimulatorGUI(root)
    root.mainloop()


if __name__ == '__main__':
    main()
