import pytest
import sympy as sp

import app as app_module
import latex_worker


def test_security_headers_are_attached_on_responses(client):
    """Ensure hardened HTTP security headers are returned on public pages."""
    response = client.get('/', headers={'X-Forwarded-Proto': 'https'})
    assert response.status_code == 200
    assert response.headers.get('X-Content-Type-Options') == 'nosniff'
    assert response.headers.get('X-Frame-Options') == 'SAMEORIGIN'
    assert response.headers.get('Referrer-Policy') == 'strict-origin-when-cross-origin'
    assert 'camera=()' in (response.headers.get('Permissions-Policy') or '')
    assert response.headers.get('Cross-Origin-Opener-Policy') == 'same-origin'
    csp = response.headers.get('Content-Security-Policy') or ''
    assert "default-src 'self'" in csp
    assert "object-src 'none'" in csp
    assert "frame-ancestors 'self'" in csp
    hsts = response.headers.get('Strict-Transport-Security') or ''
    assert 'max-age=31536000' in hsts
    assert 'includeSubDomains' not in hsts


def test_safe_eval_math_expr_allows_calculus_and_blocks_rce():
    """Verify AST math evaluator supports SymPy expressions while blocking sandbox escapes."""
    env = {
        'sp': sp,
        'sin': sp.sin,
        'limit': sp.limit,
        'diff': sp.diff,
        'x': sp.Symbol('x'),
        'abs': abs,
    }
    assert app_module.safe_eval_math_expr('limit(sin(2*x)/x, x, 0)', env) == 2
    assert app_module.safe_eval_math_expr('diff(x**3 + 2*x, x)', env) == 3 * sp.Symbol('x') ** 2 + 2
    assert app_module.safe_eval_math_expr('sp.sin(0) + abs(-3)', env) == 3

    malicious_payloads = [
        "().__class__.__base__.__subclasses__()",
        "__import__('os').system('id')",
        "(lambda: 1)()",
        "open('/etc/passwd').read()",
        "2 ** 1000000",
    ]
    for payload in malicious_payloads:
        with pytest.raises(ValueError):
            app_module.safe_eval_math_expr(payload, env)


def test_safe_parse_sympy_expr_blocks_code_execution():
    """Ensure custom exam expression parser rejects Python code injection."""
    expr = app_module.safe_parse_sympy_expr('sin(2*x) / x')
    assert sp.limit(expr, sp.Symbol('x'), 0) == 2

    with pytest.raises(ValueError):
        app_module.safe_parse_sympy_expr("__import__('os').system('whoami')")


def test_latex_security_guard_blocks_dangerous_macros():
    """Ensure shell-escape and host file I/O TeX directives are blocked in both app and worker."""
    safe_tex = r'\documentclass{fami-exam}\begin{document}\lim_{x \to 0}\frac{\sin x}{x} = 1\end{document}'
    assert app_module.validate_tex_security(safe_tex) is None
    assert latex_worker.validate_tex_security(safe_tex) is None

    dangerous_payloads = [
        r'\immediate\write18{id}',
        r'\openin1=/etc/passwd',
        r'\input{/etc/passwd}',
        r'\usepackage{shellesc}',
        r'\directlua{os.execute("id")}',
        r'\VerbatimInput{/etc/hosts}',
    ]
    for payload in dangerous_payloads:
        assert app_module.validate_tex_security(payload) is not None
        assert latex_worker.validate_tex_security(payload) is not None

        pdf_bytes, err = app_module.compile_tex_pdf_bytes(payload)
        assert pdf_bytes is None
        assert err is not None


def test_metrics_and_alerts_webhook_block_public_cloudflare_requests(client, monkeypatch):
    """Ensure /metrics and /api/alerts/webhook reject public Cloudflare traffic while allowing internal."""
    # Public Cloudflare request to /metrics -> 403
    blocked_metrics = client.get('/metrics', headers={'CF-Connecting-IP': '1.2.3.4'})
    assert blocked_metrics.status_code == 403

    # Valid Bearer token allows /metrics even with external header
    monkeypatch.setenv('METRICS_TOKEN', 'secret-metrics-token')
    allowed_metrics = client.get(
        '/metrics',
        headers={
            'CF-Connecting-IP': '1.2.3.4',
            'Authorization': 'Bearer secret-metrics-token',
        },
    )
    assert allowed_metrics.status_code == 200

    # Public Cloudflare request to /api/alerts/webhook -> 403
    blocked_alert = client.post(
        '/api/alerts/webhook',
        json={'status': 'firing', 'alerts': []},
        headers={'CF-Connecting-IP': '1.2.3.4'},
    )
    assert blocked_alert.status_code == 403

    # With ALERT_WEBHOOK_TOKEN set, missing/wrong token -> 403, valid token -> 200
    monkeypatch.setenv('ALERT_WEBHOOK_TOKEN', 'secret-alert-token')
    wrong_alert = client.post(
        '/api/alerts/webhook',
        json={'status': 'firing', 'alerts': []},
        headers={'X-Alert-Token': 'wrong'},
    )
    assert wrong_alert.status_code == 403

    ok_alert = client.post(
        '/api/alerts/webhook',
        json={'status': 'firing', 'alerts': []},
        headers={'X-Alert-Token': 'secret-alert-token'},
    )
    assert ok_alert.status_code == 200


def test_latex_worker_compile_blocks_external_or_unauthenticated_requests(monkeypatch):
    """Ensure latex-worker /compile rejects external requests and honors LATEX_WORKER_TOKEN."""
    worker_client = latex_worker.app.test_client()

    # Cloudflare / external header without token -> 403
    blocked = worker_client.post(
        '/compile',
        json={'tex_content': r'\documentclass{article}\begin{document}Hi\end{document}'},
        headers={'CF-Connecting-IP': '8.8.8.8'},
    )
    assert blocked.status_code == 403

    # When LATEX_WORKER_TOKEN is configured, missing token -> 403, valid token -> 200
    monkeypatch.setenv('LATEX_WORKER_TOKEN', 'internal-secret-xyz')
    monkeypatch.setattr(
        latex_worker,
        'compile_pdf_locally',
        lambda tex, timeout_seconds=60: (b'%PDF-1.4 ok', None, 200),
    )
    no_tok = worker_client.post(
        '/compile',
        json={'tex_content': r'\documentclass{article}\begin{document}Hi\end{document}'},
    )
    assert no_tok.status_code == 403

    with_tok = worker_client.post(
        '/compile',
        json={'tex_content': r'\documentclass{article}\begin{document}Hi\end{document}'},
        headers={'X-Worker-Token': 'internal-secret-xyz'},
    )
    assert with_tok.status_code == 200
    assert with_tok.data == b'%PDF-1.4 ok'


def test_get_client_ip_prefers_cloudflare_header(app):
    """Ensure rate limiter client IP resolves CF-Connecting-IP behind Cloudflare."""
    with app.test_request_context('/', headers={'CF-Connecting-IP': '203.0.113.42'}):
        assert app_module.get_client_ip() == '203.0.113.42'


def test_redis_rate_limit_enforces_429_on_login(client, monkeypatch):
    """Regression test: Redis rate limiter must propagate HTTP 429 instead of catching TooManyRequests."""
    from tests.conftest import csrf_headers

    store = {}

    class FakePipe:
        def __init__(self):
            self.ops = []

        def zremrangebyscore(self, key, min_s, max_s):
            self.ops.append(('zrem', key, min_s, max_s))
            return self

        def zcard(self, key):
            self.ops.append(('zcard', key))
            return self

        def zadd(self, key, mapping):
            self.ops.append(('zadd', key, mapping))
            return self

        def expire(self, key, ttl):
            self.ops.append(('expire', key, ttl))
            return self

        def execute(self):
            out = []
            for op in self.ops:
                if op[0] == 'zrem':
                    bucket = store.get(op[1], {})
                    store[op[1]] = {m: s for m, s in bucket.items() if s > op[3]}
                    out.append(0)
                elif op[0] == 'zcard':
                    out.append(len(store.get(op[1], {})))
                elif op[0] == 'zadd':
                    store.setdefault(op[1], {}).update(op[2])
                    out.append(len(op[2]))
                elif op[0] == 'expire':
                    out.append(True)
            return out

    class FakeRedis:
        def pipeline(self):
            return FakePipe()

        def zrange(self, key, start, end, withscores=False):
            items = sorted(store.get(key, {}).items(), key=lambda kv: kv[1])
            return items[start:end + 1] if withscores else [k for k, _ in items[start:end + 1]]

    monkeypatch.setattr(app_module, 'get_redis_client', lambda: FakeRedis())

    with client.session_transaction() as sess:
        sess['_csrf_token'] = 'pytest-csrf-token'

    statuses = []
    for _ in range(6):
        resp = client.post(
            '/login',
            data={'username': 'redis_rl_test', 'password': 'wrong', '_csrf_token': 'pytest-csrf-token'},
            headers=csrf_headers(),
        )
        statuses.append(resp.status_code)

    assert statuses[:5] == [302, 302, 302, 302, 302]
    assert statuses[5] == 429
