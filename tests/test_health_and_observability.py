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

