import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'monitoring_bot'))

import telegram_bot as bot_module


def test_bot_commands_menu_separation():
    user_cmds = [item['command'] for item in bot_module.USER_BOT_COMMANDS]
    admin_cmds = [item['command'] for item in bot_module.ADMIN_BOT_COMMANDS]

    for cmd in ('status', 'trend', 'alert', 'metrics', 'health', 'logs', 'links', 'help'):
        assert cmd in user_cmds
        assert cmd in admin_cmds

    for admin_only in ('report', 'quiet', 'users', 'allow', 'revoke'):
        assert admin_only not in user_cmds
        assert admin_only in admin_cmds


def test_quiet_hours_logic_handles_overnight_and_daytime():
    assert bot_module.is_in_quiet_hours(23, 23, 7) is True
    assert bot_module.is_in_quiet_hours(2, 23, 7) is True
    assert bot_module.is_in_quiet_hours(6, 23, 7) is True
    assert bot_module.is_in_quiet_hours(7, 23, 7) is False
    assert bot_module.is_in_quiet_hours(15, 23, 7) is False

    assert bot_module.is_in_quiet_hours(12, 12, 14) is True
    assert bot_module.is_in_quiet_hours(13, 12, 14) is True
    assert bot_module.is_in_quiet_hours(14, 12, 14) is False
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


def test_private_menu_scope_and_rbac_allow_revoke(tmp_path):
    calls = []
    state_file = tmp_path / 'state.json'
    bot = bot_module.TelegramChatOpsBot('dummy-token', {8592813873}, state_path=state_file)
    bot.api_call = lambda method, payload=None, timeout=15: calls.append((method, payload)) or {'ok': True}

    # Startup clears default/all_private/all_group menus and scopes admin menu
    bot.register_private_menus()
    deleted_scopes = [p['scope']['type'] for m, p in calls if m == 'deleteMyCommands']
    assert 'default' in deleted_scopes
    assert 'all_private_chats' in deleted_scopes
    set_calls = [(p['scope'], len(p['commands'])) for m, p in calls if m == 'setMyCommands']
    assert ({'type': 'chat', 'chat_id': 8592813873}, len(bot_module.ADMIN_BOT_COMMANDS)) in set_calls

    # Stranger triggers intrusion alert to admin with 1-tap approve/deny buttons
    calls.clear()
    bot.handle_unauthorized_message({
        'chat': {'id': 777777},
        'from': {'first_name': 'Nguyen', 'last_name': 'Khach', 'username': 'khach_test'},
        'text': '/status',
    })
    assert bot.is_authorized(777777) is False
    sent_to_admin = [p for m, p in calls if m == 'sendMessage' and p['chat_id'] == 8592813873]
    assert len(sent_to_admin) == 1
    assert '777777' in sent_to_admin[0]['text']
    assert 'cb:allow:777777' in str(sent_to_admin[0]['reply_markup'])

    # Admin taps [Cấp phép ngay] -> grants access + assigns USER_BOT_COMMANDS menu
    calls.clear()
    bot.dispatch_callback({
        'id': 'cb-approve',
        'data': 'cb:allow:777777',
        'message': {'chat': {'id': 8592813873}, 'message_id': 99},
    })
    assert bot.is_authorized(777777) is True
    assert bot.is_admin(777777) is False
    assert '777777' in bot_module.load_state(state_file)['allowed_users']
    user_menu_calls = [p for m, p in calls if m == 'setMyCommands' and p['scope']['chat_id'] == 777777]
    assert len(user_menu_calls) == 1
    assert len(user_menu_calls[0]['commands']) == len(bot_module.USER_BOT_COMMANDS)

    # Guest cannot execute admin commands (/report or /revoke)
    calls.clear()
    bot.dispatch_command(777777, '/report off')
    denied = [p['text'] for m, p in calls if m == 'sendMessage' and p['chat_id'] == 777777]
    assert any('chỉ dành cho' in t for t in denied)

    # Admin revokes guest -> removes access & deletes guest's menu
    calls.clear()
    bot.dispatch_command(8592813873, '/revoke 777777')
    assert bot.is_authorized(777777) is False
    assert any(m == 'deleteMyCommands' and p['scope']['chat_id'] == 777777 for m, p in calls)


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

    admin_kb = bot_module.build_main_keyboard(state, is_admin=True)
    guest_kb = bot_module.build_main_keyboard(state, is_admin=False)
    assert 'cb:trend' in str(admin_kb)
    assert 'cb:toggle_report' in str(admin_kb)
    assert 'cb:toggle_report' not in str(guest_kb)


def test_format_trend_message_computes_delta_and_forecast():
    snap = {
        'req_24h': 1200,
        'req_prev_24h': 1000,
        'err5xx_24h': 0,
        'exams_24h': 35,
        'pdfs_24h': 18,
        'cpu_avg_24h': 12.5,
        'cpu_max_24h': 58.2,
        'ram_avg_24h': 54.0,
        'ram_max_24h': 69.5,
        'disk_pred_7d': 15 * (1024 ** 3),
    }
    msg = bot_module.format_trend_message(snap)
    assert 'TỔNG HỢP 24 GIỜ & XU HƯỚNG' in msg
    assert '+20.0%' in msg
    assert '100.00%' in msg
    assert '15.0 GB' in msg
