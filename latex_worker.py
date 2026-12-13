import ipaddress
import json
import logging
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

from flask import Flask, Response, jsonify, request
from prometheus_client import Counter, Histogram
from prometheus_flask_exporter import PrometheusMetrics

BASE_DIR = Path(__file__).resolve().parent
WORKER_VERSION = '1.1.0'

DANGEROUS_LATEX_PATTERNS = (
    (re.compile(r'\\write\s*18(?![0-9])', re.IGNORECASE), r'\write18'),
    (re.compile(r'\\immediate\s*\\write(?![a-zA-Z])', re.IGNORECASE), r'\immediate\write'),
    (re.compile(r'\\(openin|openout|closein|closeout|newwrite|newread)(?![a-zA-Z])', re.IGNORECASE), 'TeX file I/O'),
    (re.compile(r'\\(catcode|directlua|latelua|luaexec|ShellEscape|pdfshellescape)(?![a-zA-Z])', re.IGNORECASE), 'TeX escape macro'),
    (re.compile(r'\\usepackage\s*(?:\[[^\]]*\])?\s*\{\s*shellesc\s*\}', re.IGNORECASE), 'shellesc package'),
    (re.compile(r'\\(VerbatimInput|lstinputlisting)(?![a-zA-Z])', re.IGNORECASE), 'external file include'),
    (re.compile(r'\\(input|include)\s*\{[^}]*(?:/|\\|\.\.)', re.IGNORECASE), 'path traversal include'),
)


def validate_tex_security(tex_content):
    """Reject LaTeX payloads containing shell-escape or arbitrary file I/O primitives."""
    if not isinstance(tex_content, str) or not tex_content.strip():
        return 'Thiếu nội dung LaTeX hợp lệ để biên dịch.'
    if len(tex_content) > 512_000:
        return 'Nội dung LaTeX vượt quá giới hạn kích thước cho phép (512KB).'
    for pattern, label in DANGEROUS_LATEX_PATTERNS:
        if pattern.search(tex_content):
            return f'Nội dung LaTeX chứa lệnh không được phép ({label}).'
    return None


def is_authorized_compile_request():
    """Allow /compile only with valid worker token or from internal/loopback network."""
    configured_token = os.getenv('LATEX_WORKER_TOKEN', '').strip()
    if configured_token:
        supplied = (request.headers.get('X-Worker-Token') or '').strip()
        return bool(supplied) and secrets.compare_digest(configured_token, supplied)

    if request.headers.get('CF-Connecting-IP'):
        return False

    remote = (request.remote_addr or '').strip()
    if not remote:
        return False
    try:
        ip_obj = ipaddress.ip_address(remote)
    except ValueError:
        return False
    return ip_obj.is_loopback or ip_obj.is_private


class JSONLogFormatter(logging.Formatter):
    """Format worker logs as structured JSON lines for Loki/stdout."""

    def format(self, record):
        log_entry = {
            'timestamp': datetime.now(timezone.utc).isoformat(),
            'level': record.levelname,
            'service': 'latex-worker',
            'logger': record.name,
            'line': record.lineno,
            'message': record.getMessage(),
        }
        if record.exc_info:
            log_entry['exception'] = self.formatException(record.exc_info)
        return json.dumps(log_entry, ensure_ascii=False)


def configure_worker_logging():
    """Configure stdout JSON or text logging based on LOG_FORMAT env var."""
    log_format = os.getenv('LOG_FORMAT', 'json').strip().lower()
    if log_format == 'text':
        formatter = logging.Formatter(
            '[%(asctime)s] %(levelname)s [latex-worker:%(lineno)d]: %(message)s',
            datefmt='%Y-%m-%d %H:%M:%S',
        )
    else:
        formatter = JSONLogFormatter()

    stream_handler = logging.StreamHandler(sys.stdout)
    stream_handler.setFormatter(formatter)
    stream_handler.setLevel(logging.INFO)
    logging.basicConfig(level=logging.INFO, handlers=[stream_handler], force=True)


configure_worker_logging()
app = Flask(__name__)

metrics = PrometheusMetrics(app)
metrics.info('latex_worker_info', 'GiaiTich HUST LaTeX Worker Service', version=WORKER_VERSION)

WORKER_COMPILE_TIME = Histogram(
    'giaitich_worker_pdf_compilation_seconds',
    'Thoi gian bien dich LaTeX sang PDF tai container worker',
    buckets=[0.25, 0.5, 1.0, 2.0, 3.0, 5.0, 10.0],
)
WORKER_COMPILATIONS_TOTAL = Counter(
    'giaitich_worker_pdf_compilations_total',
    'Tong so luot bien dich PDF tai container worker',
    ['status'],
)


def get_pdflatex_command():
    """Resolve the pdflatex executable from LATEX_ENGINE or system PATH."""
    configured = os.getenv('LATEX_ENGINE', 'pdflatex').strip() or 'pdflatex'
    configured_path = Path(configured).expanduser()
    if configured_path.is_file():
        return str(configured_path.resolve())
    return shutil.which(configured)


def compile_pdf_locally(tex_content, timeout_seconds=60):
    """Compile LaTeX source into PDF bytes inside an isolated temp directory."""
    security_issue = validate_tex_security(tex_content)
    if security_issue:
        app.logger.warning(f'Worker tu choi payload LaTeX khong an toan: {security_issue}')
        WORKER_COMPILATIONS_TOTAL.labels(status='blocked').inc()
        return None, security_issue, 400

    pdflatex_command = get_pdflatex_command()
    if not pdflatex_command:
        return None, 'Không tìm thấy pdflatex trong worker.', 503

    with tempfile.TemporaryDirectory() as tempdir:
        tex_file_path = os.path.join(tempdir, 'exam.tex')
        pdf_file_path = os.path.join(tempdir, 'exam.pdf')
        with open(tex_file_path, 'w', encoding='utf-8') as output_file:
            output_file.write(tex_content)

        cls_path_source = BASE_DIR / 'fami-exam.cls'
        if cls_path_source.exists():
            shutil.copy(str(cls_path_source), tempdir)

        app.logger.info('Worker bat dau bien dich PDF...')
        compile_start = time.monotonic()
        try:
            process = None
            for _ in range(2):
                process = subprocess.run(
                    [
                        pdflatex_command,
                        '-no-shell-escape',
                        '-interaction=nonstopmode',
                        '-halt-on-error',
                        'exam.tex',
                    ],
                    cwd=tempdir,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    timeout=timeout_seconds,
                )
                if process.returncode != 0:
                    break
        except subprocess.TimeoutExpired:
            app.logger.error(f'Worker bien dich PDF timeout sau {timeout_seconds}s')
            WORKER_COMPILATIONS_TOTAL.labels(status='timeout').inc()
            return None, f'Biên dịch PDF vượt quá {timeout_seconds} giây.', 504
        except OSError as exc:
            app.logger.error(f'Worker khong the goi pdflatex: {exc}')
            WORKER_COMPILATIONS_TOTAL.labels(status='error').inc()
            return None, f'Không thể gọi pdflatex: {exc}', 500

        compile_duration = time.monotonic() - compile_start
        WORKER_COMPILE_TIME.observe(compile_duration)

        if process.returncode != 0 or not os.path.exists(pdf_file_path):
            app.logger.error('Worker pdflatex bao loi, khong tao duoc PDF')
            WORKER_COMPILATIONS_TOTAL.labels(status='failed').inc()
            log_lines = (process.stdout or '').splitlines()
            error_msg = '\n'.join(log_lines[-12:]) or 'pdflatex không tạo được file PDF.'
            return None, error_msg, 422

        WORKER_COMPILATIONS_TOTAL.labels(status='success').inc()
        app.logger.info(f'Worker bien dich PDF thanh cong trong {compile_duration:.3f}s')
        with open(pdf_file_path, 'rb') as pdf_file:
            return pdf_file.read(), None, 200


@app.route('/live')
@app.route('/healthz')
def health_live():
    return jsonify({
        'status': 'alive',
        'service': 'latex-worker',
        'timestamp': datetime.now(timezone.utc).isoformat(),
        'version': WORKER_VERSION,
    }), 200


@app.route('/ready')
def health_ready():
    command = get_pdflatex_command()
    is_ready = bool(command)
    return jsonify({
        'status': 'ready' if is_ready else 'degraded',
        'ready': is_ready,
        'engine': Path(command).name if command else None,
        'timestamp': datetime.now(timezone.utc).isoformat(),
        'version': WORKER_VERSION,
    }), (200 if is_ready else 503)


@app.route('/compile', methods=['POST'])
def compile_endpoint():
    if not is_authorized_compile_request():
        app.logger.warning(f'Tu choi yeu cau /compile trai phep tu {request.remote_addr}')
        return jsonify({'error': 'Không có quyền truy cập dịch vụ biên dịch LaTeX.'}), 403

    payload = request.get_json(silent=True) or {}
    tex_content = payload.get('tex_content')
    security_issue = validate_tex_security(tex_content)
    if security_issue:
        return jsonify({'error': security_issue}), 400

    try:
        timeout_seconds = max(5, min(int(payload.get('timeout_seconds', 60)), 180))
    except (TypeError, ValueError):
        timeout_seconds = 60

    pdf_bytes, compile_error, status_code = compile_pdf_locally(tex_content, timeout_seconds)
    if compile_error:
        return jsonify({'error': compile_error}), status_code

    return Response(pdf_bytes, status=200, mimetype='application/pdf')


if __name__ == '__main__':
    app.run(
        host=os.getenv('WORKER_HOST', '127.0.0.1'),
        port=int(os.getenv('WORKER_PORT', '5001')),
        debug=os.getenv('FLASK_DEBUG', '0') == '1',
    )
