import json
import pytest

import simulate


def test_scenario_result_pass_fail_and_matrix(capsys):
    r_ok = simulate.ScenarioResult('smoke-verify', 'Post-Deployment Smoke Test')
    r_ok.add_check('live', True, 'HTTP 200')
    r_ok.add_check('ready', True, 'HTTP 200')
    r_ok.finish({'headline': 'live=200, ready=200'})
    assert r_ok.passed is True
    data_ok = r_ok.to_dict()
    assert data_ok['status'] == 'PASS'
    assert data_ok['checks_passed'] == 2
    assert data_ok['checks_total'] == 2

    r_fail = simulate.ScenarioResult('security-probe', 'DAST')
    r_fail.add_check('headers', True, 'OK')
    r_fail.add_check('rate-limit', False, 'No 429')
    r_fail.finish()
    assert r_fail.passed is False
    assert r_fail.to_dict()['status'] == 'FAIL'

    simulate.print_scenario_matrix([r_ok, r_fail], 'https://huangcalculus.me')
    out = capsys.readouterr().out
    assert '[PASS]' in out
    assert '[FAIL]' in out
    assert '1/2' in out


def test_cli_scenario_arguments():
    parser = simulate.build_arg_parser()
    args = parser.parse_args([
        '--azure',
        '--scenario', 'all-scenarios',
        '--workers', '6',
        '--duration', '20',
        '--stage-duration', '8',
        '--student-user', 'sv_test',
    ])
    assert args.azure is True
    assert args.scenario == 'all-scenarios'
    assert args.workers == 6
    assert args.duration == 20
    assert args.stage_duration == 8
    assert args.student_user == 'sv_test'


def test_smoke_verify_https_pass_and_missing_header_fail():
    trigger = simulate.RealAppTrigger(base_url='https://huangcalculus.me')
    full_headers = {h: 'ok' for h in simulate.REQUIRED_SECURITY_HEADERS}
    full_headers['strict-transport-security'] = 'max-age=31536000'

    def fake_request(path, method='GET', data=None, headers=None, category='http', expect_statuses=(200,)):
        trigger.last_response_headers = dict(full_headers)
        if path == '/':
            return 200, '<html>ok</html>', 'https://huangcalculus.me/', 12.0
        if path == '/live':
            return 200, json.dumps({'status': 'alive'}), 'https://huangcalculus.me/live', 5.0
        if path == '/ready':
            return 200, json.dumps({'status': 'ready', 'checks': {'database': True, 'redis': True, 'latex': True}}), 'https://huangcalculus.me/ready', 8.0
        if path == '/metrics':
            return 403, 'forbidden', 'https://huangcalculus.me/metrics', 4.0
        return 404, '', path, 4.0

    trigger._request = fake_request
    res = trigger.scenario_smoke_verify()
    assert res.passed is True
    assert res.to_dict()['checks_passed'] == 5

    # Missing HSTS must fail on HTTPS
    del full_headers['strict-transport-security']
    res_fail = trigger.scenario_smoke_verify()
    assert res_fail.passed is False
    assert 'strict-transport-security' in res_fail.metrics['missing_headers']


def test_run_scenario_dispatch_and_invalid_name(monkeypatch):
    trigger = simulate.RealAppTrigger(base_url='http://127.0.0.1:5000')
    called = []

    def _stub(name):
        def _fn(*args, **kwargs):
            called.append(name)
            r = simulate.ScenarioResult(name, name)
            r.add_check('ok', True, 'stub')
            return r.finish()
        return _fn

    monkeypatch.setattr(trigger, 'scenario_smoke_verify', _stub('smoke-verify'))
    monkeypatch.setattr(trigger, 'scenario_e2e_classroom', _stub('e2e-classroom'))
    monkeypatch.setattr(trigger, 'scenario_exam_rush', _stub('exam-rush'))
    monkeypatch.setattr(trigger, 'scenario_ramp_up', _stub('ramp-up'))
    monkeypatch.setattr(trigger, 'scenario_maintenance_flags', _stub('maintenance-flags'))
    monkeypatch.setattr(trigger, 'scenario_security_probe', _stub('security-probe'))

    results = trigger.run_scenario('all-scenarios')
    assert len(results) == 6
    assert called == [
        'smoke-verify',
        'e2e-classroom',
        'exam-rush',
        'ramp-up',
        'maintenance-flags',
        'security-probe',
    ]

    with pytest.raises(ValueError):
        trigger.run_scenario('nonexistent-scenario')
