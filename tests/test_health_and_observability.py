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


def test_feature_flags_admin_api_and_permissions(app, client, seeded_course):
    """Test admin GET/POST /api/admin/feature-flags, validation, and RBAC."""
    from werkzeug.security import generate_password_hash
    from models import User, db
    from tests.conftest import csrf_headers, login_as

    with app.app_context():
        admin = User(
            username='flagadmin',
            full_name='Admin Feature Flags',
            password=generate_password_hash('AdminPass123!'),
            role='admin',
            approval_status='approved',
        )
        db.session.add(admin)
        db.session.commit()
        admin_id = admin.id

    # Non-admin (teacher) must be blocked with 403
    login_as(client, seeded_course['teacher_id'])
    denied = client.get('/api/admin/feature-flags')
    assert denied.status_code == 403

    # Admin can inspect and toggle flags dynamically
    login_as(client, admin_id)
    dashboard = client.get('/admin-dashboard')
    assert dashboard.status_code == 200
    assert 'Feature Flags' in dashboard.get_data(as_text=True)

    initial = client.get('/api/admin/feature-flags')
    assert initial.status_code == 200
    initial_data = initial.get_json()
    assert initial_data['success'] is True
    assert initial_data['flags']['pdf_export_enabled'] is True
    assert initial_data['flags']['random_exam_enabled'] is True
    assert initial_data['flags']['registration_enabled'] is True

    # Invalid flag name -> 400
    bad_flag = client.post(
        '/api/admin/feature-flags',
        json={'flag': 'unknown_flag', 'enabled': False},
        headers=csrf_headers(),
    )
    assert bad_flag.status_code == 400

    # Non-boolean value -> 400
    bad_val = client.post(
        '/api/admin/feature-flags',
        json={'flag': 'pdf_export_enabled', 'enabled': 'nope'},
        headers=csrf_headers(),
    )
    assert bad_val.status_code == 400

    # Valid toggle off -> 200 and persisted
    toggled = client.post(
        '/api/admin/feature-flags',
        json={'flag': 'pdf_export_enabled', 'enabled': False},
        headers=csrf_headers(),
    )
    assert toggled.status_code == 200
    toggled_data = toggled.get_json()
    assert toggled_data['success'] is True
    assert toggled_data['enabled'] is False
    assert toggled_data['flags']['pdf_export_enabled'] is False


def test_feature_flags_runtime_enforcement(app, client, seeded_course):
    """Test that toggling flags immediately blocks/restores routes without restart."""
    import app as app_module
    from tests.conftest import csrf_headers, login_as

    # 1. Registration flag
    assert client.get('/register').status_code == 200
    app_module.set_feature_flag('registration_enabled', False, actor='pytest')
    blocked_reg = client.get('/register')
    assert blocked_reg.status_code == 503
    app_module.set_feature_flag('registration_enabled', True, actor='pytest')
    assert client.get('/register').status_code == 200

    # 2. Random exam generation flag
    login_as(client, seeded_course['teacher_id'])
    app_module.set_feature_flag('random_exam_enabled', False, actor='pytest')
    blocked_gen = client.post(
        '/api/generate-exam',
        data={'exam_title': 'Test', 'difficulty': 'easy', 'quantity': '2'},
        headers=csrf_headers(),
    )
    assert blocked_gen.status_code == 503
    assert blocked_gen.get_json()['success'] is False

    # 3. PDF export flag (blocks PDF while keeping .tex export working)
    with app.test_request_context():
        from flask_login import login_user
        from models import User, db

        teacher = db.session.get(User, seeded_course['teacher_id'])
        login_user(teacher)
        app_module.store_current_exam_tex(r'\documentclass{article}\begin{document}Test\end{document}')

    app_module.set_feature_flag('pdf_export_enabled', False, actor='pytest')
    blocked_pdf_api = client.post('/api/export/current/pdf', headers=csrf_headers())
    assert blocked_pdf_api.status_code == 503
    assert blocked_pdf_api.get_json()['success'] is False

    blocked_pdf_dl = client.get('/download/pdf', follow_redirects=False)
    assert blocked_pdf_dl.status_code == 302

    tex_still_works = client.post('/api/export/current/tex', headers=csrf_headers())
    assert tex_still_works.status_code == 200
    assert tex_still_works.get_json()['success'] is True


def test_feature_flags_redis_persistence(app, monkeypatch):
    """Test that dynamic feature flags store and read state from Redis hash."""
    import app as app_module

    fake_hashes = {}

    class FakeRedisHash:
        def ping(self):
            return True

        def hset(self, key, field, value):
            fake_hashes.setdefault(key, {})[field] = value

        def hgetall(self, key):
            return dict(fake_hashes.get(key, {}))

    monkeypatch.setattr(app_module, 'get_redis_client', lambda: FakeRedisHash())

    assert app_module.get_feature_flag_storage_mode() == 'redis'
    assert app_module.is_feature_enabled('pdf_export_enabled') is True

    app_module.set_feature_flag('pdf_export_enabled', False, actor='admin')
    assert fake_hashes[app_module.FEATURE_FLAG_REDIS_KEY]['pdf_export_enabled'] == '0'
    assert app_module.is_feature_enabled('pdf_export_enabled') is False

    app_module.set_feature_flag('pdf_export_enabled', True, actor='admin')
    assert fake_hashes[app_module.FEATURE_FLAG_REDIS_KEY]['pdf_export_enabled'] == '1'
    assert app_module.is_feature_enabled('pdf_export_enabled') is True


def test_simulate_metrics_collector_and_cli():
    """Test upgraded simulate.py v2 MetricsCollector, percentiles, and CLI parser."""
    import simulate

    assert simulate.percentile([10.0, 20.0, 30.0, 40.0, 50.0], 50) == 30.0
    assert simulate.percentile([10.0, 20.0, 30.0, 40.0, 50.0], 95) == 48.0

    collector = simulate.MetricsCollector()
    collector.record('web_public', '/', 200, 12.5, True)
    collector.record('web_public', '/login', 200, 25.0, True)
    collector.record('error_404', '/missing', 404, 8.0, True)
    collector.record('sympy_easy', '/api/generate-exam', 503, 40.0, False)

    summary = collector.summarize(elapsed_seconds=2.0)
    assert summary['total_requests'] == 4
    assert summary['ok_requests'] == 3
    assert summary['success_rate_pct'] == 75.0
    assert summary['throughput_rps'] == 2.0
    assert summary['status_codes'] == {'200': 2, '404': 1, '503': 1}
    assert 'web_public' in summary['by_category']
    assert summary['by_category']['web_public']['count'] == 2

    parser = simulate.build_arg_parser()
    args = parser.parse_args(['--azure', '--mode', 'load', '--workers', '6', '--duration', '45'])
    assert args.azure is True
    assert args.mode == 'load'
    assert args.workers == 6
    assert args.duration == 45




