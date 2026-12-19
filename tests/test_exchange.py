"""离线验证积分写入分类、补偿分支和旧数据库兼容性。"""
import asyncio
import configparser
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
import aiohttp
from unittest.mock import AsyncMock, patch

# 导入业务模块前隔离默认数据库，不触碰部署数据。
_data = tempfile.TemporaryDirectory()
os.environ['DATA_DIR'] = _data.name

# Import-time clients read only this synthetic config, never the real config.ini.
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
    if isinstance(filenames, (list, tuple)):
        return list(filenames)
    return [filenames]

_config_read_patch = patch.object(configparser.ConfigParser, 'read', _read_test_config)
_config_read_patch.start()

from credit_api import (
    CreditAPIClient, CreditQueryResult, CreditQueryStatus as QueryStatus,
    CreditUpdateResult, CreditUpdateStatus as Status,
)
import db_simple
from history import ExchangeHistory, _SCHEMA
import main

_config_read_patch.stop()


def tearDownModule():
    global_history = db_simple.history_db
    if global_history is not None:
        global_history._conn.close()
    _data.cleanup()


def _api_client(server_type='sutang'):
    """构造测试客户端，避免测试期间再次读取 config.ini。"""
    client = CreditAPIClient.__new__(CreditAPIClient)
    client.server_type = server_type
    client.base_url = f'https://{server_type}.invalid'
    client.api_token = f'TEST_{server_type.upper()}_TOKEN'
    client.definite_failure_codes = frozenset()
    client.not_bound_codes = frozenset()
    client._session = None
    return client


class APIResultTests(unittest.IsolatedAsyncioTestCase):
    async def test_response_classification(self):
        cases = [
            (200, {'code': 200}, Status.SUCCESS),
            (200, {'code': 403}, Status.FAILED),
            (200, {'code': 500}, Status.UNKNOWN),
            (200, {'code': '200'}, Status.UNKNOWN),
            (200, [], Status.UNKNOWN),
            (500, {'code': 200}, Status.UNKNOWN),
            (403, {'code': 403}, Status.UNKNOWN),
        ]
        client = _api_client('sutang')
        client.definite_failure_codes = frozenset({403})
        for http_status, payload, expected in cases:
            with self.subTest(http_status=http_status, payload=payload):
                response = AsyncMock()
                response.status = http_status
                response.json.return_value = payload
                session = unittest.mock.MagicMock()
                session.post.return_value.__aenter__.return_value = response
                with patch.object(client, '_session_or_create', return_value=session):
                    result = await client.update_user_credit(123, 10)
                self.assertIs(result.status, expected)

    async def test_timeout_after_server_applied_update(self):
        client = _api_client('mitang')
        response = AsyncMock()
        response.status = 200
        balance = 0

        async def response_lost():
            nonlocal balance
            balance += 10
            raise asyncio.TimeoutError()

        response.json.side_effect = response_lost
        session = unittest.mock.MagicMock()
        session.post.return_value.__aenter__.return_value = response
        with patch.object(client, '_session_or_create', return_value=session):
            result = await client.update_user_credit(123, 10)
        self.assertEqual(balance, 10)
        self.assertIs(result.status, Status.UNKNOWN)

    async def test_connection_failure_and_broken_response(self):
        client = _api_client('sutang')
        for error, expected in [
            (aiohttp.ClientConnectorError(unittest.mock.MagicMock(), OSError('unreachable')), Status.FAILED),
            (ValueError('invalid json'), Status.UNKNOWN),
            (aiohttp.ServerDisconnectedError(), Status.UNKNOWN),
        ]:
            with self.subTest(error=type(error).__name__):
                session = unittest.mock.MagicMock()
                session.post.return_value.__aenter__.side_effect = error
                with patch.object(client, '_session_or_create', return_value=session):
                    result = await client.update_user_credit(123, 10)
                self.assertIs(result.status, expected)

    async def test_unconfigured_business_error_is_unknown(self):
        client = _api_client('sutang')
        client.definite_failure_codes = frozenset()
        response = AsyncMock()
        response.status = 200
        response.json.return_value = {'code': 403, 'message': 'rejected'}
        session = unittest.mock.MagicMock()
        session.post.return_value.__aenter__.return_value = response
        with patch.object(client, '_session_or_create', return_value=session):
            result = await client.update_user_credit(123, 10)
        self.assertIs(result.status, Status.UNKNOWN)


class ExchangeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = ExchangeHistory(str(Path(self.tmp.name) / 'test.db'), '')
        self.sutang = AsyncMock()
        self.mitang = AsyncMock()
        self.sutang.get_user_credit.return_value = CreditQueryResult(QueryStatus.OK, credit=1000)
        self.mitang.get_user_credit.return_value = CreditQueryResult(QueryStatus.OK, credit=10)
        self.patches = [patch.object(db_simple, 'history_db', self.db),
                        patch.object(db_simple, 'sutang_api', self.sutang),
                        patch.object(db_simple, 'mitang_api', self.mitang)]
        for item in self.patches:
            item.start()

    async def asyncTearDown(self):
        for item in reversed(self.patches):
            item.stop()
        self.db._conn.close()
        self.tmp.cleanup()

    async def test_exchange_branches(self):
        cases = [
            (Status.SUCCESS, Status.SUCCESS, Status.SUCCESS, 'success', 1, 1),
            (Status.FAILED, Status.SUCCESS, Status.SUCCESS, 'failed', 1, 0),
            (Status.UNKNOWN, Status.SUCCESS, Status.SUCCESS, 'unknown', 1, 0),
            (Status.SUCCESS, Status.UNKNOWN, Status.SUCCESS, 'unknown', 1, 1),
            (Status.SUCCESS, Status.FAILED, Status.SUCCESS, 'refunded', 2, 1),
            (Status.SUCCESS, Status.FAILED, Status.UNKNOWN, 'unknown', 2, 1),
            (Status.SUCCESS, Status.FAILED, Status.FAILED, 'refund_failed', 2, 1),
        ]
        for uid, (debit, credit, refund, status, debit_calls, credit_calls) in enumerate(cases, 1):
            with self.subTest(status=status, debit=debit, credit=credit, refund=refund):
                self.sutang.update_user_credit.reset_mock()
                self.mitang.update_user_credit.reset_mock()
                self.sutang.update_user_credit.side_effect = [CreditUpdateResult(debit), CreditUpdateResult(refund)]
                self.mitang.update_user_credit.return_value = CreditUpdateResult(credit)
                order_id, error = await db_simple.create_order(uid, 100, 10)
                self.assertEqual(error, '')
                if status in ('unknown', 'refund_failed'):
                    with self.assertRaises(db_simple.ExchangeReviewRequired):
                        await db_simple.perform_exchange(uid, order_id)
                    write_counts = (
                        self.sutang.update_user_credit.await_count,
                        self.mitang.update_user_credit.await_count,
                    )
                    repeated = await db_simple.perform_exchange(uid, order_id)
                    self.assertEqual(repeated, (False, db_simple.INVALID_ORDER_MESSAGE))
                    self.assertEqual(write_counts, (
                        self.sutang.update_user_credit.await_count,
                        self.mitang.update_user_credit.await_count,
                    ))
                else:
                    success, _ = await db_simple.perform_exchange(uid, order_id)
                    self.assertEqual(success, status == 'success')
                self.assertEqual(self.sutang.update_user_credit.await_count, debit_calls)
                self.assertEqual(self.mitang.update_user_credit.await_count, credit_calls)
                record = self.db.get_user_history(uid)[0]
                self.assertEqual(record['status'], status)
                self.assertIn(record['transaction_id'], main.history_message([record], self.db.get_statistics(uid)))
        self.assertEqual(self.db.get_overall_stats()['total_exchanges'], 1)
        self.assertEqual(len(self.db.get_top_users()), 1)

    async def test_unresolved_record_blocks_after_reopening(self):
        transaction_id = self.db.create_exchange(123, 100, 10, 1000, 10)
        reopened = ExchangeHistory(self.db.db_path, '')
        try:
            with patch.object(db_simple, 'history_db', reopened):
                order_id, _ = await db_simple.create_order(123, 100, 10)
                with self.assertRaises(db_simple.ExchangeReviewRequired) as error:
                    await db_simple.perform_exchange(123, order_id)
            self.assertEqual(error.exception.transaction_id, transaction_id)
            self.sutang.update_user_credit.assert_not_awaited()
        finally:
            reopened._conn.close()

    async def test_storage_failure_stops_before_credit(self):
        self.sutang.update_user_credit.return_value = CreditUpdateResult(Status.SUCCESS)
        order_id, _ = await db_simple.create_order(123, 100, 10)
        with patch.object(self.db, 'update_exchange', side_effect=sqlite3.OperationalError('disk full')):
            with self.assertRaises(db_simple.ExchangeReviewRequired):
                await db_simple.perform_exchange(123, order_id)
        self.mitang.update_user_credit.assert_not_awaited()
        self.assertEqual(self.db.get_unresolved_exchange(123)['stage'], 'debit')

    async def test_user_and_admin_receive_review_reference(self):
        context = unittest.mock.MagicMock()
        context.bot.send_message = AsyncMock()
        error = db_simple.ExchangeReviewRequired('abc123', 'credit', '请求超时')
        with patch.object(main, 'db_perform_exchange', side_effect=error), patch.object(main, 'ADMIN_IDS', [456]):
            success, message = await main.perform_exchange(123, 'order123', context)
        # 通知改为后台任务发送，等待完成后再断言。
        await main.wait_for_notifications()
        self.assertFalse(success)
        self.assertIn('abc123', message)
        self.assertIn('credit', context.bot.send_message.call_args.kwargs['text'])

    async def test_admin_resolve_clears_block(self):
        transaction_id = self.db.create_exchange(321, 100, 10, 1000, 10)
        self.assertEqual(len(self.db.get_unresolved_exchanges()), 1)
        resolved = self.db.resolve_exchange(transaction_id, 'success', '管理员确认已到账')
        self.assertEqual(resolved['status'], 'success')
        self.assertIsNone(self.db.get_unresolved_exchange(321))
        self.assertIsNone(self.db.resolve_exchange(transaction_id, 'success'))
        with self.assertRaises(ValueError):
            self.db.resolve_exchange(transaction_id, 'unknown')

        self.sutang.update_user_credit.return_value = CreditUpdateResult(Status.SUCCESS)
        self.mitang.update_user_credit.return_value = CreditUpdateResult(Status.SUCCESS)
        order_id, _ = await db_simple.create_order(321, 100, 10)
        success, _ = await db_simple.perform_exchange(321, order_id)
        self.assertTrue(success)

    async def test_cancelled_request_remains_pending(self):
        self.sutang.update_user_credit.side_effect = asyncio.CancelledError()
        order_id, _ = await db_simple.create_order(123, 100, 10)
        with self.assertRaises(asyncio.CancelledError):
            await db_simple.perform_exchange(123, order_id)
        unresolved = self.db.get_unresolved_exchange(123)
        self.assertEqual(unresolved['stage'], 'debit')
        order = self.db.get_order(order_id)
        self.assertEqual(order['status'], 'done')
        self.assertEqual(order['transaction_id'], unresolved['transaction_id'])
        self.mitang.update_user_credit.assert_not_awaited()


class MainInterfaceTests(unittest.IsolatedAsyncioTestCase):
    def _callback_update(self, action):
        update = unittest.mock.MagicMock()
        update.effective_user.id = 123
        update.effective_user.mention_html.return_value = '测试用户'
        query = unittest.mock.MagicMock()
        query.data = action
        query.answer = AsyncMock()
        query.edit_message_text = AsyncMock()
        update.callback_query = query
        context = unittest.mock.MagicMock()
        return update, query, context

    async def test_amount_button_creates_order_and_confirmation_uses_order_id(self):
        update, query, context = self._callback_update('exchange:100')
        create = AsyncMock(return_value=('a' * 32, ''))
        with patch.object(main, 'db_create_order', create):
            await main.button_callback_handler(update, context)
        create.assert_awaited_once_with(123, 100, main.EXCHANGE_RATE)
        markup = query.edit_message_text.await_args.kwargs['reply_markup']
        self.assertEqual(markup.inline_keyboard[0][0].callback_data, 'confirm_exchange:' + 'a' * 32)
        self.assertEqual(markup.inline_keyboard[0][1].callback_data, 'cancel_exchange:' + 'a' * 32)
        self.assertIn('10 分钟', query.edit_message_text.await_args.args[0])

    async def test_confirmation_passes_only_order_id_to_exchange_wrapper(self):
        order_id = 'b' * 32
        update, query, context = self._callback_update('confirm_exchange:' + order_id)
        perform = AsyncMock(return_value=(True, '兑换成功'))
        store = unittest.mock.MagicMock()
        store.get_order.return_value = {'tg_id': 123, 'status': 'created'}
        with (
            patch.object(main, 'history_db', store),
            patch.object(main, 'perform_exchange', perform),
        ):
            await main.button_callback_handler(update, context)
        perform.assert_awaited_once_with(123, order_id, context)
        self.assertEqual(query.edit_message_text.await_args.args[0], '兑换成功')

    async def test_cancel_button_cancels_the_same_users_order(self):
        order_id = 'c' * 32
        update, query, context = self._callback_update('cancel_exchange:' + order_id)
        cancel = AsyncMock(return_value=True)
        store = unittest.mock.MagicMock()
        store.get_order.return_value = {'tg_id': 123, 'status': 'created'}
        with (
            patch.object(main, 'history_db', store),
            patch.object(main, 'db_cancel_order', cancel),
        ):
            await main.button_callback_handler(update, context)
        cancel.assert_awaited_once_with(123, order_id)
        self.assertIn('兑换已取消', query.edit_message_text.await_args.args[0])

    async def test_custom_amount_creates_order_for_confirmation(self):
        update = unittest.mock.MagicMock()
        update.effective_user.id = 123
        update.message.text = '100'
        update.message.reply_text = AsyncMock()
        create = AsyncMock(return_value=('d' * 32, ''))
        with patch.object(main, 'db_create_order', create):
            result = await main.handle_custom_amount(update, unittest.mock.MagicMock())
        self.assertEqual(result, main.ConversationHandler.END)
        create.assert_awaited_once_with(123, 100, main.EXCHANGE_RATE)
        markup = update.message.reply_text.await_args.kwargs['reply_markup']
        self.assertEqual(markup.inline_keyboard[0][0].callback_data, 'confirm_exchange:' + 'd' * 32)

    async def test_query_message_distinguishes_all_result_statuses(self):
        ok = CreditQueryResult(QueryStatus.OK, credit=50)
        bound = CreditQueryResult(QueryStatus.NOT_BOUND, reason='private upstream detail')
        unavailable = CreditQueryResult(QueryStatus.UNAVAILABLE, reason='private upstream detail')
        invalid = CreditQueryResult(QueryStatus.INVALID, reason='private upstream detail')
        partial = main.query_message(ok, bound)
        self.assertIn('酥值: <code>50</code>', partial)
        self.assertIn('尚未注册或绑定', partial)
        failed = main.query_message(unavailable, invalid)
        self.assertIn('暂时不可用', failed)
        self.assertIn('数据异常', failed)
        self.assertNotIn('private upstream detail', failed)

    async def test_success_notifications_use_amounts_stored_in_order(self):
        order_id = 'e' * 32
        order = {'amount': 100, 'amount_added': 10}
        store = unittest.mock.MagicMock()
        store.get_order.return_value = order
        exchange = AsyncMock(return_value=(True, '兑换成功'))
        admin = AsyncMock()
        group = AsyncMock()
        with (
            patch.object(main, 'history_db', store),
            patch.object(main, 'db_perform_exchange', exchange),
            patch.object(main, 'send_admin_notification', admin),
            patch.object(main, 'send_group_notification', group),
            patch.object(main, 'ADMIN_IDS', [456]),
        ):
            success, _ = await main.perform_exchange(123, order_id, unittest.mock.MagicMock())
        self.assertTrue(success)
        exchange.assert_awaited_once_with(123, order_id)
        group.assert_awaited_once()
        self.assertEqual(group.await_args.args[1:], (123, 100, 10))
        self.assertIn('100</code> 酥值 → <code>10</code> 蜜糖值', admin.await_args.args[1])


class MigrationTests(unittest.TestCase):
    def test_old_database_preserved(self):
        with tempfile.TemporaryDirectory() as directory:
            path = str(Path(directory) / 'old.db')
            conn = sqlite3.connect(path)
            try:
                with conn:
                    conn.execute(_SCHEMA)
                    conn.execute("INSERT INTO exchanges(tg_id, sutang_change, mitang_change, timestamp, status) VALUES(1,-100,10,'2026-01-01T00:00:00','success')")
            finally:
                conn.close()
            db = ExchangeHistory(path, '')
            try:
                self.assertEqual(db.get_statistics(1)['total_exchanges'], 1)
                self.assertIsNone(db.get_user_history(1)[0]['transaction_id'])
                db.create_exchange(1, 100, 10, 900, 20)
                self.assertEqual(len(db.get_all_history()), 2)
            finally:
                db._conn.close()


if __name__ == '__main__':
    unittest.main()
