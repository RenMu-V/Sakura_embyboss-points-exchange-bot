"""UI 交互、订单确认回调、HTML 转义与命令 scope 的离线测试。

全部使用合成配置、临时 DATA_DIR 与 mock，不读取真实配置或数据。
"""
import asyncio
import configparser
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

from telegram import (
    BotCommandScopeChat, BotCommandScopeDefault, MessageEntity, Update,
)
from telegram.ext import Application, ConversationHandler

# 导入业务模块前隔离默认数据库，不触碰部署数据。
_data = tempfile.TemporaryDirectory()
os.environ['DATA_DIR'] = _data.name

_TEST_CONFIG = '''
[telegram]
token = TEST_TOKEN
[api_sutang]
base_url = https://sutang.invalid
api_token = TEST_SUTANG_TOKEN
definite_failure_codes =
not_bound_codes = 404
[api_mitang]
base_url = https://mitang.invalid
api_token = TEST_MITANG_TOKEN
definite_failure_codes =
not_bound_codes =
[settings]
exchange_rate = 10
[admin]
user_ids = 456
[notification]
group_ids =
'''


def _read_test_config(self, filenames, encoding=None):
    self.read_string(_TEST_CONFIG)
    return list(filenames) if isinstance(filenames, (list, tuple)) else [filenames]


_config_read_patch = patch.object(configparser.ConfigParser, 'read', _read_test_config)
_config_read_patch.start()

from credit_api import CreditQueryResult, CreditQueryStatus
import db_simple
from history import ExchangeHistory
import main

_config_read_patch.stop()

TG_ID = 789


def tearDownModule():
    global_history = db_simple.history_db
    if global_history is not None:
        try:
            global_history._conn.close()
        except Exception:
            pass
    _data.cleanup()


def _ok(credit):
    return CreditQueryResult(CreditQueryStatus.OK, credit=credit)


def _make_callback_update(data, tg_id=TG_ID):
    update = MagicMock(spec=Update)
    # spec mock 的自动属性都是真值，必须显式置空，否则会被当作频道消息忽略。
    update.channel_post = None
    update.edited_channel_post = None
    update.callback_query = MagicMock()
    update.callback_query.data = data
    update.callback_query.answer = AsyncMock()
    update.callback_query.edit_message_text = AsyncMock()
    update.message = None
    update.effective_message = MagicMock()
    update.effective_message.text = None
    update.effective_user = MagicMock()
    update.effective_user.id = tg_id
    update.effective_user.mention_html.return_value = f'<a href="tg://user?id={tg_id}">用户</a>'
    update.effective_chat = MagicMock()
    update.effective_chat.id = tg_id
    return update


def _make_text_update(text, tg_id=TG_ID):
    update = MagicMock(spec=Update)
    update.channel_post = None
    update.edited_channel_post = None
    update.callback_query = None
    update.message = MagicMock()
    update.message.text = text
    update.message.entities = []
    update.message.reply_html = AsyncMock()
    update.message.reply_text = AsyncMock()
    update.effective_message = update.message
    update.effective_user = MagicMock()
    update.effective_user.id = tg_id
    update.effective_user.mention_html.return_value = f'<a href="tg://user?id={tg_id}">用户</a>'
    update.effective_chat = MagicMock()
    update.effective_chat.id = tg_id
    return update


def _make_context():
    context = MagicMock()
    context.bot.send_message = AsyncMock()
    context.bot.get_chat = AsyncMock()
    return context


def _callbacks(markup):
    return [button.callback_data for row in markup.inline_keyboard for button in row]


class MainMenuTests(unittest.TestCase):
    def test_main_menu_is_compact_2x2_with_unchanged_callbacks(self):
        markup = main.main_menu_markup()
        self.assertEqual([len(row) for row in markup.inline_keyboard], [2, 2])
        self.assertEqual(
            _callbacks(markup), ['query', 'show_exchange', 'history', 'help'],
        )

    def test_main_menu_is_short_friendly_and_points_to_buttons(self):
        user = MagicMock()
        user.mention_html.return_value = '<a href="tg://user?id=789">测试老哥</a>'
        text = main.main_menu_text(user)
        self.assertIn('老哥好', text)
        self.assertIn('酥糖服(酥值) → 🍯 蜜糖服(蜜糖值)', text)
        self.assertIn('比例给你摆这儿了', text)
        self.assertIn('点按钮开始', text)
        self.assertIn('<a href="tg://user?id=789">测试老哥</a>', text)
        for command in ('/query', '/exchange', '/history', '/help'):
            self.assertNotIn(command, text)


class NavigationMarkupTests(unittest.TestCase):
    def test_query_history_and_result_navigation_are_compact_2x2(self):
        cases = (
            (main.query_result_markup(), ['show_exchange', 'history', 'query', 'back_to_main']),
            (main.history_result_markup(), ['show_exchange', 'query', 'history', 'back_to_main']),
            (main.exchange_result_markup(), ['show_exchange', 'query', 'history', 'back_to_main']),
        )
        for markup, expected_callbacks in cases:
            with self.subTest(callbacks=expected_callbacks):
                self.assertEqual([len(row) for row in markup.inline_keyboard], [2, 2])
                self.assertEqual(_callbacks(markup), expected_callbacks)
                self.assertEqual(markup.inline_keyboard[-1][-1].text, '🔙 返回主菜单')

    def test_back_to_exchange_and_main_share_one_row(self):
        markup = main.back_to_exchange_markup()
        self.assertEqual([len(row) for row in markup.inline_keyboard], [2])
        self.assertEqual(_callbacks(markup), ['show_exchange', 'back_to_main'])


class QueryMessageTests(unittest.TestCase):
    def test_both_ok_shows_balances_and_exchangeable(self):
        text = main.query_message(_ok(1000), _ok(50))
        self.assertIn('酥值: <code>1000</code>', text)
        self.assertIn('蜜糖值: <code>50</code>', text)
        self.assertIn('预计可兑换', text)
        self.assertIn(f'<code>{1000 // main.EXCHANGE_RATE}</code>', text)

    def test_not_bound_is_not_an_error(self):
        text = main.query_message(
            CreditQueryResult(CreditQueryStatus.NOT_BOUND),
            CreditQueryResult(CreditQueryStatus.NOT_BOUND),
        )
        self.assertIn('尚未注册或绑定', text)
        self.assertNotIn('预计可兑换', text)
        self.assertNotIn('数据异常', text)
        self.assertNotIn('暂时不可用', text)

    def test_unavailable_is_not_misreported_as_not_bound(self):
        text = main.query_message(
            CreditQueryResult(CreditQueryStatus.UNAVAILABLE, reason='HTTP 503'), _ok(50),
        )
        self.assertIn('暂时不可用', text)
        self.assertIn('请稍后', text)
        self.assertNotIn('未绑定', text)
        self.assertNotIn('预计可兑换', text)
        self.assertIn('蜜糖值: <code>50</code>', text)

    def test_invalid_is_not_misreported_as_not_bound(self):
        text = main.query_message(
            _ok(1000), CreditQueryResult(CreditQueryStatus.INVALID, reason='响应结构异常'),
        )
        self.assertIn('数据异常', text)
        self.assertIn('联系管理员', text)
        self.assertNotIn('未绑定', text)
        self.assertNotIn('预计可兑换', text)

    def test_abnormal_result_type_treated_as_invalid(self):
        text = main.query_message(None, _ok(50))
        self.assertIn('数据异常', text)
        self.assertNotIn('未绑定', text)
        self.assertNotIn('预计可兑换', text)

    def test_upstream_reason_is_not_leaked_to_users(self):
        text = main.query_message(
            CreditQueryResult(CreditQueryStatus.INVALID, reason='<b>&bad'),
            CreditQueryResult(CreditQueryStatus.UNAVAILABLE, reason='private upstream detail'),
        )
        self.assertNotIn('<b>&bad', text)
        self.assertNotIn('private upstream detail', text)
        self.assertIn('数据异常', text)
        self.assertIn('暂时不可用', text)


class QueryFlowTests(unittest.IsolatedAsyncioTestCase):
    async def test_query_command_single_message_loading_then_result(self):
        update = _make_text_update('/query')
        loading = MagicMock()
        loading.edit_text = AsyncMock()
        update.message.reply_html.return_value = loading
        with patch.object(main, 'get_user_points', AsyncMock(return_value=(_ok(1000), _ok(50)))) as points:
            await main.query_command(update, MagicMock())
        points.assert_awaited_once_with(TG_ID)
        # 只发送一条 loading，再原地编辑为结果。
        update.message.reply_html.assert_awaited_once()
        self.assertIn('正在查询', update.message.reply_html.await_args.args[0])
        update.message.reply_text.assert_not_awaited()
        loading.edit_text.assert_awaited_once()
        kwargs = loading.edit_text.await_args.kwargs
        self.assertIn('酥值: <code>1000</code>', loading.edit_text.await_args.args[0])
        self.assertEqual(kwargs['parse_mode'], 'HTML')
        self.assertIn('show_exchange', _callbacks(kwargs['reply_markup']))
        self.assertIn('back_to_main', _callbacks(kwargs['reply_markup']))

    async def test_query_button_edits_loading_then_result(self):
        update = _make_callback_update('query')
        with patch.object(main, 'get_user_points', AsyncMock(return_value=(_ok(1000), _ok(50)))):
            result = await main.button_callback_handler(update, MagicMock())
        self.assertEqual(result, ConversationHandler.END)
        query = update.callback_query
        self.assertEqual(query.edit_message_text.await_count, 2)
        first = query.edit_message_text.await_args_list[0]
        self.assertIn('正在查询', first.args[0])
        second = query.edit_message_text.await_args_list[1]
        self.assertIn('预计可兑换', second.args[0])
        self.assertEqual(second.kwargs['parse_mode'], 'HTML')
        self.assertIn('show_exchange', _callbacks(second.kwargs['reply_markup']))


class ExchangeMenuTests(unittest.TestCase):
    def test_menu_text_has_rate_direction_limit_without_repeated_amount_list(self):
        text = main.exchange_menu_text()
        self.assertIn(f'<code>{main.EXCHANGE_RATE}</code> 酥值 = 1 蜜糖值', text)
        self.assertIn('酥糖服(酥值) → 🍯 蜜糖服(蜜糖值)', text)
        self.assertIn(str(main.MAX_EXCHANGE_AMOUNT), text)
        self.assertIn('想整哪个直接点', text)
        self.assertNotIn('快捷金额（支出酥值 → 到账蜜糖值）', text)
        for multiplier in (20, 100, 200):
            amount_line = f'{main.EXCHANGE_RATE * multiplier} 酥值 → {multiplier} 蜜糖值'
            self.assertNotIn(amount_line, text)

    def test_quick_buttons_contain_spend_and_receive(self):
        markup = main.exchange_markup()
        self.assertEqual([len(row) for row in markup.inline_keyboard], [1, 1, 1, 2])
        for row, multiplier in zip(markup.inline_keyboard[:3], (20, 100, 200)):
            button = row[0]
            self.assertEqual(button.text, f'{main.EXCHANGE_RATE * multiplier} 酥值 → {multiplier} 蜜糖值')
            self.assertEqual(button.callback_data, f'exchange:{main.EXCHANGE_RATE * multiplier}')
        callbacks = _callbacks(markup)
        self.assertIn('custom_amount', callbacks)
        self.assertIn('back_to_main', callbacks)

    def test_custom_prompt_has_complete_constraints_and_valid_example(self):
        text = main.custom_amount_prompt()
        example = main.EXCHANGE_RATE * 10
        self.assertIn('正整数', text)
        self.assertIn('的整数倍', text)
        self.assertIn(str(main.MAX_EXCHANGE_AMOUNT), text)
        self.assertIn(f'比如输入 <code>{example}</code>', text)
        self.assertIn(f'支出 {example} 酥值，到账 {example // main.EXCHANGE_RATE} 蜜糖值', text)
        self.assertIn('cancel_custom_input', _callbacks(main.custom_amount_markup()))


class HistoryMessageTests(unittest.TestCase):
    def test_empty_history_guides_user_to_first_exchange(self):
        text = main.history_message([], {
            'total_exchanges': 0, 'total_sutang': 0, 'total_mitang': 0,
        })
        self.assertIn('老哥的兑换小账本', text)
        self.assertIn('账本还空着', text)
        self.assertIn('开始兑换', text)

    def test_history_titles_and_success_statistics_keep_their_scope(self):
        record = {
            'timestamp': '2026-01-01T00:00:00', 'status': 'success',
            'sutang_change': -100, 'mitang_change': 10, 'transaction_id': 'tx-1',
        }
        text = main.history_message([record], {
            'total_exchanges': 1, 'total_sutang': -100, 'total_mitang': 10,
        })
        self.assertIn('最近的记录给你摆这儿了', text)
        self.assertIn('成功兑换小结', text)
        self.assertIn('成功兑换次数: 1', text)
        self.assertIn('累计成功兑换: 100酥值 → 10蜜糖值', text)
        self.assertIn('交易编号', text)
        self.assertIn('tx-1', text)


class ConfirmFlowTests(unittest.IsolatedAsyncioTestCase):
    async def test_quick_amount_creates_order_and_order_id_callback(self):
        update = _make_callback_update('exchange:100')
        with patch.object(main, 'db_create_order', AsyncMock(return_value=('oid-quick', ''))) as create:
            result = await main.button_callback_handler(update, MagicMock())
        self.assertEqual(result, ConversationHandler.END)
        create.assert_awaited_once_with(TG_ID, 100, main.EXCHANGE_RATE)
        kwargs = update.callback_query.edit_message_text.await_args.kwargs
        text = update.callback_query.edit_message_text.await_args.args[0]
        self.assertIn('瞅一眼金额对不对', text)
        self.assertIn('支出</b>：<code>100</code> 酥值', text)
        self.assertIn('到账</b>：<code>10</code> 蜜糖值', text)
        self.assertIn('方向</b>：🍬 酥糖服 → 🍯 蜜糖服', text)
        self.assertIn('比例</b>：<code>10</code> 酥值 = 1 蜜糖值', text)
        self.assertIn('10 分钟', text)
        self.assertIn('不可重复提交', text)
        self.assertEqual([len(row) for row in kwargs['reply_markup'].inline_keyboard], [2, 1])
        callbacks = _callbacks(kwargs['reply_markup'])
        self.assertIn('confirm_exchange:oid-quick', callbacks)
        self.assertIn('cancel_exchange:oid-quick', callbacks)
        self.assertNotIn('confirm_exchange:100', callbacks)

    async def test_create_order_failure_shows_error_and_back(self):
        update = _make_callback_update('exchange:100')
        with patch.object(main, 'db_create_order', AsyncMock(return_value=(None, '❌ 兑换数量必须是 10 的整数倍。'))):
            await main.button_callback_handler(update, MagicMock())
        call = update.callback_query.edit_message_text.await_args
        self.assertIn('兑换数量必须是 10 的整数倍', call.args[0])
        self.assertIn('show_exchange', _callbacks(call.kwargs['reply_markup']))

    async def test_custom_amount_creates_order_and_shared_confirmation(self):
        update = _make_text_update('100')
        with patch.object(main, 'db_create_order', AsyncMock(return_value=('oid-custom', ''))) as create:
            result = await main.handle_custom_amount(update, MagicMock())
        self.assertEqual(result, ConversationHandler.END)
        create.assert_awaited_once_with(TG_ID, 100, main.EXCHANGE_RATE)
        call = update.message.reply_text.await_args
        self.assertIn('瞅一眼金额对不对', call.args[0])
        self.assertIn('10 分钟', call.args[0])
        callbacks = _callbacks(call.kwargs['reply_markup'])
        self.assertIn('confirm_exchange:oid-custom', callbacks)
        self.assertIn('cancel_exchange:oid-custom', callbacks)

    async def test_custom_invalid_input_prompts_full_constraints(self):
        for text in ('abc', '-5', '105', str(main.MAX_EXCHANGE_AMOUNT + 10)):
            with self.subTest(text=text):
                update = _make_text_update(text)
                with patch.object(main, 'db_create_order', AsyncMock()) as create:
                    result = await main.handle_custom_amount(update, MagicMock())
                self.assertEqual(result, main.WAITING_FOR_CUSTOM_AMOUNT)
                create.assert_not_awaited()
                call = update.message.reply_text.await_args
                self.assertIn('正整数', call.args[0])
                self.assertIn('的整数倍', call.args[0])
                self.assertIn(str(main.EXCHANGE_RATE), call.args[0])
                self.assertIn(str(main.MAX_EXCHANGE_AMOUNT), call.args[0])
                self.assertIn('cancel_custom_input', _callbacks(call.kwargs['reply_markup']))

    async def test_confirm_executes_db_exchange_with_order_id(self):
        update = _make_callback_update('confirm_exchange:oid-1')
        context = _make_context()
        history = MagicMock()
        history.get_order.return_value = {
            'tg_id': TG_ID, 'status': 'created',
            'amount': 100, 'amount_added': 10, 'rate': 10,
        }
        raw_success = '✅ 兑换成功！\n- 扣除酥值: 999\n- 增加蜜糖值: 99'
        with patch.object(main, 'db_perform_exchange', AsyncMock(return_value=(True, raw_success))) as exchange, \
                patch.object(main, 'history_db', history), \
                patch.object(main, 'ADMIN_IDS', [456]), \
                patch.object(main, 'NOTIFICATION_GROUP_IDS', []):
            result = await main.button_callback_handler(update, context)
            self.assertEqual(result, ConversationHandler.END)
            await main.wait_for_notifications()
        exchange.assert_awaited_once_with(TG_ID, 'oid-1')
        edits = update.callback_query.edit_message_text.await_args_list
        self.assertEqual(len(edits), 2)
        self.assertIn('正在处理兑换', edits[0].args[0])
        final_text = edits[1].args[0]
        self.assertIn('兑换成功啦，妥了老哥', final_text)
        self.assertIn('支出</b>：<code>100</code> 酥值', final_text)
        self.assertIn('到账</b>：<code>10</code> 蜜糖值', final_text)
        self.assertNotIn('999', final_text)
        self.assertNotIn('99', final_text)
        result_markup = edits[1].kwargs['reply_markup']
        self.assertEqual([len(row) for row in result_markup.inline_keyboard], [2, 2])
        callbacks = _callbacks(result_markup)
        for expected in ('show_exchange', 'query', 'history', 'back_to_main'):
            self.assertIn(expected, callbacks)
        # 后台管理员通知使用订单固定金额。
        notify_text = context.bot.send_message.await_args.kwargs['text']
        self.assertIn('100', notify_text)
        self.assertIn('10', notify_text)

    async def test_repeated_confirmation_invalid_still_has_navigation(self):
        update = _make_callback_update('confirm_exchange:oid-1')
        history = MagicMock()
        history.get_order.return_value = {
            'tg_id': TG_ID, 'status': 'created',
            'amount': 100, 'amount_added': 10,
        }
        with patch.object(
            main, 'db_perform_exchange',
            AsyncMock(return_value=(False, db_simple.INVALID_ORDER_MESSAGE)),
        ), patch.object(main, 'history_db', history):
            await main.button_callback_handler(update, _make_context())
            await main.wait_for_notifications()
        call = update.callback_query.edit_message_text.await_args_list[-1]
        self.assertIn('已失效或已提交', call.args[0])
        callbacks = _callbacks(call.kwargs['reply_markup'])
        for expected in ('show_exchange', 'query', 'back_to_main'):
            self.assertIn(expected, callbacks)


class ExchangeResultMessageTests(unittest.TestCase):
    def setUp(self):
        self.order = {'amount': 100, 'amount_added': 10}

    def test_success_uses_order_amounts_instead_of_raw_display_amounts(self):
        text = main.format_exchange_result(
            True, '✅ 兑换成功！\n- 扣除酥值: 888\n- 增加蜜糖值: 88', self.order,
        )
        self.assertIn('<code>100</code> 酥值', text)
        self.assertIn('<code>10</code> 蜜糖值', text)
        self.assertNotIn('888', text)
        self.assertNotIn('88', text)

    def test_untrusted_order_amounts_fall_back_to_original_message(self):
        raw = '✅ 原始结果，金额详情不可用'
        invalid_orders = (
            None, {}, {'amount': 'bad', 'amount_added': 10},
            {'amount': 100}, {'amount': -100, 'amount_added': 10},
            {'amount': 100, 'amount_added': 0},
            {'amount': True, 'amount_added': 10},
        )
        for order in invalid_orders:
            with self.subTest(order=order):
                self.assertEqual(main.format_exchange_result(True, raw, order), raw)

    def test_failure_refund_invalid_and_review_keep_original_details(self):
        review = (
            '⚠️ 兑换需要管理员核对，请勿重复提交。\n'
            '交易编号：tx&lt;1&gt;&amp;\n'
            '失败原因：&lt;bad&gt;&amp;'
        )
        cases = (
            ('❌ 扣除酥值失败，本次未扣款，请稍后重试。', '这次没换成'),
            ('❌ 增加蜜糖值失败，已退回酥值。', '酥值已退回'),
            (db_simple.INVALID_ORDER_MESSAGE, '这份确认已失效'),
            (review, '兑换待核对'),
        )
        for raw, heading in cases:
            with self.subTest(heading=heading):
                text = main.format_exchange_result(False, raw, self.order)
                self.assertIn(heading, text)
                self.assertIn(raw, text)
                self.assertIn('支出 <code>100</code> 酥值', text)
                self.assertIn('预计到账 <code>10</code> 蜜糖值', text)
        review_text = main.format_exchange_result(False, review, self.order)
        self.assertIn('tx&lt;1&gt;&amp;', review_text)
        self.assertIn('&lt;bad&gt;&amp;', review_text)
        self.assertNotIn('tx<1>&', review_text)
        self.assertNotIn('<bad>&', review_text)
        self.assertIn('先别重复兑换', review_text)
        self.assertIn('交易编号发给管理员', review_text)

    def test_refund_failure_is_not_misreported_as_refunded(self):
        raw = '❌ 酥糖退款失败，请联系管理员核对。'
        text = main.format_exchange_result(False, raw, self.order)
        self.assertIn('这次没换成', text)
        self.assertIn(raw, text)
        self.assertNotIn('<b>兑换失败，酥值已退回</b>', text)


class FirstWinsTests(unittest.IsolatedAsyncioTestCase):
    """同一订单只允许一个回调修改原消息，后到者只能 answer。"""

    async def asyncSetUp(self):
        self._saved_locks = dict(main._order_locks)
        main._order_locks.clear()

    async def asyncTearDown(self):
        main._order_locks.clear()
        main._order_locks.update(self._saved_locks)

    def _history(self, order_id='oid-race'):
        state = {'tg_id': TG_ID, 'status': 'created', 'amount': 100, 'amount_added': 10}
        history = MagicMock()

        def get_order(requested):
            return dict(state) if requested == order_id else None

        history.get_order.side_effect = get_order
        return history, state

    async def _run(self, action, history):
        update = _make_callback_update(action)
        with patch.object(main, 'history_db', history):
            result = await main.button_callback_handler(update, _make_context())
        self.assertEqual(result, ConversationHandler.END)
        update.callback_query.answer.assert_awaited_once()
        return update

    async def test_success_then_repeat_confirm_does_not_edit(self):
        history, state = self._history()
        exchange = AsyncMock(return_value=(True, '✅ 兑换成功！'))
        with patch.object(main, 'db_perform_exchange', exchange), \
                patch.object(main, 'ADMIN_IDS', []):
            first = await self._run('confirm_exchange:oid-race', history)
            state['status'] = 'done'
            second = await self._run('confirm_exchange:oid-race', history)
        exchange.assert_awaited_once_with(TG_ID, 'oid-race')
        self.assertEqual(second.callback_query.edit_message_text.await_count, 0)
        self.assertEqual(first.callback_query.edit_message_text.await_count, 2)
        self.assertIn('兑换成功', first.callback_query.edit_message_text.await_args_list[-1].args[0])

    async def test_success_then_old_cancel_does_not_edit(self):
        history, state = self._history()
        cancel = AsyncMock()
        with patch.object(main, 'db_perform_exchange', AsyncMock(return_value=(True, '✅ 兑换成功！'))), \
                patch.object(main, 'db_cancel_order', cancel), \
                patch.object(main, 'ADMIN_IDS', []):
            first = await self._run('confirm_exchange:oid-race', history)
            state['status'] = 'done'
            stale = await self._run('cancel_exchange:oid-race', history)
        cancel.assert_not_awaited()
        stale.callback_query.edit_message_text.assert_not_awaited()
        self.assertIn('兑换成功', first.callback_query.edit_message_text.await_args_list[-1].args[0])

    async def test_review_then_repeat_confirm_and_cancel_do_not_edit(self):
        history, state = self._history()
        review = db_simple.ExchangeReviewRequired('tx-review', 'debit', '需要核对')
        with patch.object(main, 'db_perform_exchange', AsyncMock(side_effect=review)), \
                patch.object(main, 'db_cancel_order', AsyncMock()) as cancel, \
                patch.object(main, 'ADMIN_IDS', []):
            first = await self._run('confirm_exchange:oid-race', history)
            await main.wait_for_notifications()
            state['status'] = 'done'
            for action in ('confirm_exchange:oid-race', 'cancel_exchange:oid-race'):
                stale = await self._run(action, history)
                stale.callback_query.edit_message_text.assert_not_awaited()
        cancel.assert_not_awaited()
        final_text = first.callback_query.edit_message_text.await_args_list[-1].args[0]
        self.assertIn('需要管理员核对', final_text)
        self.assertIn('tx-review', final_text)

    async def test_two_concurrent_confirms_only_winner_edits_and_executes(self):
        history, state = self._history()
        started = asyncio.Event()
        release = asyncio.Event()

        async def slow_exchange(tg_id, order_id):
            state['status'] = 'executing'
            started.set()
            await release.wait()
            state['status'] = 'done'
            return True, '✅ 兑换成功！'

        exchange = AsyncMock(side_effect=slow_exchange)
        with patch.object(main, 'history_db', history), \
                patch.object(main, 'db_perform_exchange', exchange), \
                patch.object(main, 'ADMIN_IDS', []), \
                patch.object(main, 'send_group_notification', AsyncMock()):
            first_update = _make_callback_update('confirm_exchange:oid-race')
            second_update = _make_callback_update('confirm_exchange:oid-race')
            first_task = asyncio.create_task(main.button_callback_handler(first_update, _make_context()))
            await started.wait()
            second_task = asyncio.create_task(main.button_callback_handler(second_update, _make_context()))
            await asyncio.sleep(0)
            release.set()
            first, second = await asyncio.gather(first_task, second_task)
            await main.wait_for_notifications()
        self.assertEqual(first, ConversationHandler.END)
        self.assertEqual(second, ConversationHandler.END)
        exchange.assert_awaited_once_with(TG_ID, 'oid-race')
        self.assertEqual(first_update.callback_query.edit_message_text.await_count, 2)
        second_update.callback_query.edit_message_text.assert_not_awaited()
        texts = [c.args[0] for c in first_update.callback_query.edit_message_text.await_args_list]
        self.assertIn('正在处理兑换', texts[0])
        self.assertIn('兑换成功', texts[-1])

    async def test_confirm_cancel_race_confirm_wins(self):
        history, state = self._history()
        started = asyncio.Event()
        release = asyncio.Event()

        async def slow_exchange(tg_id, order_id):
            state['status'] = 'executing'
            started.set()
            await release.wait()
            state['status'] = 'done'
            return True, '✅ 兑换成功！'

        cancel = AsyncMock()
        exchange = AsyncMock(side_effect=slow_exchange)
        with patch.object(main, 'history_db', history), \
                patch.object(main, 'db_perform_exchange', exchange), \
                patch.object(main, 'db_cancel_order', cancel), \
                patch.object(main, 'ADMIN_IDS', []), \
                patch.object(main, 'send_group_notification', AsyncMock()):
            confirm_update = _make_callback_update('confirm_exchange:oid-race')
            cancel_update = _make_callback_update('cancel_exchange:oid-race')
            confirm_task = asyncio.create_task(main.button_callback_handler(confirm_update, _make_context()))
            await started.wait()
            cancel_task = asyncio.create_task(main.button_callback_handler(cancel_update, _make_context()))
            await asyncio.sleep(0)
            release.set()
            confirm, stale_cancel = await asyncio.gather(confirm_task, cancel_task)
            await main.wait_for_notifications()
        exchange.assert_awaited_once()
        cancel.assert_not_awaited()
        cancel_update.callback_query.edit_message_text.assert_not_awaited()
        self.assertIn('兑换成功', confirm_update.callback_query.edit_message_text.await_args_list[-1].args[0])

    async def test_cancel_confirm_race_cancel_wins(self):
        history, state = self._history()
        started = asyncio.Event()
        release = asyncio.Event()

        async def slow_cancel(tg_id, order_id):
            started.set()
            await release.wait()
            state['status'] = 'cancelled'
            return True

        exchange = AsyncMock()
        cancel = AsyncMock(side_effect=slow_cancel)
        with patch.object(main, 'history_db', history), \
                patch.object(main, 'db_cancel_order', cancel), \
                patch.object(main, 'db_perform_exchange', exchange):
            cancel_update = _make_callback_update('cancel_exchange:oid-race')
            confirm_update = _make_callback_update('confirm_exchange:oid-race')
            cancel_task = asyncio.create_task(main.button_callback_handler(cancel_update, _make_context()))
            await started.wait()
            confirm_task = asyncio.create_task(main.button_callback_handler(confirm_update, _make_context()))
            await asyncio.sleep(0)
            release.set()
            cancelled, stale_confirm = await asyncio.gather(cancel_task, confirm_task)
        self.assertEqual(cancelled, ConversationHandler.END)
        self.assertEqual(stale_confirm, ConversationHandler.END)
        cancel.assert_awaited_once_with(TG_ID, 'oid-race')
        exchange.assert_not_awaited()
        confirm_update.callback_query.edit_message_text.assert_not_awaited()
        cancel_update.callback_query.edit_message_text.assert_awaited_once()
        self.assertIn('已取消', cancel_update.callback_query.edit_message_text.await_args.args[0])

    async def test_executing_order_callbacks_are_silent(self):
        for action in ('confirm_exchange:oid-race', 'cancel_exchange:oid-race'):
            with self.subTest(action=action):
                history = MagicMock()
                history.get_order.return_value = {'tg_id': TG_ID, 'status': 'executing'}
                with patch.object(main, 'db_perform_exchange', AsyncMock()) as exchange, \
                        patch.object(main, 'db_cancel_order', AsyncMock()) as cancel:
                    update = await self._run(action, history)
                exchange.assert_not_awaited()
                cancel.assert_not_awaited()
                update.callback_query.edit_message_text.assert_not_awaited()

    async def test_different_orders_do_not_block_each_other(self):
        history = MagicMock()
        history.get_order.side_effect = lambda oid: {
            'tg_id': TG_ID, 'status': 'created', 'amount': 100, 'amount_added': 10,
        }
        started = []
        release = asyncio.Event()

        async def slow_exchange(tg_id, order_id):
            started.append(order_id)
            if len(started) == 2:
                release.set()
            await release.wait()
            return True, '✅ 兑换成功！'

        with patch.object(main, 'history_db', history), \
                patch.object(main, 'db_perform_exchange', AsyncMock(side_effect=slow_exchange)) as exchange, \
                patch.object(main, 'ADMIN_IDS', []), \
                patch.object(main, 'send_group_notification', AsyncMock()):
            updates = [
                _make_callback_update(f'confirm_exchange:{oid}')
                for oid in ('oid-a', 'oid-b')
            ]
            tasks = [
                asyncio.create_task(main.button_callback_handler(update, _make_context()))
                for update in updates
            ]
            results = await asyncio.wait_for(asyncio.gather(*tasks), timeout=1)
            await main.wait_for_notifications()
        self.assertEqual(results, [ConversationHandler.END, ConversationHandler.END])
        self.assertCountEqual(started, ['oid-a', 'oid-b'])
        self.assertEqual(exchange.await_count, 2)
        for update in updates:
            self.assertEqual(update.callback_query.edit_message_text.await_count, 2)

    async def test_storage_error_has_navigation_and_never_executes(self):
        history = MagicMock()
        history.get_order.side_effect = RuntimeError('database offline')
        exchange = AsyncMock()
        with patch.object(main, 'db_perform_exchange', exchange):
            update = await self._run('confirm_exchange:oid-storage', history)
        exchange.assert_not_awaited()
        call = update.callback_query.edit_message_text.await_args
        self.assertIn('存储不可用', call.args[0])
        self.assertIn('show_exchange', _callbacks(call.kwargs['reply_markup']))

    async def test_missing_or_foreign_order_has_invalid_navigation(self):
        for order in (None, {'tg_id': TG_ID + 1, 'status': 'created'}):
            with self.subTest(order=order):
                history = MagicMock()
                history.get_order.return_value = order
                update = await self._run('confirm_exchange:oid-invalid', history)
                call = update.callback_query.edit_message_text.await_args
                self.assertIn('无效的兑换订单', call.args[0])
                self.assertIn('show_exchange', _callbacks(call.kwargs['reply_markup']))


class CancelOrderTests(unittest.IsolatedAsyncioTestCase):
    async def test_cancel_button_calls_cancel_order(self):
        update = _make_callback_update('cancel_exchange:oid-9')
        history = MagicMock()
        history.get_order.return_value = {'tg_id': TG_ID, 'status': 'created'}
        with patch.object(main, 'db_cancel_order', AsyncMock(return_value=True)) as cancel, \
                patch.object(main, 'history_db', history):
            result = await main.button_callback_handler(update, MagicMock())
        self.assertEqual(result, ConversationHandler.END)
        cancel.assert_awaited_once_with(TG_ID, 'oid-9')
        call = update.callback_query.edit_message_text.await_args
        self.assertIn('已取消', call.args[0])
        callbacks = _callbacks(call.kwargs['reply_markup'])
        self.assertIn('show_exchange', callbacks)
        self.assertIn('back_to_main', callbacks)

    async def test_cancel_invalid_order_shows_expired_with_navigation(self):
        update = _make_callback_update('cancel_exchange:oid-9')
        history = MagicMock()
        history.get_order.return_value = {'tg_id': TG_ID, 'status': 'created'}
        with patch.object(main, 'db_cancel_order', AsyncMock(return_value=False)), \
                patch.object(main, 'history_db', history):
            await main.button_callback_handler(update, MagicMock())
        call = update.callback_query.edit_message_text.await_args
        self.assertIn('已失效或已提交', call.args[0])
        self.assertIn('show_exchange', _callbacks(call.kwargs['reply_markup']))


class ConversationStateTests(unittest.IsolatedAsyncioTestCase):
    """用真实 ConversationHandler/分发流程验证等待状态会被按钮清理。"""

    def _build_app(self):
        application = Application.builder().token('123456:TEST_TOKEN').updater(None).build()
        # 仅做离线分发测试：跳过 initialize 的网络初始化步骤。
        application._initialized = True
        main.register_handlers(application)
        return application

    def test_conversation_flags(self):
        conv = main.build_conversation_handler()
        self.assertFalse(conv.per_message)
        self.assertTrue(conv.allow_reentry)

    async def test_menu_button_then_digits_are_not_amount(self):
        application = self._build_app()
        for button in ('back_to_main', 'query', 'history', 'help', 'show_exchange'):
            with self.subTest(button=button):
                app = self._build_app()
                points = AsyncMock(return_value=(_ok(1000), _ok(50)))
                create = AsyncMock(return_value=('oid-x', ''))
                history = MagicMock()
                history.get_user_history.return_value = []
                history.get_statistics.return_value = {
                    'total_exchanges': 0, 'total_sutang': 0, 'total_mitang': 0,
                }
                with patch.object(main, 'get_user_points', points), \
                        patch.object(main, 'db_create_order', create), \
                        patch.object(main, 'history_db', history):
                    await app.process_update(_make_callback_update('custom_amount'))
                    await app.process_update(_make_callback_update(button))
                    create.reset_mock()
                    follow_up = _make_text_update('100')
                    await app.process_update(follow_up)
                create.assert_not_awaited()
                follow_up.message.reply_html.assert_not_awaited()
                follow_up.message.reply_text.assert_not_awaited()

    async def test_digits_create_order_while_waiting(self):
        app = self._build_app()
        create = AsyncMock(return_value=('oid-wait', ''))
        with patch.object(main, 'db_create_order', create):
            await app.process_update(_make_callback_update('custom_amount'))
            update = _make_text_update('100')
            await app.process_update(update)
        create.assert_awaited_once_with(TG_ID, 100, main.EXCHANGE_RATE)
        call = update.message.reply_text.await_args
        self.assertIn('confirm_exchange:oid-wait', _callbacks(call.kwargs['reply_markup']))

    async def test_cancel_input_button_ends_waiting(self):
        app = self._build_app()
        create = AsyncMock(return_value=('oid-x', ''))
        with patch.object(main, 'db_create_order', create):
            await app.process_update(_make_callback_update('custom_amount'))
            await app.process_update(_make_callback_update('cancel_custom_input'))
            update = _make_text_update('100')
            await app.process_update(update)
        create.assert_not_awaited()

    async def test_invalid_input_keeps_waiting_then_valid_works(self):
        app = self._build_app()
        create = AsyncMock(return_value=('oid-valid', ''))
        with patch.object(main, 'db_create_order', create):
            await app.process_update(_make_callback_update('custom_amount'))
            invalid = _make_text_update('abc')
            await app.process_update(invalid)
            self.assertIn('正整数', invalid.message.reply_text.await_args.args[0])
            valid = _make_text_update('100')
            await app.process_update(valid)
        create.assert_awaited_once_with(TG_ID, 100, main.EXCHANGE_RATE)

    async def test_unknown_command_real_entity_clears_waiting(self):
        app = self._build_app()
        create = AsyncMock(return_value=('oid-never', ''))
        with patch.object(main, 'db_create_order', create):
            await app.process_update(_make_callback_update('custom_amount'))
            unknown = _make_text_update('/not_a_command')
            unknown.message.entities = [MessageEntity(MessageEntity.BOT_COMMAND, 0, 14)]
            await app.process_update(unknown)
            self.assertEqual(unknown.message.reply_text.await_count, 1)
            self.assertIn('已退出自定义输入', unknown.message.reply_text.await_args.args[0])
            self.assertIn('back_to_main', _callbacks(
                unknown.message.reply_text.await_args.kwargs['reply_markup'],
            ))
            follow_up = _make_text_update('100')
            await app.process_update(follow_up)
        create.assert_not_awaited()
        follow_up.message.reply_text.assert_not_awaited()
        follow_up.message.reply_html.assert_not_awaited()

    async def test_known_command_and_cancel_execute_once(self):
        for command, entity_length, marker, reply_method in (
            ('/help', 5, '帮助信息', 'reply_text'),
            ('/cancel', 7, '操作已取消', 'reply_html'),
        ):
            with self.subTest(command=command):
                app = self._build_app()
                create = AsyncMock(return_value=('oid-never', ''))
                with patch.object(main, 'db_create_order', create):
                    await app.process_update(_make_callback_update('custom_amount'))
                    command_update = _make_text_update(command)
                    command_update.message.entities = [
                        MessageEntity(MessageEntity.BOT_COMMAND, 0, entity_length),
                    ]
                    await app.process_update(command_update)
                    reply = getattr(command_update.message, reply_method)
                    self.assertEqual(reply.await_count, 1)
                    self.assertIn(marker, reply.await_args.args[0])
                    follow_up = _make_text_update('100')
                    await app.process_update(follow_up)
                create.assert_not_awaited()

    async def test_unknown_callback_has_main_menu(self):
        update = _make_callback_update('stale-button')
        result = await main.button_callback_handler(update, MagicMock())
        self.assertEqual(result, ConversationHandler.END)
        call = update.callback_query.edit_message_text.await_args
        self.assertIn('未知操作', call.args[0])
        self.assertIn('back_to_main', _callbacks(call.kwargs['reply_markup']))


class HtmlEscapingTests(unittest.IsolatedAsyncioTestCase):
    def _record(self, **overrides):
        record = {
            'tg_id': 1,
            'timestamp': '2026-01-01T00:00:00',
            'status': 'success',
            'sutang_change': -100,
            'mitang_change': 10,
            'transaction_id': 'tx-1',
            'stage': None,
            'detail': None,
        }
        record.update(overrides)
        return record

    async def test_history_html_and_transaction_id(self):
        stats = {'total_exchanges': 1, 'total_sutang': -100, 'total_mitang': 10}
        text = main.history_message([self._record(transaction_id='tx<1>&')], stats)
        self.assertIn('交易编号', text)
        self.assertIn('tx&lt;1&gt;&amp;', text)
        self.assertNotIn('tx<1>', text)
        self.assertNotIn('**', text)
        self.assertIn('<b>', text)

    async def test_review_detail_is_escaped(self):
        detail = main.exchange_review_detail(
            self._record(status='pending', stage='debit', detail='<img>&bad')
        )
        self.assertIn('&lt;img&gt;&amp;bad', detail)
        self.assertNotIn('<img>', detail)

    async def test_group_notification_display_name_escaped(self):
        context = _make_context()
        context.bot.get_chat.return_value = MagicMock(first_name='<Tom>&', last_name=None)
        with patch.object(main, 'NOTIFICATION_GROUP_IDS', [999]):
            await main.send_group_notification(context, 5, 100, 10)
        text = context.bot.send_message.await_args.kwargs['text']
        self.assertIn('&lt;Tom&gt;&amp;', text)
        self.assertNotIn('<Tom>', text)

    async def test_admin_stats_name_escaped(self):
        update = _make_text_update('/admin_stats', tg_id=456)
        history = MagicMock()
        history.get_overall_stats.return_value = {
            'total_exchanges': 1, 'unique_users': 1, 'total_sutang': -100, 'total_mitang': 10,
        }
        history.get_top_users.return_value = [{'tg_id': 1, 'cnt': 2, 's': -100, 'm': 10}]
        with patch.object(main, 'history_db', history), \
                patch.object(main, '_resolve_name', AsyncMock(return_value='<b>N</b>')):
            await main.admin_stats_command(update, MagicMock())
        text = update.message.reply_html.await_args.args[0]
        self.assertIn('&lt;b&gt;N&lt;/b&gt;', text)
        self.assertNotIn('<b>N</b>', text)

    async def test_admin_user_name_and_detail_escaped(self):
        update = _make_text_update('/admin_user 1', tg_id=456)
        context = MagicMock()
        context.args = ['1']
        history = MagicMock()
        history.get_statistics.return_value = {
            'total_exchanges': 1, 'total_sutang': -100, 'total_mitang': 10,
        }
        history.get_user_history.return_value = [
            self._record(status='pending', stage='credit', detail='<d>&', transaction_id='t<1>'),
        ]
        with patch.object(main, 'history_db', history), \
                patch.object(main, '_resolve_name', AsyncMock(return_value='<i>X</i>')):
            await main.admin_user_command(update, context)
        text = update.message.reply_html.await_args.args[0]
        self.assertIn('&lt;i&gt;X&lt;/i&gt;', text)
        self.assertIn('&lt;d&gt;&amp;', text)
        self.assertIn('t&lt;1&gt;', text)
        self.assertNotIn('<i>X</i>', text)

    async def test_admin_history_html_escaped(self):
        update = _make_text_update('/admin_history', tg_id=456)
        history = MagicMock()
        history.get_all_history.return_value = [
            self._record(status='pending', stage='debit', detail='<bad>&', transaction_id='tx<2>'),
        ]
        with patch.object(main, 'history_db', history):
            await main.admin_history_command(update, MagicMock())
        text = update.message.reply_html.await_args.args[0]
        self.assertIn('&lt;bad&gt;&amp;', text)
        self.assertIn('tx&lt;2&gt;', text)
        self.assertNotIn('<bad>', text)
        self.assertNotIn('**', text)

    async def test_review_notification_escapes_dynamic_error(self):
        context = _make_context()
        history = MagicMock()
        history.get_order.return_value = None
        error = db_simple.ExchangeReviewRequired('tx1', 'debit', '<bad>&')
        with patch.object(main, 'db_perform_exchange', AsyncMock(side_effect=error)), \
                patch.object(main, 'history_db', history), \
                patch.object(main, 'ADMIN_IDS', [456]):
            success, message = await main.perform_exchange(TG_ID, 'oid-r', context)
            await main.wait_for_notifications()
        self.assertFalse(success)
        self.assertIn('tx1', message)
        text = context.bot.send_message.await_args.kwargs['text']
        self.assertIn('&lt;bad&gt;&amp;', text)
        self.assertNotIn('<bad>&', text)

    async def test_internal_error_notification_escapes_dynamic_error(self):
        context = _make_context()
        with patch.object(main, 'db_perform_exchange', AsyncMock(side_effect=RuntimeError('<oops>&'))), \
                patch.object(main, 'ADMIN_IDS', [456]):
            success, message = await main.perform_exchange(TG_ID, 'oid-e', context)
            await main.wait_for_notifications()
        self.assertFalse(success)
        self.assertIn('内部错误', message)
        text = context.bot.send_message.await_args.kwargs['text']
        self.assertIn('&lt;oops&gt;&amp;', text)
        self.assertNotIn('<oops>', text)


class CommandScopeTests(unittest.IsolatedAsyncioTestCase):
    async def test_default_and_admin_scopes(self):
        application = MagicMock()
        application.bot.set_my_commands = AsyncMock()
        with patch.object(main, 'ADMIN_IDS', [111, 222]):
            await main._post_init(application)
        calls = application.bot.set_my_commands.await_args_list
        self.assertEqual(len(calls), 3)
        default_call = calls[0]
        self.assertIsInstance(default_call.kwargs['scope'], BotCommandScopeDefault)
        default_commands = [c.command for c in default_call.args[0]]
        self.assertEqual(
            default_commands, ['start', 'query', 'exchange', 'history', 'status', 'help'],
        )
        for call, admin_id in zip(calls[1:], (111, 222)):
            scope = call.kwargs['scope']
            self.assertIsInstance(scope, BotCommandScopeChat)
            self.assertEqual(scope.chat_id, admin_id)
            commands = [c.command for c in call.args[0]]
            for expected in ('admin_stats', 'admin_user', 'admin_history', 'admin_reviews', 'resolve'):
                self.assertIn(expected, commands)
            self.assertNotIn('admin_resolve', commands)

    async def test_single_admin_scope_failure_does_not_stop_others(self):
        application = MagicMock()
        application.bot.set_my_commands = AsyncMock(
            side_effect=[None, RuntimeError('scope denied'), None],
        )
        with patch.object(main, 'ADMIN_IDS', [111, 222]):
            await main._post_init(application)
        self.assertEqual(application.bot.set_my_commands.await_count, 3)
        last = application.bot.set_my_commands.await_args_list[-1]
        self.assertEqual(last.kwargs['scope'].chat_id, 222)


class NotificationBehaviorTests(unittest.IsolatedAsyncioTestCase):
    def _patches(self, notify, group=None):
        history = MagicMock()
        history.get_order.return_value = {
            'tg_id': TG_ID, 'status': 'created',
            'amount': 100, 'amount_added': 10, 'rate': 10,
        }
        return history

    async def test_slow_notification_does_not_block_user_result(self):
        context = _make_context()
        history = self._patches(None)
        gate = asyncio.Event()

        async def slow(ctx, message):
            await gate.wait()

        with patch.object(main, 'db_perform_exchange', AsyncMock(return_value=(True, '✅ 兑换成功！'))), \
                patch.object(main, 'history_db', history), \
                patch.object(main, 'ADMIN_IDS', [456]), \
                patch.object(main, 'NOTIFICATION_GROUP_IDS', []), \
                patch.object(main, 'send_admin_notification', slow):
            # 通知卡住时用户结果也必须立即返回。
            success, message = await asyncio.wait_for(
                main.perform_exchange(TG_ID, 'oid-slow', context), timeout=0.5,
            )
            self.assertTrue(success)
            self.assertEqual(message, '✅ 兑换成功！')
            pending = [t for t in main._background_tasks if not t.done()]
            self.assertTrue(pending)
            gate.set()
            await main.wait_for_notifications()

    async def test_failed_notification_does_not_change_result(self):
        context = _make_context()
        history = self._patches(None)
        with patch.object(main, 'db_perform_exchange', AsyncMock(return_value=(True, '✅ 兑换成功！'))), \
                patch.object(main, 'history_db', history), \
                patch.object(main, 'ADMIN_IDS', [456]), \
                patch.object(main, 'NOTIFICATION_GROUP_IDS', []), \
                patch.object(main, 'send_admin_notification', AsyncMock(side_effect=RuntimeError('boom'))):
            success, message = await main.perform_exchange(TG_ID, 'oid-fail', context)
            await main.wait_for_notifications()
        self.assertTrue(success)
        self.assertEqual(message, '✅ 兑换成功！')

    async def test_missing_order_degrades_without_fabricating_amounts(self):
        context = _make_context()
        history = MagicMock()
        history.get_order.return_value = None
        group = AsyncMock()
        with patch.object(main, 'db_perform_exchange', AsyncMock(return_value=(True, '✅ 兑换成功！'))), \
                patch.object(main, 'history_db', history), \
                patch.object(main, 'ADMIN_IDS', [456]), \
                patch.object(main, 'NOTIFICATION_GROUP_IDS', [999]), \
                patch.object(main, 'send_group_notification', group):
            success, _ = await main.perform_exchange(TG_ID, 'oid-none', context)
            await main.wait_for_notifications()
        self.assertTrue(success)
        text = context.bot.send_message.await_args.kwargs['text']
        self.assertIn('金额详情不可用', text)
        self.assertNotIn('兑换: <code>', text)
        group.assert_not_awaited()

    async def test_success_notification_uses_order_amounts_and_group(self):
        context = _make_context()
        history = self._patches(None)
        group = AsyncMock()
        with patch.object(main, 'db_perform_exchange', AsyncMock(return_value=(True, '✅ 兑换成功！'))), \
                patch.object(main, 'history_db', history), \
                patch.object(main, 'ADMIN_IDS', [456]), \
                patch.object(main, 'NOTIFICATION_GROUP_IDS', [999]), \
                patch.object(main, 'send_group_notification', group):
            success, _ = await main.perform_exchange(TG_ID, 'oid-ok', context)
            await main.wait_for_notifications()
        self.assertTrue(success)
        text = context.bot.send_message.await_args.kwargs['text']
        self.assertIn('<code>100</code> 酥值 → <code>10</code> 蜜糖值', text)
        group.assert_awaited_once_with(context, TG_ID, 100, 10)


class NotificationLifecycleTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._saved_tasks = set(main._background_tasks)
        main._background_tasks.clear()

    async def asyncTearDown(self):
        pending = [task for task in main._background_tasks if not task.done()]
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        main._background_tasks.clear()
        main._background_tasks.update(self._saved_tasks)

    async def test_post_stop_waits_for_fast_notifications(self):
        completed = asyncio.Event()

        async def fast_notice():
            await asyncio.sleep(0)
            completed.set()

        main._spawn_notification(fast_notice())
        await main._post_stop(MagicMock())
        self.assertTrue(completed.is_set())
        self.assertFalse([task for task in main._background_tasks if not task.done()])

    async def test_post_stop_times_out_cancels_and_logs(self):
        cancelled = asyncio.Event()

        async def slow_notice():
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                cancelled.set()
                raise

        task = main._spawn_notification(slow_notice())
        with patch.object(main, 'NOTIFICATION_SHUTDOWN_TIMEOUT', 0.01), \
                self.assertLogs(main.logger, level='WARNING') as logs:
            await asyncio.wait_for(main._post_stop(MagicMock()), timeout=0.5)
        self.assertTrue(cancelled.is_set())
        self.assertTrue(task.done())
        self.assertTrue(task.cancelled())
        self.assertTrue(any('超时' in line and '取消' in line for line in logs.output))
        self.assertFalse([task for task in main._background_tasks if not task.done()])

    async def test_post_shutdown_closes_both_despite_one_failure(self):
        sutang = MagicMock()
        mitang = MagicMock()
        gates = [asyncio.Event(), asyncio.Event()]
        finished = []

        async def close_one():
            await gates[0].wait()
            finished.append('sutang')
            raise RuntimeError('close failed')

        async def close_two():
            await gates[1].wait()
            finished.append('mitang')

        sutang.close = close_one
        mitang.close = close_two
        with patch.object(main, 'sutang_api', sutang), patch.object(main, 'mitang_api', mitang), \
                self.assertLogs(main.logger, level='WARNING') as logs:
            shutdown = asyncio.create_task(main._post_shutdown(MagicMock()))
            await asyncio.sleep(0)
            # 两个 close 都已被并发启动，而不是一个失败后才调用另一个。
            self.assertFalse(shutdown.done())
            for gate in gates:
                gate.set()
            await shutdown
        self.assertCountEqual(finished, ['sutang', 'mitang'])
        self.assertTrue(any('酥糖' in line and 'close failed' in line for line in logs.output))

    async def test_bad_rate_does_not_hide_real_order_amounts(self):
        history = MagicMock()
        history.get_order.return_value = {
            'tg_id': TG_ID, 'status': 'done', 'amount': 100,
            'amount_added': 10, 'rate': 'bad',
        }
        group = AsyncMock()
        with patch.object(main, 'history_db', history), \
                patch.object(main, 'db_perform_exchange', AsyncMock(return_value=(True, '✅ 兑换成功！'))), \
                patch.object(main, 'ADMIN_IDS', [456]), \
                patch.object(main, 'NOTIFICATION_GROUP_IDS', [999]), \
                patch.object(main, 'send_group_notification', group):
            success, _ = await main.perform_exchange(TG_ID, 'oid-bad-rate', _make_context())
            await main.wait_for_notifications()
        self.assertTrue(success)
        group.assert_awaited_once()
        self.assertEqual(group.await_args.args[1:], (TG_ID, 100, 10))

    async def test_bad_amount_still_safely_degrades(self):
        for field in ('amount', 'amount_added'):
            with self.subTest(field=field):
                order = {'amount': 100, 'amount_added': 10, 'rate': 10}
                order[field] = 'bad'
                history = MagicMock()
                history.get_order.return_value = order
                with patch.object(main, 'history_db', history):
                    self.assertIsNone(main._order_amounts('oid-bad-amount'))


class RealSqliteReviewFirstWinsTests(unittest.IsolatedAsyncioTestCase):
    """真实 SQLite 回归：已有 pending 流水时，确认在 claim 前被数据层拦下。"""

    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = ExchangeHistory(str(Path(self.tmp.name) / 'ui_real.db'), '')
        # 远端积分接口一律 mock，绝不产生真实网络请求。
        self.sutang = AsyncMock()
        self.mitang = AsyncMock()
        self.admin_notify = AsyncMock()
        self.group_notify = AsyncMock()
        self.cancel_mock = AsyncMock(return_value=False)
        self.perform_calls = []
        real_perform = db_simple.perform_exchange

        async def perform_spy(tg_id, order_id):
            # 仍然执行真实 db_simple.perform_exchange，只记录 UI 调用次数。
            self.perform_calls.append(order_id)
            return await real_perform(tg_id, order_id)

        self._saved_tasks = set(main._background_tasks)
        main._background_tasks.clear()
        self._saved_order_locks = dict(main._order_locks)
        main._order_locks.clear()
        self._saved_user_locks = dict(db_simple._user_locks)
        db_simple._user_locks.clear()
        self.patches = [
            patch.object(db_simple, 'history_db', self.db),
            patch.object(main, 'history_db', self.db),
            patch.object(db_simple, 'sutang_api', self.sutang),
            patch.object(db_simple, 'mitang_api', self.mitang),
            patch.object(main, 'db_perform_exchange', perform_spy),
            patch.object(main, 'db_cancel_order', self.cancel_mock),
            patch.object(main, 'send_admin_notification', self.admin_notify),
            patch.object(main, 'send_group_notification', self.group_notify),
        ]
        for item in self.patches:
            item.start()

    async def asyncTearDown(self):
        pending = [task for task in main._background_tasks if not task.done()]
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        main._background_tasks.clear()
        main._background_tasks.update(self._saved_tasks)
        for item in reversed(self.patches):
            item.stop()
        main._order_locks.clear()
        main._order_locks.update(self._saved_order_locks)
        db_simple._user_locks.clear()
        db_simple._user_locks.update(self._saved_user_locks)
        self.db._conn.close()
        self.tmp.cleanup()

    async def test_pending_record_blocks_confirm_and_stale_callbacks_stay_silent(self):
        # 用户已有一条 pending 流水，会阻止新的兑换。
        old_transaction_id = self.db.create_exchange(TG_ID, 100, 10, 1000, 10)
        unresolved = self.db.get_unresolved_exchange(TG_ID)
        self.assertEqual(unresolved['transaction_id'], old_transaction_id)
        self.assertEqual(unresolved['status'], 'pending')

        order_id, error = await db_simple.create_order(TG_ID, 200, main.EXCHANGE_RATE)
        self.assertEqual(error, '')
        self.assertEqual(self.db.get_order(order_id)['status'], 'created')

        context = _make_context()
        first = _make_callback_update(f'confirm_exchange:{order_id}')
        result = await main.button_callback_handler(first, context)
        self.assertEqual(result, ConversationHandler.END)
        await main.wait_for_notifications()

        edits = first.callback_query.edit_message_text.await_args_list
        self.assertEqual(len(edits), 2)
        self.assertIn('正在处理兑换', edits[0].args[0])
        final_text = edits[-1].args[0]
        self.assertIn('需要管理员核对', final_text)
        self.assertIn(old_transaction_id, final_text)

        # 数据层在 claim 前抛出待核对：未领取订单、未触碰远端积分接口。
        self.assertEqual(self.perform_calls, [order_id])
        self.assertEqual(len(self.db.get_user_history(TG_ID)), 1)
        for api in (self.sutang, self.mitang):
            api.get_user_credit.assert_not_awaited()
            api.update_user_credit.assert_not_awaited()
        self.admin_notify.assert_awaited_once()
        self.group_notify.assert_not_awaited()
        # 后端在拒绝后把该订单标记为 cancelled，状态来自真实 SQLite 而非手工 mock。
        self.assertEqual(self.db.get_order(order_id)['status'], 'cancelled')

        # 旧取消与重复确认：订单非 created，不得再 edit，也不调用取消或兑换。
        for action in (f'cancel_exchange:{order_id}', f'confirm_exchange:{order_id}'):
            with self.subTest(action=action):
                stale = _make_callback_update(action)
                stale_result = await main.button_callback_handler(stale, context)
                self.assertEqual(stale_result, ConversationHandler.END)
                stale.callback_query.answer.assert_awaited_once()
                stale.callback_query.edit_message_text.assert_not_awaited()

        self.cancel_mock.assert_not_awaited()
        self.assertEqual(self.perform_calls, [order_id])
        for api in (self.sutang, self.mitang):
            api.get_user_credit.assert_not_awaited()
            api.update_user_credit.assert_not_awaited()
        await main.wait_for_notifications()

        # 原交易编号与获胜回调的最终消息保持不变。
        self.assertEqual(
            self.db.get_unresolved_exchange(TG_ID)['transaction_id'], old_transaction_id,
        )
        self.assertEqual(self.db.get_order(order_id)['status'], 'cancelled')
        self.assertEqual(first.callback_query.edit_message_text.await_count, 2)
        self.assertIn(
            old_transaction_id,
            first.callback_query.edit_message_text.await_args_list[-1].args[0],
        )


if __name__ == '__main__':
    unittest.main()
