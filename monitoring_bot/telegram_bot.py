"""
GiaiTich HUST — Interactive SRE ChatOps Telegram Bot (Private RBAC Edition)
---------------------------------------------------------------------------
Chạy nhẹ bằng thư viện chuẩn Python (~18MB RAM) trên Azure VM 2 (Monitoring VM):
- Private Menu Scope: Xóa menu mặc định với người lạ, chỉ gắn Menu 3 gạch riêng
  cho Admin và các tài khoản được Admin cấp phép.
- Phân quyền RBAC: Chỉ Admin mới được cấu hình /report, /quiet và quản lý
  người dùng (/users, /allow, /revoke).
- Cảnh báo xâm nhập + Duyệt 1 chạm: Khi người lạ nhắn tin, bot chặn truy cập
  và báo ngay về Admin kèm nút [Cấp phép] / [Từ chối].
"""

from datetime import datetime, timedelta, timezone
import html
import json
import logging
import os
from pathlib import Path
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

try:
    from zoneinfo import ZoneInfo
except ImportError:
    ZoneInfo = None

logging.basicConfig(
    level=logging.INFO,
    format='[%(asctime)s] %(levelname)s [telegram-bot]: %(message)s',
    datefmt='%Y-%m-%d %H:%M:%S',
    stream=sys.stdout,
)
logger = logging.getLogger('giaitich.telegram_bot')

PROMETHEUS_URL = os.getenv('PROMETHEUS_URL', 'http://prometheus:9090').rstrip('/')
ALERTMANAGER_URL = os.getenv('ALERTMANAGER_URL', 'http://alertmanager:9093').rstrip('/')
LOKI_URL = os.getenv('LOKI_URL', 'http://loki:3100').rstrip('/')
PUBLIC_APP_URL = os.getenv('PUBLIC_APP_URL', 'https://huangcalculus.me').rstrip('/')
GRAFANA_URL = os.getenv('GRAFANA_URL', 'http://monitor.huangcalculus.me:3000').rstrip('/')
GITHUB_ACTIONS_URL = os.getenv(
    'GITHUB_ACTIONS_URL',
    'https://github.com/HuangNotCool/Project-I-Calculus-Application/actions',
)
TOKEN_FILE = Path(os.getenv('TELEGRAM_BOT_TOKEN_FILE', '/run/secrets/telegram_bot_token'))
STATE_FILE = Path(os.getenv('BOT_STATE_FILE', '/app/state/bot_state.json'))
DEFAULT_REPORT_MINUTES = int(os.getenv('DEFAULT_REPORT_MINUTES', '30'))
APP_TIMEZONE = os.getenv('TZ', 'Asia/Ho_Chi_Minh')
INTRUSION_ALERT_COOLDOWN_SECONDS = 300

USER_BOT_COMMANDS = [
    {'command': 'status', 'description': 'Tổng quan trạng thái server & hiệu năng Web'},
    {'command': 'trend', 'description': 'Tổng hợp 24 giờ & so sánh xu hướng'},
    {'command': 'alert', 'description': 'Xem cảnh báo sự cố đang kích hoạt'},
    {'command': 'metrics', 'description': 'Chỉ số nghiệp vụ SymPy, LaTeX & Top API'},
    {'command': 'health', 'description': 'Kiểm tra trực tiếp huangcalculus.me/ready'},
    {'command': 'logs', 'description': 'Xem nhanh log lỗi/cảnh báo từ Loki'},
    {'command': 'links', 'description': 'Mở nhanh Web App, Grafana & CI/CD'},
    {'command': 'help', 'description': 'Hướng dẫn các câu lệnh'},
]

ADMIN_EXTRA_COMMANDS = [
    {'command': 'report', 'description': '[Admin] Cài báo cáo định kỳ (/report 30 | off)'},
    {'command': 'quiet', 'description': '[Admin] Giờ yên tĩnh ban đêm (/quiet 23-07 | off)'},
    {'command': 'users', 'description': '[Admin] Danh sách người được cấp phép'},
    {'command': 'allow', 'description': '[Admin] Cấp quyền truy cập (/allow <chat_id>)'},
    {'command': 'revoke', 'description': '[Admin] Thu hồi quyền (/revoke <chat_id>)'},
]

ADMIN_BOT_COMMANDS = USER_BOT_COMMANDS[:-1] + ADMIN_EXTRA_COMMANDS + [USER_BOT_COMMANDS[-1]]
BOT_COMMANDS = ADMIN_BOT_COMMANDS


def get_admin_chat_ids():
    raw = os.getenv('ADMIN_CHAT_IDS') or os.getenv('AUTHORIZED_CHAT_IDS', '8592813873')
    ids = set()
    for part in raw.split(','):
        part = part.strip()
        if part.lstrip('-').isdigit():
            ids.add(int(part))
    return ids


def load_bot_token():
    env_token = os.getenv('TELEGRAM_BOT_TOKEN', '').strip()
    if env_token:
        return env_token
    if TOKEN_FILE.is_file():
        return TOKEN_FILE.read_text(encoding='utf-8').strip()
    return ''


def now_local():
    if ZoneInfo is not None:
        try:
            return datetime.now(ZoneInfo(APP_TIMEZONE))
        except Exception:
            pass
    return datetime.now(timezone(timedelta(hours=7)))


def load_state(state_path=None):
    target = Path(state_path) if state_path else STATE_FILE
    default_state = {
        'report_interval_minutes': DEFAULT_REPORT_MINUTES,
        'quiet_start': None,
        'quiet_end': None,
        'allowed_users': {},
    }
    try:
        if target.is_file():
            data = json.loads(target.read_text(encoding='utf-8'))
            if isinstance(data, dict):
                default_state.update(data)
    except Exception as exc:
        logger.warning('Khong doc duoc file trang thai bot: %s', exc)
    if not isinstance(default_state.get('allowed_users'), dict):
        default_state['allowed_users'] = {}
    return default_state


def save_state(state, state_path=None):
    target = Path(state_path) if state_path else STATE_FILE
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding='utf-8')
    except Exception as exc:
        logger.warning('Khong luu duoc file trang thai bot: %s', exc)


def is_in_quiet_hours(hour, quiet_start, quiet_end):
    """Return True if current local hour falls inside [quiet_start, quiet_end)."""
    if quiet_start is None or quiet_end is None:
        return False
    if quiet_start == quiet_end:
        return False
    if quiet_start < quiet_end:
        return quiet_start <= hour < quiet_end
    return hour >= quiet_start or hour < quiet_end


def http_json(url, payload=None, timeout=10):
    data = None
    headers = {'User-Agent': 'GiaiTich-ChatOps-Bot/1.1'}
    if payload is not None:
        data = json.dumps(payload).encode('utf-8')
        headers['Content-Type'] = 'application/json'
    req = urllib.request.Request(url, data=data, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as resp:  # nosec B310
        return resp.status, json.loads(resp.read().decode('utf-8'))


def prom_query_scalar(expr, default=None):
    url = f'{PROMETHEUS_URL}/api/v1/query?{urllib.parse.urlencode({"query": expr})}'
    try:
        _, body = http_json(url, timeout=6)
        results = body.get('data', {}).get('result', [])
        if not results:
            return default
        val = float(results[0]['value'][1])
        if val != val:  # NaN check
            return default
        return val
    except Exception:
        return default


def prom_query_vector(expr):
    url = f'{PROMETHEUS_URL}/api/v1/query?{urllib.parse.urlencode({"query": expr})}'
    try:
        _, body = http_json(url, timeout=6)
        return body.get('data', {}).get('result', [])
    except Exception:
        return []


def format_duration(seconds):
    if seconds is None or seconds < 0:
        return 'N/A'
    total = int(seconds)
    days, rem = divmod(total, 86400)
    hours, rem = divmod(rem, 3600)
    mins, _ = divmod(rem, 60)
    if days > 0:
        return f'{days}d {hours}h {mins}m'
    if hours > 0:
        return f'{hours}h {mins}m'
    return f'{mins}m'


def format_latency_ms(seconds):
    if seconds is None:
        return 'N/A'
    if seconds >= 1.0:
        return f'{seconds:.2f}s'
    return f'{seconds * 1000:.0f}ms'


def status_icon(val):
    return '🟢 ONLINE' if val == 1 else '🔴 OFFLINE'


def collect_status_snapshot():
    return {
        'web_up': prom_query_scalar('up{job="giaitich_app"}', 0),
        'worker_up': prom_query_scalar('up{job="giaitich_latex_worker"}', 0),
        'node_up': prom_query_scalar('up{job="giaitich_node_exporter"}', 0),
        'firing_alerts': int(prom_query_scalar('count(ALERTS{alertstate="firing"}) or vector(0)', 0) or 0),
        'cpu_pct': prom_query_scalar('100 - (avg(rate(node_cpu_seconds_total{job="giaitich_node_exporter",mode="idle"}[1m])) * 100)'),
        'ram_pct': prom_query_scalar('(1 - (node_memory_MemAvailable_bytes{job="giaitich_node_exporter"} / node_memory_MemTotal_bytes{job="giaitich_node_exporter"})) * 100'),
        'disk_pct': prom_query_scalar('(1 - (node_filesystem_avail_bytes{job="giaitich_node_exporter",mountpoint="/",fstype!="tmpfs"} / node_filesystem_size_bytes{job="giaitich_node_exporter",mountpoint="/",fstype!="tmpfs"})) * 100'),
        'load1': prom_query_scalar('node_load1{job="giaitich_node_exporter"}'),
        'uptime_s': prom_query_scalar('time() - node_boot_time_seconds{job="giaitich_node_exporter"}'),
        'rps': prom_query_scalar('sum(rate(flask_http_request_total{job="giaitich_app"}[1m])) or vector(0)', 0.0),
        'slo_pct': prom_query_scalar('(1 - ((sum(rate(flask_http_request_total{job="giaitich_app",status=~"5.."}[5m])) or vector(0)) / clamp_min(sum(rate(flask_http_request_total{job="giaitich_app"}[5m])), 1e-6))) * 100', 100.0),
        'p95_s': prom_query_scalar('histogram_quantile(0.95, sum by (le) (rate(flask_http_request_duration_seconds_bucket{job="giaitich_app"}[5m])))'),
    }


def format_status_message(snap, state, is_scheduled=False):
    all_up = snap['web_up'] == 1 and snap['worker_up'] == 1 and snap['node_up'] == 1
    high_load = (snap['cpu_pct'] or 0) >= 80 or (snap['ram_pct'] or 0) >= 85
    if not all_up or snap['firing_alerts'] > 0:
        header_badge = '🔴 <b>CẦN CHÚ Ý</b>'
    elif high_load:
        header_badge = '🟡 <b>TẢI CAO</b>'
    else:
        header_badge = '🟢 <b>HỆ THỐNG ỔN ĐỊNH</b>'

    title = '⏰ <b>BÁO CÁO ĐỊNH KỲ — GIẢI TÍCH HUST</b>' if is_scheduled else '📡 <b>TRẠNG THÁI HỆ THỐNG — GIẢI TÍCH HUST</b>'
    ts = now_local().strftime('%H:%M:%S %d/%m/%Y')
    cpu_str = f"{snap['cpu_pct']:.1f}%" if snap['cpu_pct'] is not None else 'N/A'
    ram_str = f"{snap['ram_pct']:.1f}%" if snap['ram_pct'] is not None else 'N/A'
    disk_str = f"{snap['disk_pct']:.1f}%" if snap['disk_pct'] is not None else 'N/A'
    load_str = f"{snap['load1']:.2f}" if snap['load1'] is not None else 'N/A'
    slo_str = f"{snap['slo_pct']:.2f}%" if snap['slo_pct'] is not None else 'N/A'
    rps_str = f"{snap['rps']:.2f} req/s" if snap['rps'] is not None else '0.00 req/s'

    interval = state.get('report_interval_minutes', 0)
    report_desc = f'mỗi {interval} phút' if interval and interval > 0 else 'đang tắt'
    q_start, q_end = state.get('quiet_start'), state.get('quiet_end')
    quiet_desc = f' · Yên tĩnh {q_start:02d}h–{q_end:02d}h' if q_start is not None and q_end is not None else ''

    return (
        f'{title}\n'
        f'Tình trạng: {header_badge}\n'
        f'🕒 <i>{ts} (GMT+7)</i>\n\n'
        f'<b>1. Dịch vụ</b>\n'
        f'• Web App: {status_icon(snap["web_up"])}\n'
        f'• LaTeX Worker: {status_icon(snap["worker_up"])}\n'
        f'• Node Exporter: {status_icon(snap["node_up"])}\n'
        f'• Cảnh báo đang nổ: <b>{snap["firing_alerts"]}</b>\n\n'
        f'<b>2. Hiệu năng Web</b>\n'
        f'• Tỷ lệ thành công (SLO): <b>{slo_str}</b>\n'
        f'• Lưu lượng: <b>{rps_str}</b> · P95: <b>{format_latency_ms(snap["p95_s"])}</b>\n\n'
        f'<b>3. Tài nguyên máy chủ</b>\n'
        f'• CPU: <b>{cpu_str}</b> · RAM: <b>{ram_str}</b> · Ổ đĩa: <b>{disk_str}</b>\n'
        f'• Load 1m: <b>{load_str}</b> · Uptime: <b>{format_duration(snap["uptime_s"])}</b>\n\n'
        f'⚙️ <i>Báo cáo tự động: {report_desc}{quiet_desc}</i>'
    )


def build_main_keyboard(state, is_admin=True):
    row1 = [
        {'text': '🔄 Làm mới', 'callback_data': 'cb:status'},
        {'text': '📈 Xu hướng 24h', 'callback_data': 'cb:trend'},
        {'text': '🚨 Cảnh báo', 'callback_data': 'cb:alert'},
    ]
    row2 = [
        {'text': '📊 Nghiệp vụ', 'callback_data': 'cb:metrics'},
        {'text': '🩺 Health', 'callback_data': 'cb:health'},
        {'text': '📝 Log lỗi', 'callback_data': 'cb:logs'},
    ]
    rows = [row1, row2]
    if is_admin:
        interval = state.get('report_interval_minutes', 0)
        toggle_label = '🔕 Tắt báo định kỳ' if interval and interval > 0 else '🔔 Bật báo 30 phút'
        rows.append([{'text': toggle_label, 'callback_data': 'cb:toggle_report'}])
    return {'inline_keyboard': rows}


def format_bytes_gb(num_bytes):
    if num_bytes is None:
        return 'N/A'
    return f'{num_bytes / (1024 ** 3):.1f} GB'


def collect_trend_snapshot():
    return {
        'req_24h': prom_query_scalar('sum(increase(flask_http_request_total{job="giaitich_app"}[24h])) or vector(0)', 0.0),
        'req_prev_24h': prom_query_scalar('sum(increase(flask_http_request_total{job="giaitich_app"}[24h] offset 24h)) or vector(0)', 0.0),
        'err5xx_24h': prom_query_scalar('sum(increase(flask_http_request_total{job="giaitich_app",status=~"5.."}[24h])) or vector(0)', 0.0),
        'exams_24h': prom_query_scalar('sum(increase(giaitich_exams_generated_total[24h])) or vector(0)', 0.0),
        'pdfs_24h': prom_query_scalar('sum(increase(giaitich_worker_pdf_compilations_total[24h])) or vector(0)', 0.0),
        'cpu_avg_24h': prom_query_scalar('avg_over_time((100 - (avg(rate(node_cpu_seconds_total{job="giaitich_node_exporter",mode="idle"}[5m])) * 100))[24h:5m])'),
        'cpu_max_24h': prom_query_scalar('max_over_time((100 - (avg(rate(node_cpu_seconds_total{job="giaitich_node_exporter",mode="idle"}[5m])) * 100))[24h:5m])'),
        'ram_avg_24h': prom_query_scalar('avg_over_time(((1 - (node_memory_MemAvailable_bytes{job="giaitich_node_exporter"} / node_memory_MemTotal_bytes{job="giaitich_node_exporter"})) * 100)[24h:5m])'),
        'ram_max_24h': prom_query_scalar('max_over_time(((1 - (node_memory_MemAvailable_bytes{job="giaitich_node_exporter"} / node_memory_MemTotal_bytes{job="giaitich_node_exporter"})) * 100)[24h:5m])'),
        'disk_pred_7d': prom_query_scalar('clamp_min(predict_linear(node_filesystem_avail_bytes{job="giaitich_node_exporter",mountpoint="/",fstype!="tmpfs"}[6h], 7*86400), 0)'),
    }


def format_trend_message(snap):
    ts = now_local().strftime('%H:%M:%S %d/%m/%Y')
    req_24h = int(round(snap.get('req_24h') or 0))
    req_prev = int(round(snap.get('req_prev_24h') or 0))
    err5xx = int(round(snap.get('err5xx_24h') or 0))
    slo_24h = (1.0 - (err5xx / max(req_24h, 1))) * 100.0
    if req_prev > 0:
        delta_pct = ((req_24h - req_prev) / req_prev) * 100.0
        arrow = '📈' if delta_pct > 5 else '📉' if delta_pct < -5 else '➖'
        delta_str = f'{arrow} {delta_pct:+.1f}% so với 24h trước'
    else:
        delta_str = 'Chưa đủ dữ liệu 48h để so sánh'

    cpu_avg = f"{snap['cpu_avg_24h']:.1f}%" if snap.get('cpu_avg_24h') is not None else 'N/A'
    cpu_max = f"{snap['cpu_max_24h']:.1f}%" if snap.get('cpu_max_24h') is not None else 'N/A'
    ram_avg = f"{snap['ram_avg_24h']:.1f}%" if snap.get('ram_avg_24h') is not None else 'N/A'
    ram_max = f"{snap['ram_max_24h']:.1f}%" if snap.get('ram_max_24h') is not None else 'N/A'

    return (
        '📈 <b>TỔNG HỢP 24 GIỜ & XU HƯỚNG — GIẢI TÍCH HUST</b>\n'
        f'🕒 <i>{ts} (GMT+7)</i>\n\n'
        f'<b>1. Lưu lượng & Độ tin cậy (24h)</b>\n'
        f'• Tổng Request: <b>{req_24h:,}</b> ({delta_str})\n'
        f'• Lỗi máy chủ 5xx: <b>{err5xx}</b> · SLO 24h: <b>{slo_24h:.2f}%</b>\n\n'
        f'<b>2. Nghiệp vụ tích lũy (24h)</b>\n'
        f'• Đề SymPy đã sinh: <b>{int(round(snap.get("exams_24h") or 0))}</b>\n'
        f'• Lượt biên dịch PDF Worker: <b>{int(round(snap.get("pdfs_24h") or 0))}</b>\n\n'
        f'<b>3. Xu hướng Tài nguyên & Dự báo</b>\n'
        f'• CPU 24h: TB <b>{cpu_avg}</b> · Đỉnh <b>{cpu_max}</b>\n'
        f'• RAM 24h: TB <b>{ram_avg}</b> · Đỉnh <b>{ram_max}</b>\n'
        f'• Dự báo ổ đĩa trống sau 7 ngày: <b>{format_bytes_gb(snap.get("disk_pred_7d"))}</b>'
    )


def format_alerts_message():
    ts = now_local().strftime('%H:%M:%S %d/%m/%Y')
    try:
        _, body = http_json(f'{PROMETHEUS_URL}/api/v1/alerts', timeout=6)
        alerts = body.get('data', {}).get('alerts', [])
        firing = [a for a in alerts if a.get('state') == 'firing']
    except Exception as exc:
        return f'⚠️ Không truy vấn được Prometheus Alerts: <code>{html.escape(str(exc))}</code>'

    if not firing:
        return (
            f'🚨 <b>TRẠNG THÁI CẢNH BÁO</b>\n'
            f'🕒 <i>{ts}</i>\n\n'
            f'✅ <b>Không có cảnh báo nào đang kích hoạt (0 FIRING).</b>\n'
            f'Hệ thống Web, LaTeX Worker, CPU và RAM đều trong ngưỡng an toàn.'
        )

    lines = [
        f'🚨 <b>ĐANG CÓ {len(firing)} CẢNH BÁO KÍCH HOẠT</b>',
        f'🕒 <i>{ts}</i>\n',
    ]
    for item in firing[:10]:
        labels = item.get('labels', {})
        ann = item.get('annotations', {})
        name = html.escape(labels.get('alertname', 'Unknown'))
        sev = html.escape(labels.get('severity', 'warning').upper())
        summary = html.escape(ann.get('summary') or ann.get('description') or 'Không có mô tả')
        lines.append(f'• <b>[{sev}] {name}</b>\n  {summary}')
    return '\n'.join(lines)


def format_metrics_message():
    ts = now_local().strftime('%H:%M:%S %d/%m/%Y')
    exams = int(prom_query_scalar('sum(giaitich_exams_generated_total) or vector(0)', 0) or 0)
    pdfs_app = int(prom_query_scalar('sum(giaitich_pdf_compilations_total) or vector(0)', 0) or 0)
    pdfs_worker = int(prom_query_scalar('sum(giaitich_worker_pdf_compilations_total) or vector(0)', 0) or 0)
    subs = int(prom_query_scalar('sum(giaitich_student_submissions_total) or vector(0)', 0) or 0)
    sympy_p95 = prom_query_scalar('histogram_quantile(0.95, sum by (le) (rate(giaitich_exam_generation_seconds_bucket[15m])))')
    pdf_p95 = prom_query_scalar('histogram_quantile(0.95, sum by (le) (rate(giaitich_worker_pdf_compilation_seconds_bucket[15m])))')
    top_routes = prom_query_vector(
        'topk(5, sum by (path) (rate(flask_http_request_duration_seconds_count{job="giaitich_app",path!="/metrics"}[15m])))'
    )

    lines = [
        '📊 <b>CHỈ SỐ NGHIỆP VỤ — GIẢI TÍCH HUST</b>',
        f'🕒 <i>{ts}</i>\n',
        f'• Đề SymPy đã sinh: <b>{exams}</b>',
        f'• Yêu cầu xuất PDF (Web): <b>{pdfs_app}</b>',
        f'• Biên dịch PDF (Worker): <b>{pdfs_worker}</b>',
        f'• Bài thi sinh viên nộp: <b>{subs}</b>\n',
        '⚡ <b>Tốc độ xử lý (P95 — 15 phút)</b>',
        f'• Sinh đề SymPy: <b>{format_latency_ms(sympy_p95)}</b>',
        f'• Biên dịch PDF LaTeX: <b>{format_latency_ms(pdf_p95)}</b>',
    ]

    if top_routes:
        lines.append('\n🔥 <b>Top 5 API truy cập nhiều nhất (15p)</b>')
        for entry in top_routes:
            path = html.escape(entry.get('metric', {}).get('path', '/'))
            val = float(entry['value'][1])
            lines.append(f'• <code>{path}</code>: <b>{val:.3f} req/s</b>')

    return '\n'.join(lines)


def format_health_message():
    ts = now_local().strftime('%H:%M:%S %d/%m/%Y')
    ready_url = f'{PUBLIC_APP_URL}/ready'
    start = time.monotonic()
    try:
        code, body = http_json(ready_url, timeout=8)
        elapsed_ms = (time.monotonic() - start) * 1000
        checks = body.get('checks', {})
        db_ok = '🟢 OK' if checks.get('database') else '🔴 LỖI'
        redis_ok = '🟢 OK' if checks.get('redis') else '🔴 LỖI'
        latex_ok = '🟢 OK' if checks.get('latex') else '🔴 LỖI'
        overall = '🟢 READY' if body.get('ready') and code == 200 else f'🔴 HTTP {code}'
        return (
            f'🩺 <b>KIỂM TRA TRỰC TIẾP HTTPS ({html.escape(PUBLIC_APP_URL)})</b>\n'
            f'🕒 <i>{ts}</i>\n\n'
            f'• Trạng thái chung: <b>{overall}</b>\n'
            f'• Độ trễ Cloudflare → Azure: <b>{elapsed_ms:.0f} ms</b>\n'
            f'• Phiên bản App: <code>{html.escape(str(body.get("version", "N/A")))}</code>\n\n'
            f'<b>Thành phần phụ thuộc</b>\n'
            f'• PostgreSQL Database: {db_ok}\n'
            f'• Redis Cache/Flags: {redis_ok}\n'
            f'• LaTeX PDF Worker: {latex_ok}'
        )
    except Exception as exc:
        elapsed_ms = (time.monotonic() - start) * 1000
        return (
            f'🩺 <b>KIỂM TRA TRỰC TIẾP HTTPS</b>\n'
            f'🕒 <i>{ts}</i>\n\n'
            f'🔴 <b>KHÔNG KẾT NỐI ĐƯỢC</b> tới <code>{html.escape(ready_url)}</code>\n'
            f'• Thời gian chờ: <b>{elapsed_ms:.0f} ms</b>\n'
            f'• Chi tiết: <code>{html.escape(str(exc))}</code>'
        )


def format_logs_message(mode='errors'):
    ts = now_local().strftime('%H:%M:%S %d/%m/%Y')
    end_ns = int(time.time() * 1e9)
    start_ns = end_ns - int(3600 * 1e9)
    if mode == 'all':
        logql = '{job="giaitich_app"}'
        title = '📝 <b>8 DÒNG NHẬT KÝ MỚI NHẤT (LOKI — 1 GIỜ QUA)</b>'
    else:
        logql = '{job="giaitich_app"} |~ "(?i)(ERROR|WARNING|ALERTMANAGER|Tu choi|khong an toan|403|429|500)"'
        title = '📝 <b>NHẬT KÝ LỖI & BẢO MẬT MỚI NHẤT (LOKI — 1 GIỜ QUA)</b>'

    params = urllib.parse.urlencode({
        'query': logql,
        'limit': 8,
        'start': start_ns,
        'end': end_ns,
        'direction': 'backward',
    })
    try:
        _, body = http_json(f'{LOKI_URL}/loki/api/v1/query_range?{params}', timeout=8)
        streams = body.get('data', {}).get('result', [])
        entries = []
        for stream in streams:
            for ts_ns, raw_line in stream.get('values', []):
                entries.append((int(ts_ns), raw_line))
        entries.sort(key=lambda item: item[0], reverse=True)
        entries = entries[:8]
    except Exception as exc:
        return f'⚠️ Không truy vấn được Loki: <code>{html.escape(str(exc))}</code>'

    if not entries:
        return (
            f'{title}\n🕒 <i>{ts}</i>\n\n'
            f'✅ Không ghi nhận dòng log bất thường nào trong 1 giờ qua.\n'
            f'<i>(Dùng /logs all để xem cả log INFO thông thường.)</i>'
        )

    lines = [title, f'🕒 <i>{ts}</i>\n']
    for ts_ns, raw_line in entries:
        dt = datetime.fromtimestamp(ts_ns / 1e9, tz=now_local().tzinfo).strftime('%H:%M:%S')
        level = 'INFO'
        msg = raw_line
        try:
            parsed = json.loads(raw_line)
            level = str(parsed.get('level', 'INFO')).upper()
            msg = str(parsed.get('message', raw_line))
        except Exception:
            pass
        msg_short = html.escape(msg[:150] + ('...' if len(msg) > 150 else ''))
        badge = '🔴' if level == 'ERROR' else '🟡' if level == 'WARNING' else '🔵'
        lines.append(f'{badge} <code>{dt}</code> <b>[{level}]</b> {msg_short}')
    return '\n'.join(lines)


def format_links_message():
    return (
        '🔗 <b>LIÊN KẾT NHANH — GIẢI TÍCH HUST</b>\n\n'
        f'• 🌐 <b>Web App (HTTPS):</b> {html.escape(PUBLIC_APP_URL)}\n'
        f'• 📊 <b>Grafana 01 — Trung tâm Giám sát:</b> {html.escape(GRAFANA_URL)}/d/giaitich-overview\n'
        f'• 🖥️ <b>Grafana 02 — Hạ tầng & Tiến trình:</b> {html.escape(GRAFANA_URL)}/d/giaitich-infra\n'
        f'• 🛡️ <b>Grafana 03 — Nhật ký & Bảo mật:</b> {html.escape(GRAFANA_URL)}/d/giaitich-logs-security\n'
        f'• 📈 <b>Grafana 04 — Tổng hợp & Xu hướng:</b> {html.escape(GRAFANA_URL)}/d/giaitich-trends\n'
        f'• 🚀 <b>GitHub Actions DevSecOps:</b> {html.escape(GITHUB_ACTIONS_URL)}'
    )


def format_users_message(admin_ids, state):
    allowed = state.get('allowed_users', {})
    lines = ['🔐 <b>DANH SÁCH QUYỀN TRUY CẬP BOT</b>\n', '<b>Admin (Toàn quyền):</b>']
    for aid in sorted(admin_ids):
        lines.append(f'• <code>{aid}</code> (Quản trị viên)')
    lines.append('\n<b>Người dùng được cấp phép (Xem giám sát):</b>')
    if not allowed:
        lines.append('• <i>Chưa cấp phép cho ai ngoài Admin.</i>')
    else:
        for uid_str, info in sorted(allowed.items()):
            name = html.escape(str(info.get('name') or 'Không rõ tên'))
            uname = info.get('username')
            uname_str = f' (@{html.escape(str(uname))})' if uname else ''
            added = html.escape(str(info.get('added_at') or ''))
            lines.append(f'• <code>{html.escape(uid_str)}</code> — {name}{uname_str} <i>{added}</i>')
    lines.append('\n<i>Dùng <code>/allow &lt;chat_id&gt;</code> để thêm hoặc <code>/revoke &lt;chat_id&gt;</code> để thu hồi.</i>')
    return '\n'.join(lines)


def format_help_message(state, is_admin=True):
    lines = [
        '🤖 <b>GIẢI TÍCH HUST — CHATOPS SRE BOT</b>\n',
        '<b>Lệnh giám sát:</b>',
        '• /status — Tổng quan server, SLO, CPU/RAM/Ổ đĩa, P95',
        '• /trend — Tổng hợp 24 giờ, so sánh hôm qua & dự báo ổ đĩa',
        '• /alert — Xem danh sách cảnh báo đang kích hoạt',
        '• /metrics — Số đề SymPy, PDF Worker, bài nộp & Top API',
        '• /health — Kiểm tra trực tiếp <code>huangcalculus.me/ready</code>',
        '• /logs — Xem log lỗi/bảo mật (<code>/logs all</code> xem tất cả)',
        '• /links — Mở nhanh Web App, 3 Dashboard Grafana & CI/CD',
    ]
    if is_admin:
        interval = state.get('report_interval_minutes', 0)
        report_str = f'mỗi {interval} phút' if interval and interval > 0 else 'đang tắt'
        q_start, q_end = state.get('quiet_start'), state.get('quiet_end')
        quiet_str = f'{q_start:02d}h–{q_end:02d}h' if q_start is not None and q_end is not None else 'đang tắt'
        lines.extend([
            '\n<b>Lệnh quản trị (chỉ Admin):</b>',
            '• /report <code>[phút|off]</code> — Đổi chu kỳ báo cáo tự động',
            '• /quiet <code>[HH-HH|off]</code> — Giờ yên tĩnh ban đêm',
            '• /users — Xem danh sách tài khoản được cấp phép',
            '• /allow <code>&lt;chat_id&gt;</code> — Cấp quyền truy cập & mở Menu',
            '• /revoke <code>&lt;chat_id&gt;</code> — Thu hồi quyền & ẩn Menu',
            f'\n⚙️ <b>Cài đặt:</b> Báo cáo <b>{report_str}</b> · Yên tĩnh <b>{quiet_str}</b> · Quyền mở rộng: <b>{len(state.get("allowed_users", {}))}</b> người',
        ])
    return '\n'.join(lines)


def handle_report_command(arg_text, state, state_path=None):
    arg = (arg_text or '').strip().lower()
    if not arg:
        cur = state.get('report_interval_minutes', 0)
        status = f'đang bật (<b>mỗi {cur} phút</b>)' if cur > 0 else '<b>đang tắt</b>'
        return (
            f'⏰ Báo cáo định kỳ hiện tại: {status}.\n'
            'Dùng <code>/report 30</code> để gửi mỗi 30 phút (5–1440 phút), hoặc <code>/report off</code> để tắt.'
        )
    if arg in {'off', 'tat', '0', 'stop'}:
        state['report_interval_minutes'] = 0
        save_state(state, state_path)
        return '🔕 Đã <b>tắt</b> báo cáo định kỳ. Cảnh báo sự cố khẩn cấp từ Alertmanager vẫn hoạt động bình thường.'
    if arg.isdigit():
        minutes = int(arg)
        if 5 <= minutes <= 1440:
            state['report_interval_minutes'] = minutes
            save_state(state, state_path)
            return f'✅ Đã đặt báo cáo định kỳ tự động: <b>mỗi {minutes} phút</b>.'
    return '⚠️ Cú pháp chưa đúng. Ví dụ hợp lệ: <code>/report 30</code> (từ 5 đến 1440 phút) hoặc <code>/report off</code>.'


def handle_quiet_command(arg_text, state, state_path=None):
    arg = (arg_text or '').strip().lower()
    if not arg:
        q_start, q_end = state.get('quiet_start'), state.get('quiet_end')
        if q_start is not None and q_end is not None:
            return (
                f'🌙 Giờ yên tĩnh hiện tại: <b>{q_start:02d}:00 – {q_end:02d}:00</b>.\n'
                'Dùng <code>/quiet off</code> để tắt hoặc <code>/quiet 23-07</code> để đổi khung giờ.'
            )
        return '🌙 Giờ yên tĩnh hiện <b>đang tắt</b>. Dùng <code>/quiet 23-07</code> để tạm nghỉ báo cáo định kỳ từ 23h đến 7h sáng.'
    if arg in {'off', 'tat', 'none'}:
        state['quiet_start'] = None
        state['quiet_end'] = None
        save_state(state, state_path)
        return '🔔 Đã <b>tắt</b> chế độ giờ yên tĩnh.'
    if '-' in arg:
        parts = arg.split('-', 1)
        if parts[0].strip().isdigit() and parts[1].strip().isdigit():
            start_h = int(parts[0].strip())
            end_h = int(parts[1].strip())
            if 0 <= start_h <= 23 and 0 <= end_h <= 23 and start_h != end_h:
                state['quiet_start'] = start_h
                state['quiet_end'] = end_h
                save_state(state, state_path)
                return (
                    f'🌙 Đã bật giờ yên tĩnh: <b>{start_h:02d}:00 – {end_h:02d}:00</b>.\n'
                    'Báo cáo định kỳ sẽ tạm nghỉ trong khung giờ này (cảnh báo sự cố khẩn cấp vẫn gửi ngay).'
                )
    return '⚠️ Cú pháp chưa đúng. Ví dụ hợp lệ: <code>/quiet 23-07</code> hoặc <code>/quiet off</code>.'


class TelegramChatOpsBot:
    def __init__(self, token, admin_chat_ids, state_path=None):
        self.token = token
        self.api_base = f'https://api.telegram.org/bot{token}'
        self.admin_chat_ids = set(admin_chat_ids)
        self.state_path = state_path or STATE_FILE
        self.state = load_state(self.state_path)
        self.state_lock = threading.Lock()
        self.last_report_monotonic = time.monotonic()
        self.intrusion_cooldowns = {}
        self.pending_strangers = {}

    def is_admin(self, chat_id):
        return chat_id in self.admin_chat_ids

    def is_authorized(self, chat_id):
        if chat_id in self.admin_chat_ids:
            return True
        with self.state_lock:
            return str(chat_id) in self.state.get('allowed_users', {})

    def api_call(self, method, payload=None, timeout=15):
        _, body = http_json(f'{self.api_base}/{method}', payload=payload, timeout=timeout)
        return body

    def set_chat_menu(self, chat_id, is_admin=False):
        commands = ADMIN_BOT_COMMANDS if is_admin else USER_BOT_COMMANDS
        try:
            res = self.api_call('setMyCommands', {
                'commands': commands,
                'scope': {'type': 'chat', 'chat_id': int(chat_id)},
            })
            if not res.get('ok'):
                logger.warning('setMyCommands (chat %s) loi: %s', chat_id, res)
        except Exception as exc:
            logger.warning('Khong the gan menu cho chat %s: %s', chat_id, exc)

    def delete_chat_menu(self, chat_id):
        try:
            self.api_call('deleteMyCommands', {
                'scope': {'type': 'chat', 'chat_id': int(chat_id)},
            })
        except Exception as exc:
            logger.warning('Khong the xoa menu cho chat %s: %s', chat_id, exc)

    def register_private_menus(self):
        """Clear global default menu so strangers see nothing; assign menus only to authorized chats."""
        try:
            self.api_call('deleteMyCommands', {'scope': {'type': 'default'}})
            self.api_call('deleteMyCommands', {'scope': {'type': 'all_private_chats'}})
            self.api_call('deleteMyCommands', {'scope': {'type': 'all_group_chats'}})
        except Exception as exc:
            logger.warning('Khong the xoa menu mac dinh: %s', exc)

        for admin_id in self.admin_chat_ids:
            self.set_chat_menu(admin_id, is_admin=True)
        with self.state_lock:
            allowed_keys = list(self.state.get('allowed_users', {}).keys())
        for uid_str in allowed_keys:
            if uid_str.lstrip('-').isdigit():
                self.set_chat_menu(int(uid_str), is_admin=False)
        logger.info(
            'Da bat Private Menu Scope: an menu toan cuc, gan menu cho %d admin & %d nguoi dung.',
            len(self.admin_chat_ids),
            len(allowed_keys),
        )

    def grant_user_access(self, target_chat_id, name='', username=''):
        uid_str = str(target_chat_id)
        with self.state_lock:
            self.state.setdefault('allowed_users', {})[uid_str] = {
                'name': name or 'Người dùng được cấp phép',
                'username': username or '',
                'added_at': now_local().strftime('%d/%m %H:%M'),
            }
            save_state(self.state, self.state_path)
        self.set_chat_menu(target_chat_id, is_admin=False)

    def revoke_user_access(self, target_chat_id):
        uid_str = str(target_chat_id)
        with self.state_lock:
            removed = self.state.get('allowed_users', {}).pop(uid_str, None)
            if removed is not None:
                save_state(self.state, self.state_path)
        self.delete_chat_menu(target_chat_id)
        return removed is not None

    def send_message(self, chat_id, text, reply_markup=None):
        payload = {
            'chat_id': chat_id,
            'text': text,
            'parse_mode': 'HTML',
            'disable_web_page_preview': True,
        }
        if reply_markup:
            payload['reply_markup'] = reply_markup
        try:
            return self.api_call('sendMessage', payload)
        except Exception as exc:
            logger.error('Loi sendMessage toi %s: %s', chat_id, exc)
            return None

    def edit_message(self, chat_id, message_id, text, reply_markup=None):
        payload = {
            'chat_id': chat_id,
            'message_id': message_id,
            'text': text,
            'parse_mode': 'HTML',
            'disable_web_page_preview': True,
        }
        if reply_markup:
            payload['reply_markup'] = reply_markup
        try:
            return self.api_call('editMessageText', payload)
        except urllib.error.HTTPError as exc:
            if exc.code == 400:
                return None
            logger.error('Loi HTTP editMessageText: %s', exc)
            return None
        except Exception as exc:
            logger.error('Loi editMessageText: %s', exc)
            return None

    def answer_callback(self, callback_id, text=''):
        try:
            self.api_call('answerCallbackQuery', {'callback_query_id': callback_id, 'text': text})
        except Exception:
            pass

    def handle_unauthorized_message(self, message):
        chat = message.get('chat') or {}
        sender = message.get('from') or {}
        chat_id = chat.get('id')
        if not chat_id:
            return

        full_name = ' '.join(
            part for part in (sender.get('first_name'), sender.get('last_name')) if part
        ).strip() or chat.get('title') or 'Không rõ tên'
        username = sender.get('username') or ''
        preview = (message.get('text') or '').strip()[:100]
        self.pending_strangers[str(chat_id)] = {'name': full_name, 'username': username}
        logger.warning('Chan truy cap trai phep tu chat_id=%s (%s @%s)', chat_id, full_name, username)

        now_mono = time.monotonic()
        last_notified = self.intrusion_cooldowns.get(chat_id)
        if last_notified is not None and (now_mono - last_notified) < INTRUSION_ALERT_COOLDOWN_SECONDS:
            return
        self.intrusion_cooldowns[chat_id] = now_mono

        uname_str = f' (@{html.escape(username)})' if username else ''
        alert_text = (
            '🛡️ <b>PHÁT HIỆN NGƯỜI LẠ TRUY CẬP BOT</b>\n\n'
            f'• Tên: <b>{html.escape(full_name)}</b>{uname_str}\n'
            f'• Chat ID: <code>{chat_id}</code>\n'
            f'• Nội dung gửi: <code>{html.escape(preview or "(trống)")}</code>\n\n'
            '<i>Bot đã tự động chặn và ẩn Menu 3 gạch với người này.</i>'
        )
        kb = {
            'inline_keyboard': [[
                {'text': '✅ Cấp phép ngay', 'callback_data': f'cb:allow:{chat_id}'},
                {'text': '🚫 Từ chối / Bỏ qua', 'callback_data': f'cb:deny:{chat_id}'},
            ]]
        }
        for admin_id in self.admin_chat_ids:
            self.send_message(admin_id, alert_text, kb)

    def dispatch_command(self, chat_id, raw_text):
        text = (raw_text or '').strip()
        if not text:
            return
        parts = text.split(None, 1)
        cmd = parts[0].lower().split('@')[0]
        arg = parts[1].strip() if len(parts) > 1 else ''
        admin = self.is_admin(chat_id)

        with self.state_lock:
            state_copy = dict(self.state)

        if cmd in {'/start', '/status'}:
            snap = collect_status_snapshot()
            self.send_message(chat_id, format_status_message(snap, state_copy), build_main_keyboard(state_copy, admin))
        elif cmd in {'/trend', '/summary'}:
            snap = collect_trend_snapshot()
            self.send_message(chat_id, format_trend_message(snap), build_main_keyboard(state_copy, admin))
        elif cmd in {'/alert', '/alerts'}:
            self.send_message(chat_id, format_alerts_message(), build_main_keyboard(state_copy, admin))
        elif cmd == '/metrics':
            self.send_message(chat_id, format_metrics_message(), build_main_keyboard(state_copy, admin))
        elif cmd == '/health':
            self.send_message(chat_id, format_health_message(), build_main_keyboard(state_copy, admin))
        elif cmd == '/logs':
            mode = 'all' if arg.lower() == 'all' else 'errors'
            self.send_message(chat_id, format_logs_message(mode), build_main_keyboard(state_copy, admin))
        elif cmd == '/links':
            self.send_message(chat_id, format_links_message())
        elif cmd == '/help':
            self.send_message(chat_id, format_help_message(state_copy, admin))
        elif cmd in {'/report', '/quiet', '/users', '/allow', '/revoke'}:
            if not admin:
                self.send_message(chat_id, '⛔ Lệnh này chỉ dành cho <b>Admin</b>.')
                return
            if cmd == '/report':
                with self.state_lock:
                    reply = handle_report_command(arg, self.state, self.state_path)
                    self.last_report_monotonic = time.monotonic()
                self.send_message(chat_id, reply)
            elif cmd == '/quiet':
                with self.state_lock:
                    reply = handle_quiet_command(arg, self.state, self.state_path)
                self.send_message(chat_id, reply)
            elif cmd == '/users':
                with self.state_lock:
                    reply = format_users_message(self.admin_chat_ids, self.state)
                self.send_message(chat_id, reply)
            elif cmd == '/allow':
                if not arg or not arg.lstrip('-').isdigit():
                    self.send_message(chat_id, '⚠️ Dùng đúng cú pháp: <code>/allow &lt;chat_id&gt;</code> (ví dụ <code>/allow 123456789</code>).')
                    return
                target_id = int(arg)
                if target_id in self.admin_chat_ids:
                    self.send_message(chat_id, f'ℹ️ <code>{target_id}</code> đã là Admin.')
                    return
                info = self.pending_strangers.get(str(target_id), {})
                self.grant_user_access(target_id, info.get('name', ''), info.get('username', ''))
                self.send_message(chat_id, f'✅ Đã cấp quyền truy cập và bật Menu 3 gạch cho <code>{target_id}</code>.')
                self.send_message(target_id, '✅ Bạn đã được Admin cấp quyền sử dụng <b>Giải Tích HUST SRE Bot</b>. Bấm vào Menu 3 gạch (/) hoặc gõ /status để bắt đầu.')
            elif cmd == '/revoke':
                if not arg or not arg.lstrip('-').isdigit():
                    self.send_message(chat_id, '⚠️ Dùng đúng cú pháp: <code>/revoke &lt;chat_id&gt;</code>.')
                    return
                target_id = int(arg)
                if target_id in self.admin_chat_ids:
                    self.send_message(chat_id, '⛔ Không thể thu hồi quyền của chính Admin.')
                    return
                removed = self.revoke_user_access(target_id)
                if removed:
                    self.send_message(chat_id, f'🚫 Đã thu hồi quyền và xóa Menu 3 gạch của <code>{target_id}</code>.')
                else:
                    self.send_message(chat_id, f'ℹ️ <code>{target_id}</code> không nằm trong danh sách được cấp phép.')
        else:
            self.send_message(
                chat_id,
                '❓ Không nhận diện được lệnh này. Hãy bấm vào <b>Menu 3 gạch (/)</b> hoặc gõ /help.',
            )

    def dispatch_callback(self, callback):
        cb_id = callback.get('id')
        data = callback.get('data', '')
        msg = callback.get('message') or {}
        chat_id = (msg.get('chat') or {}).get('id')
        message_id = msg.get('message_id')
        if not self.is_authorized(chat_id):
            logger.warning('Tu choi callback tu chat_id la: %s', chat_id)
            return

        admin = self.is_admin(chat_id)

        if data.startswith('cb:allow:') or data.startswith('cb:deny:'):
            if not admin:
                self.answer_callback(cb_id, 'Chỉ Admin mới có quyền duyệt.')
                return
            action, raw_uid = data.split(':', 2)[1:]
            if not raw_uid.lstrip('-').isdigit():
                return
            target_id = int(raw_uid)
            info = self.pending_strangers.get(str(target_id), {})
            label = html.escape(info.get('name') or str(target_id))
            if action == 'allow':
                self.grant_user_access(target_id, info.get('name', ''), info.get('username', ''))
                self.answer_callback(cb_id, 'Đã cấp phép!')
                self.edit_message(
                    chat_id,
                    message_id,
                    f'✅ <b>ĐÃ CẤP PHÉP TRUY CẬP</b>\n• Người dùng: <b>{label}</b> (<code>{target_id}</code>)\n• Đã mở Menu 3 gạch cho tài khoản này. Dùng <code>/revoke {target_id}</code> bất cứ lúc nào để thu hồi.',
                )
                self.send_message(target_id, '✅ Admin đã duyệt quyền truy cập <b>Giải Tích HUST SRE Bot</b> cho bạn. Hãy mở Menu 3 gạch (/) hoặc gõ /status.')
            else:
                self.revoke_user_access(target_id)
                self.answer_callback(cb_id, 'Đã từ chối.')
                self.edit_message(
                    chat_id,
                    message_id,
                    f'🚫 <b>ĐÃ TỪ CHỐI TRUY CẬP</b>\n• Tài khoản: <b>{label}</b> (<code>{target_id}</code>) tiếp tục bị chặn.',
                )
            return

        if data == 'cb:toggle_report':
            if not admin:
                self.answer_callback(cb_id, 'Chỉ Admin mới được đổi lịch báo cáo.')
                return
            with self.state_lock:
                cur = self.state.get('report_interval_minutes', 0)
                self.state['report_interval_minutes'] = 0 if cur > 0 else DEFAULT_REPORT_MINUTES
                save_state(self.state, self.state_path)
                self.last_report_monotonic = time.monotonic()
                state_copy = dict(self.state)
            note = 'Đã tắt báo cáo định kỳ' if state_copy['report_interval_minutes'] == 0 else f'Đã bật báo cáo mỗi {DEFAULT_REPORT_MINUTES} phút'
            self.answer_callback(cb_id, note)
            snap = collect_status_snapshot()
            self.edit_message(chat_id, message_id, format_status_message(snap, state_copy), build_main_keyboard(state_copy, admin))
            return

        self.answer_callback(cb_id, 'Đang cập nhật...')
        with self.state_lock:
            state_copy = dict(self.state)

        if data == 'cb:status':
            snap = collect_status_snapshot()
            text = format_status_message(snap, state_copy)
        elif data == 'cb:trend':
            snap = collect_trend_snapshot()
            text = format_trend_message(snap)
        elif data == 'cb:alert':
            text = format_alerts_message()
        elif data == 'cb:metrics':
            text = format_metrics_message()
        elif data == 'cb:health':
            text = format_health_message()
        elif data == 'cb:logs':
            text = format_logs_message('errors')
        else:
            return
        self.edit_message(chat_id, message_id, text, build_main_keyboard(state_copy, admin))

    def scheduler_loop(self):
        logger.info('Khoi dong bo lap lich bao cao dinh ky.')
        while True:
            time.sleep(15)
            with self.state_lock:
                interval = self.state.get('report_interval_minutes', 0)
                q_start = self.state.get('quiet_start')
                q_end = self.state.get('quiet_end')
                state_copy = dict(self.state)

            if not interval or interval <= 0:
                continue
            elapsed = time.monotonic() - self.last_report_monotonic
            if elapsed < interval * 60:
                continue

            current_hour = now_local().hour
            if is_in_quiet_hours(current_hour, q_start, q_end):
                self.last_report_monotonic = time.monotonic()
                logger.info('Dang trong gio yen tinh (%02dh-%02dh), bo qua bao cao dinh ky.', q_start, q_end)
                continue

            self.last_report_monotonic = time.monotonic()
            snap = collect_status_snapshot()
            msg = format_status_message(snap, state_copy, is_scheduled=True)
            kb = build_main_keyboard(state_copy, is_admin=True)
            for admin_id in self.admin_chat_ids:
                self.send_message(admin_id, msg, kb)
            logger.info('Da gui bao cao dinh ky (%d phut) toi %d admin.', interval, len(self.admin_chat_ids))

    def run_forever(self):
        self.register_private_menus()
        scheduler = threading.Thread(target=self.scheduler_loop, daemon=True)
        scheduler.start()

        offset = 0
        retry_delay = 5
        logger.info('Bat dau lang nghe lenh Telegram (Private RBAC Long Polling)...')
        while True:
            try:
                res = self.api_call('getUpdates', {'timeout': 25, 'offset': offset}, timeout=35)
                if not res.get('ok'):
                    time.sleep(retry_delay)
                    retry_delay = min(retry_delay * 2, 300)
                    continue
                retry_delay = 5
                for update in res.get('result', []):
                    offset = max(offset, int(update.get('update_id', 0)) + 1)
                    if 'callback_query' in update:
                        self.dispatch_callback(update['callback_query'])
                        continue
                    message = update.get('message') or {}
                    chat_id = (message.get('chat') or {}).get('id')
                    text = message.get('text', '')
                    if not chat_id or not text:
                        continue
                    if not self.is_authorized(chat_id):
                        self.handle_unauthorized_message(message)
                        continue
                    self.dispatch_command(chat_id, text)
            except urllib.error.HTTPError as exc:
                if exc.code in {401, 403, 429}:
                    retry_delay = max(retry_delay, 30)
                logger.warning('Loi HTTP polling (thu lai sau %ds): %s', retry_delay, exc)
                time.sleep(retry_delay)
                retry_delay = min(retry_delay * 2, 300)
            except Exception as exc:
                logger.warning('Loi vong lap polling (thu lai sau %ds): %s', retry_delay, exc)
                time.sleep(retry_delay)
                retry_delay = min(retry_delay * 2, 60)


def main():
    token = load_bot_token()
    if not token:
        logger.error('Khong tim thay TELEGRAM_BOT_TOKEN hoac file %s.', TOKEN_FILE)
        sys.exit(1)
    admins = get_admin_chat_ids()
    if not admins:
        logger.error('Chua cau hinh ADMIN_CHAT_IDS hop le.')
        sys.exit(1)
    bot = TelegramChatOpsBot(token, admins)
    bot.run_forever()


if __name__ == '__main__':
    main()
