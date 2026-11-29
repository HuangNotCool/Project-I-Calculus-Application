import json
import logging
import pytest
from app import JSONLogFormatter


def test_liveness_probe(client):
    """Test that /live probe returns 200 and alive status."""
    response = client.get('/live')
    assert response.status_code == 200
    data = response.get_json()
    assert data is not None
    assert data.get('status') == 'alive'
    assert 'timestamp' in data
    assert 'version' in data


def test_healthz_alias(client):
    """Test that /healthz alias works identical to /live."""
    response = client.get('/healthz')
    assert response.status_code == 200
    data = response.get_json()
    assert data.get('status') == 'alive'


def test_readiness_probe(client):
    """Test that /ready probe checks DB and LaTeX runtime."""
    response = client.get('/ready')
    assert response.status_code == 200
    data = response.get_json()
    assert data is not None
    assert data.get('status') == 'ready'
    checks = data.get('checks', {})
    assert checks.get('database') is True
    assert 'latex' in checks


def test_metrics_endpoint(client):
    """Test that /metrics exposes Prometheus metrics."""
    response = client.get('/metrics')
    assert response.status_code == 200
    text = response.get_data(as_text=True)
    assert 'giaitich_' in text or 'python_gc_' in text


def test_json_log_formatter():
    """Test that JSONLogFormatter creates valid JSON with required 12-factor keys."""
    formatter = JSONLogFormatter()
    record = logging.LogRecord(
        name="test_logger",
        level=logging.INFO,
        pathname="app.py",
        lineno=42,
        msg="Sample test message",
        args=(),
        exc_info=None
    )
    formatted = formatter.format(record)
    parsed = json.loads(formatted)
    assert parsed.get("level") == "INFO"
    assert parsed.get("logger") == "test_logger"
    assert parsed.get("line") == 42
    assert parsed.get("message") == "Sample test message"
    assert "timestamp" in parsed


def test_alerts_webhook(client):
    """Test that /api/alerts/webhook accepts Alertmanager payload."""
    payload = {
        'status': 'firing',
        'alerts': [
            {
                'status': 'firing',
                'labels': {
                    'alertname': 'InstanceDown',
                    'severity': 'critical'
                },
                'annotations': {
                    'summary': 'Test Instance Down Alert'
                }
            }
        ]
    }
    response = client.post('/api/alerts/webhook', json=payload)
    assert response.status_code == 200
    data = response.get_json()
    assert data.get('success') is True
    assert data.get('received') == 1


def test_latex_worker_endpoints_and_compile(monkeypatch):
    """Test standalone decoupled latex_worker health and compile endpoints."""
    import latex_worker

    worker_client = latex_worker.app.test_client()

    live = worker_client.get('/live')
    assert live.status_code == 200
    assert live.get_json()['service'] == 'latex-worker'

    monkeypatch.setattr(latex_worker, 'get_pdflatex_command', lambda: '/usr/bin/pdflatex')
    ready = worker_client.get('/ready')
    assert ready.status_code == 200
    assert ready.get_json()['ready'] is True

    monkeypatch.setattr(
        latex_worker,
        'compile_pdf_locally',
        lambda tex, timeout_seconds=60: (b'%PDF-1.4 mock', None, 200),
    )
    compiled = worker_client.post('/compile', json={'tex_content': r'\documentclass{fami-exam}\begin{document}Hi\end{document}'})
    assert compiled.status_code == 200
    assert compiled.data == b'%PDF-1.4 mock'


def test_remote_latex_worker_delegation(app, monkeypatch):
    """Test that compile_tex_pdf_bytes delegates to LATEX_WORKER_URL when set."""
    import app as app_module

    class FakeResp:
        status_code = 200
        content = b'%PDF-remote'

    called = {}

    def fake_post(url, json=None, timeout=None):
        called['url'] = url
        called['json'] = json
        return FakeResp()

    monkeypatch.setenv('LATEX_WORKER_URL', 'http://latex-worker:5001')
    monkeypatch.setattr(app_module.http_requests, 'post', fake_post)

    pdf_bytes, err = app_module.compile_tex_pdf_bytes('test tex', timeout_seconds=30)
    assert err is None
    assert pdf_bytes == b'%PDF-remote'
    assert called['url'] == 'http://latex-worker:5001/compile'


def test_redis_stateless_exam_cache(app, seeded_course, monkeypatch):
    """Test that exam tex and draft use Redis when REDIS_URL is enabled."""
    import app as app_module
    from tests.conftest import login_as

    fake_store = {}

    class FakeRedis:
        def setex(self, key, ttl, value):
            fake_store[key] = value

        def get(self, key):
            return fake_store.get(key)

    monkeypatch.setattr(app_module, 'get_redis_client', lambda: FakeRedis())

    with app.test_request_context():
        from flask_login import login_user
        from models import User, db

        teacher = db.session.get(User, seeded_course['teacher_id'])
        login_user(teacher)
        app_module.store_current_exam_tex('REMOTE_TEX_DATA')
        app_module.store_random_exam_draft({'title': 'Stateless Draft'})

        assert app_module.load_current_exam_tex() == 'REMOTE_TEX_DATA'
        assert app_module.load_random_exam_draft() == {'title': 'Stateless Draft'}
        assert f'giaitich:user:{teacher.id}:current_tex' in fake_store
        assert f'giaitich:user:{teacher.id}:random_draft' in fake_store


