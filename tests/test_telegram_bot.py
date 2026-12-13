import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'monitoring_bot'))

import telegram_bot as bot_module


def test_bot_commands_menu_definition():
    commands = [item['command'] for item in bot_module.BOT_COMMANDS]
    for expected in ('status', 'alert', 'metrics', 'health', 'logs', 'report', 'quiet', 'links', 'help'):
        assert expected in commands


def test_quiet_hours_logic_handles_overnight_and_daytime():
    # Overnight 23:00 -> 07:00
    assert bot_module.is_in_quiet_hours(23, 23, 7) is True
    assert bot_module.is_in_quiet_hours(2, 23, 7) is True
    assert bot_module.is_in_quiet_hours(6, 23, 7) is True
    assert bot_module.is_in_quiet_hours(7, 23, 7) is False
    assert bot_module.is_in_quiet_hours(15, 23, 7) is False

    # Daytime 12:00 -> 14:00
    assert bot_module.is_in_quiet_hours(12, 12, 14) is True
    assert bot_module.is_in_quiet_hours(13, 12, 14) is True
    assert bot_module.is_in_quiet_hours(14, 12, 14) is False

    # Disabled
    assert bot_module.is_in_quiet_hours(2, None, None) is False


def test_report_and_quiet_command_persistence(tmp_path):
    state_file = tmp_path / 'bot_state.json'
    state = bot_module.load_state(state_file)
    assert state['report_interval_minutes'] == 30

    reply_15 = bot_module.handle_report_command('15', state, state_file)
    assert '15 phút' in reply_15
    assert bot_module.load_state(state_file)['report_interval_minutes'] == 15

    reply_off = bot_module.handle_report_command('off', state, state_file)
    assert 'tắt' in reply_off
    assert bot_module.load_state(state_file)['report_interval_minutes'] == 0

    reply_bad = bot_module.handle_report_command('2', state, state_file)
    assert 'chưa đúng' in reply_bad

    quiet_on = bot_module.handle_quiet_command('23-07', state, state_file)
    assert '23:00' in quiet_on
    loaded = bot_module.load_state(state_file)
    assert loaded['quiet_start'] == 23
    assert loaded['quiet_end'] == 7

    quiet_off = bot_module.handle_quiet_command('off', state, state_file)
    assert 'tắt' in quiet_off
    assert bot_module.load_state(state_file)['quiet_start'] is None


def test_format_status_message_and_inline_keyboard():
    snap = {
        'web_up': 1,
        'worker_up': 1,
        'node_up': 1,
        'firing_alerts': 0,
        'cpu_pct': 18.4,
        'ram_pct': 61.2,
        'disk_pct': 42.5,
        'load1': 0.25,
        'uptime_s': 500000,
        'rps': 1.25,
        'slo_pct': 100.0,
        'p95_s': 0.085,
    }
    state = {'report_interval_minutes': 30, 'quiet_start': 23, 'quiet_end': 7}
    msg = bot_module.format_status_message(snap, state, is_scheduled=True)
    assert 'BÁO CÁO ĐỊNH KỲ' in msg
    assert 'HỆ THỐNG ỔN ĐỊNH' in msg
    assert '18.4%' in msg
    assert '85ms' in msg
    assert 'mỗi 30 phút' in msg

    kb = bot_module.build_main_keyboard(state)
    callbacks = [btn['callback_data'] for row in kb['inline_keyboard'] for btn in row]
    assert 'cb:status' in callbacks
    assert 'cb:alert' in callbacks
    assert 'cb:toggle_report' in callbacks


def test_bot_rejects_unauthorized_callback(tmp_path):
    called = []
    bot = bot_module.TelegramChatOpsBot('dummy-token', {8592813873}, state_path=tmp_path / 's.json')
    bot.api_call = lambda method, payload=None, timeout=15: called.append(method) or {'ok': True}

    bot.dispatch_callback({
        'id': 'cb1',
        'data': 'cb:status',
        'message': {'chat': {'id': 9999999}, 'message_id': 1},
    })
    assert called == []
