"""离线验证积分写入分类、补偿分支和旧数据库兼容性。"""
import asyncio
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

from credit_api import CreditAPIClient, CreditUpdateResult, CreditUpdateStatus as Status
import db_simple
from history import ExchangeHistory, _SCHEMA
import main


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
        client = CreditAPIClient('sutang')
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
        client = CreditAPIClient('mitang')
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
        client = CreditAPIClient('sutang')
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
        client = CreditAPIClient('sutang')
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
        self.sutang.get_user_credit.return_value = 1000
        self.mitang.get_user_credit.return_value = 10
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
                if status in ('unknown', 'refund_failed'):
                    with self.assertRaises(db_simple.ExchangeReviewRequired):
                        await db_simple.perform_exchange(uid, 100, 10)
                else:
                    success, _ = await db_simple.perform_exchange(uid, 100, 10)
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
                with self.assertRaises(db_simple.ExchangeReviewRequired) as error:
                    await db_simple.perform_exchange(123, 100, 10)
            self.assertEqual(error.exception.transaction_id, transaction_id)
            self.sutang.update_user_credit.assert_not_awaited()
        finally:
            reopened._conn.close()

    async def test_storage_failure_stops_before_credit(self):
        self.sutang.update_user_credit.return_value = CreditUpdateResult(Status.SUCCESS)
        with patch.object(self.db, 'update_exchange', side_effect=sqlite3.OperationalError('disk full')):
            with self.assertRaises(db_simple.ExchangeReviewRequired):
                await db_simple.perform_exchange(123, 100, 10)
        self.mitang.update_user_credit.assert_not_awaited()
        self.assertEqual(self.db.get_unresolved_exchange(123)['stage'], 'debit')

    async def test_user_and_admin_receive_review_reference(self):
        context = unittest.mock.MagicMock()
        context.bot.send_message = AsyncMock()
        error = db_simple.ExchangeReviewRequired('abc123', 'credit', '请求超时')
        with patch.object(main, 'db_perform_exchange', side_effect=error), patch.object(main, 'ADMIN_IDS', [456]):
            success, message = await main.perform_exchange(123, 100, 10, context)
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
        success, _ = await db_simple.perform_exchange(321, 100, 10)
        self.assertTrue(success)

    async def test_cancelled_request_remains_pending(self):
        self.sutang.update_user_credit.side_effect = asyncio.CancelledError()
        with self.assertRaises(asyncio.CancelledError):
            await db_simple.perform_exchange(123, 100, 10)
        self.assertEqual(self.db.get_unresolved_exchange(123)['stage'], 'debit')
        self.mitang.update_user_credit.assert_not_awaited()


class MigrationTests(unittest.TestCase):
    def test_old_database_preserved(self):
        with tempfile.TemporaryDirectory() as directory:
            path = str(Path(directory) / 'old.db')
            with sqlite3.connect(path) as conn:
                conn.execute(_SCHEMA)
                conn.execute("INSERT INTO exchanges(tg_id, sutang_change, mitang_change, timestamp, status) VALUES(1,-100,10,'2026-01-01T00:00:00','success')")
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
