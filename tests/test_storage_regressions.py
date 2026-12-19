"""数据层终态原子性、存储故障、旧迁移与取消路径的离线回归测试。"""
import asyncio
import configparser
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

# 仅使用临时目录和合成配置，绝不读取部署 config/data。
_data = tempfile.TemporaryDirectory()
os.environ['DATA_DIR'] = _data.name

_TEST_CONFIG = '''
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
'''


def _read_test_config(self, filenames, encoding=None):
    self.read_string(_TEST_CONFIG)
    return list(filenames) if isinstance(filenames, (list, tuple)) else [filenames]


_config_read_patch = patch.object(configparser.ConfigParser, 'read', _read_test_config)
_config_read_patch.start()
from credit_api import (
    CreditQueryResult, CreditQueryStatus, CreditUpdateResult, CreditUpdateStatus,
)
import db_simple
from history import ExchangeHistory
_config_read_patch.stop()


def tearDownModule():
    global_history = db_simple.history_db
    if global_history is not None:
        global_history._conn.close()
    _data.cleanup()


def _legacy_record(tg_id=202, status='unknown', **changes):
    record = {
        'tg_id': tg_id,
        'sutang_change': -100,
        'mitang_change': 10,
        'sutang_before': 1000,
        'sutang_after': None,
        'mitang_before': 20,
        'mitang_after': None,
        'timestamp': '2026-01-02T03:04:05',
        'status': status,
    }
    record.update(changes)
    return record


class AtomicCompletionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = ExchangeHistory(str(Path(self.tmp.name) / 'atomic.db'), '')

    def tearDown(self):
        self.db._conn.close()
        self.tmp.cleanup()

    def _claimed_order_and_exchange(self, tg_id):
        order_id = self.db.create_order(tg_id, 100, 10)
        self.assertIsNotNone(self.db.claim_order(order_id, tg_id))
        transaction_id = self.db.create_exchange(tg_id, 100, 10, 1000, 20)
        return order_id, transaction_id

    def test_all_terminal_statuses_commit_exchange_and_order_together(self):
        expected_success = {
            'success': True,
            'failed': False,
            'refunded': False,
            'unknown': False,
            'refund_failed': False,
        }
        for index, status in enumerate(expected_success, 1):
            with self.subTest(status=status):
                order_id, transaction_id = self._claimed_order_and_exchange(index)
                self.db.complete_exchange_and_order(
                    transaction_id, order_id, status, 'test-stage', f'{status} detail',
                    900, 30,
                )
                order = self.db.get_order(order_id)
                row = self.db.get_user_history(index)[0]
                self.assertEqual(order['status'], 'done')
                self.assertEqual(order['transaction_id'], transaction_id)
                self.assertEqual(row['status'], status)
                self.assertEqual(row['stage'], 'test-stage')
                self.assertEqual(row['detail'], f'{status} detail')
                self.assertEqual((row['sutang_after'], row['mitang_after']), (900, 30))
                self.assertIsNone(self.db.claim_order(order_id, index))

    def test_order_update_failure_rolls_back_terminal_exchange(self):
        order_id, transaction_id = self._claimed_order_and_exchange(99)
        # 让第二个 UPDATE 的 executing 条件失败，验证第一个 UPDATE 被回滚。
        with self.db._lock, self.db._conn:
            self.db._conn.execute(
                "UPDATE exchange_orders SET status='created' WHERE order_id=?", (order_id,),
            )
        with self.assertRaises(RuntimeError):
            self.db.complete_exchange_and_order(
                transaction_id, order_id, 'success', 'credit', 'must rollback', 900, 30,
            )
        row = self.db.get_user_history(99)[0]
        order = self.db.get_order(order_id)
        self.assertEqual((row['status'], row['stage']), ('pending', 'debit'))
        self.assertEqual(row['detail'], '准备扣款')
        self.assertIsNone(row['sutang_after'])
        self.assertEqual(order['status'], 'created')
        self.assertIsNone(order['transaction_id'])


class ExchangeStorageFailureTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = ExchangeHistory(str(Path(self.tmp.name) / 'exchange.db'), '')
        self.sutang = AsyncMock()
        self.mitang = AsyncMock()
        self.sutang.get_user_credit.return_value = CreditQueryResult(
            CreditQueryStatus.OK, credit=1000,
        )
        self.mitang.get_user_credit.return_value = CreditQueryResult(
            CreditQueryStatus.OK, credit=20,
        )
        self.patches = [
            patch.object(db_simple, 'history_db', self.db),
            patch.object(db_simple, 'sutang_api', self.sutang),
            patch.object(db_simple, 'mitang_api', self.mitang),
        ]
        for item in self.patches:
            item.start()

    async def asyncTearDown(self):
        for item in reversed(self.patches):
            item.stop()
        self.db._conn.close()
        self.tmp.cleanup()

    async def _new_order(self, tg_id=123):
        order_id, error = await db_simple.create_order(tg_id, 100, 10)
        self.assertEqual(error, '')
        return order_id

    async def _assert_next_order_blocked_without_replay(self, tg_id, transaction_id):
        api_counts = (
            self.sutang.get_user_credit.await_count,
            self.mitang.get_user_credit.await_count,
            self.sutang.update_user_credit.await_count,
            self.mitang.update_user_credit.await_count,
        )
        next_order = await self._new_order(tg_id)
        with self.assertRaises(db_simple.ExchangeReviewRequired) as caught:
            await db_simple.perform_exchange(tg_id, next_order)
        self.assertEqual(caught.exception.transaction_id, transaction_id)
        self.assertEqual(self.db.get_order(next_order)['status'], 'cancelled')
        self.assertEqual(api_counts, (
            self.sutang.get_user_credit.await_count,
            self.mitang.get_user_credit.await_count,
            self.sutang.update_user_credit.await_count,
            self.mitang.update_user_credit.await_count,
        ))

    async def test_existing_unresolved_cancels_new_order_without_remote_calls(self):
        pending_transaction = self.db.create_exchange(123, 100, 10, 1000, 20)
        order_id = await self._new_order()
        with self.assertRaises(db_simple.ExchangeReviewRequired) as caught:
            await db_simple.perform_exchange(123, order_id)
        self.assertEqual(caught.exception.transaction_id, pending_transaction)
        self.assertEqual(self.db.get_order(order_id)['status'], 'cancelled')
        pending = self.db.get_unresolved_exchange(123)
        self.assertEqual(pending['transaction_id'], pending_transaction)
        self.assertEqual(pending['status'], 'pending')
        self.sutang.get_user_credit.assert_not_awaited()
        self.mitang.get_user_credit.assert_not_awaited()
        self.sutang.update_user_credit.assert_not_awaited()
        self.mitang.update_user_credit.assert_not_awaited()

        repeated = await db_simple.perform_exchange(123, order_id)
        self.assertEqual(repeated, (False, db_simple.INVALID_ORDER_MESSAGE))
        self.assertEqual(self.db.get_order(order_id)['status'], 'cancelled')
        self.sutang.get_user_credit.assert_not_awaited()
        self.mitang.get_user_credit.assert_not_awaited()
        self.sutang.update_user_credit.assert_not_awaited()
        self.mitang.update_user_credit.assert_not_awaited()

    async def test_unresolved_still_raises_when_cancelling_new_order_fails(self):
        pending_transaction = self.db.create_exchange(123, 100, 10, 1000, 20)
        order_id = await self._new_order()
        with (
            patch.object(
                self.db, 'cancel_order', side_effect=sqlite3.OperationalError('disk full'),
            ),
            self.assertLogs('db_simple', level='ERROR'),
        ):
            with self.assertRaises(db_simple.ExchangeReviewRequired) as caught:
                await db_simple.perform_exchange(123, order_id)
        self.assertEqual(caught.exception.transaction_id, pending_transaction)
        self.assertEqual(self.db.get_order(order_id)['status'], 'created')
        self.assertEqual(
            self.db.get_unresolved_exchange(123)['transaction_id'], pending_transaction,
        )
        self.sutang.get_user_credit.assert_not_awaited()
        self.mitang.get_user_credit.assert_not_awaited()
        self.sutang.update_user_credit.assert_not_awaited()
        self.mitang.update_user_credit.assert_not_awaited()

    async def test_debit_success_pending_save_failure_stops_before_credit(self):
        self.sutang.update_user_credit.return_value = CreditUpdateResult(
            CreditUpdateStatus.SUCCESS,
        )
        order_id = await self._new_order()
        with patch.object(
            self.db, 'update_exchange', side_effect=sqlite3.OperationalError('disk full'),
        ):
            with self.assertRaises(db_simple.ExchangeReviewRequired) as caught:
                await db_simple.perform_exchange(123, order_id)
        message = str(caught.exception)
        self.assertIn('酥糖扣款已成功', message)
        self.assertIn('SUCCESS', message)
        self.assertIn('蜜糖加款尚未执行', message)
        self.assertIn('本地保存', message)
        self.mitang.update_user_credit.assert_not_awaited()
        row = self.db.get_unresolved_exchange(123)
        self.assertEqual((row['status'], row['stage']), ('pending', 'debit'))
        self.assertEqual(self.db.get_order(order_id)['status'], 'executing')
        await self._assert_next_order_blocked_without_replay(123, row['transaction_id'])

    async def test_credit_success_terminal_save_failure_reports_both_successes(self):
        self.sutang.update_user_credit.return_value = CreditUpdateResult(
            CreditUpdateStatus.SUCCESS, reason='TEST_TOKEN_MUST_NOT_LEAK',
        )
        self.mitang.update_user_credit.return_value = CreditUpdateResult(
            CreditUpdateStatus.SUCCESS, reason='TEST_TOKEN_MUST_NOT_LEAK',
        )
        order_id = await self._new_order()
        with patch.object(
            self.db, 'complete_exchange_and_order',
            side_effect=sqlite3.OperationalError('disk full'),
        ):
            with self.assertRaises(db_simple.ExchangeReviewRequired) as caught:
                await db_simple.perform_exchange(123, order_id)
        message = str(caught.exception)
        self.assertIn('酥糖扣款 SUCCESS', message)
        self.assertIn('蜜糖加款 SUCCESS', message)
        self.assertIn('标记 success', message)
        self.assertNotIn('TEST_TOKEN_MUST_NOT_LEAK', message)
        row = self.db.get_unresolved_exchange(123)
        self.assertEqual((row['status'], row['stage']), ('pending', 'credit'))
        self.assertEqual(self.db.get_order(order_id)['status'], 'executing')
        await self._assert_next_order_blocked_without_replay(123, row['transaction_id'])

    async def test_failed_credit_refund_preparation_failure_still_refunds_once(self):
        self.sutang.update_user_credit.side_effect = [
            CreditUpdateResult(CreditUpdateStatus.SUCCESS),
            CreditUpdateResult(CreditUpdateStatus.SUCCESS),
        ]
        self.mitang.update_user_credit.return_value = CreditUpdateResult(
            CreditUpdateStatus.FAILED,
        )
        original_update = self.db.update_exchange

        def fail_refund_preparation(transaction_id, status, stage, *args):
            if stage == 'refund' and status == 'pending':
                raise sqlite3.OperationalError('disk full')
            return original_update(transaction_id, status, stage, *args)

        order_id = await self._new_order()
        with patch.object(self.db, 'update_exchange', side_effect=fail_refund_preparation):
            success, message = await db_simple.perform_exchange(123, order_id)
        self.assertFalse(success)
        self.assertIn('已退回酥值', message)
        self.assertEqual(self.sutang.update_user_credit.await_count, 2)
        self.assertEqual(self.sutang.update_user_credit.await_args_list[1].args, (123, 100))
        row = self.db.get_user_history(123)[0]
        self.assertEqual(row['status'], 'refunded')
        self.assertIn('蜜糖加款明确 FAILED', row['detail'])
        self.assertIn('酥糖退款 SUCCESS', row['detail'])
        self.assertEqual(self.db.get_order(order_id)['status'], 'done')

    async def test_refund_success_terminal_save_failure_reports_refunded_fact(self):
        self.sutang.update_user_credit.side_effect = [
            CreditUpdateResult(CreditUpdateStatus.SUCCESS),
            CreditUpdateResult(CreditUpdateStatus.SUCCESS),
        ]
        self.mitang.update_user_credit.return_value = CreditUpdateResult(
            CreditUpdateStatus.FAILED,
        )
        order_id = await self._new_order()
        with patch.object(
            self.db, 'complete_exchange_and_order',
            side_effect=sqlite3.OperationalError('disk full'),
        ):
            with self.assertRaises(db_simple.ExchangeReviewRequired) as caught:
                await db_simple.perform_exchange(123, order_id)
        message = str(caught.exception)
        self.assertIn('蜜糖加款明确 FAILED', message)
        self.assertIn('酥糖退款 SUCCESS', message)
        self.assertIn('标记 refunded', message)
        self.assertEqual(self.sutang.update_user_credit.await_count, 2)
        row = self.db.get_unresolved_exchange(123)
        self.assertEqual((row['status'], row['stage']), ('pending', 'refund'))
        self.assertEqual(self.db.get_order(order_id)['status'], 'executing')
        await self._assert_next_order_blocked_without_replay(123, row['transaction_id'])

    async def test_refund_save_failure_detail_preserves_failed_or_unknown_result(self):
        for user_id, refund_status in enumerate(
            (CreditUpdateStatus.FAILED, CreditUpdateStatus.UNKNOWN), 123,
        ):
            with self.subTest(refund_status=refund_status):
                self.sutang.update_user_credit.reset_mock()
                self.mitang.update_user_credit.reset_mock()
                self.sutang.update_user_credit.side_effect = [
                    CreditUpdateResult(CreditUpdateStatus.SUCCESS),
                    CreditUpdateResult(refund_status),
                ]
                self.mitang.update_user_credit.return_value = CreditUpdateResult(
                    CreditUpdateStatus.FAILED,
                )
                original_update = self.db.update_exchange

                def fail_refund_preparation(transaction_id, status, stage, *args):
                    if stage == 'refund' and status == 'pending':
                        raise sqlite3.OperationalError('disk full')
                    return original_update(transaction_id, status, stage, *args)

                order_id = await self._new_order(user_id)
                with (
                    patch.object(self.db, 'update_exchange', side_effect=fail_refund_preparation),
                    patch.object(
                        self.db, 'complete_exchange_and_order',
                        side_effect=sqlite3.OperationalError('disk full'),
                    ),
                ):
                    with self.assertRaises(db_simple.ExchangeReviewRequired) as caught:
                        await db_simple.perform_exchange(user_id, order_id)
                message = str(caught.exception)
                self.assertIn('蜜糖加款明确 FAILED', message)
                self.assertIn(f'酥糖退款 {refund_status.name}', message)
                self.assertEqual(self.sutang.update_user_credit.await_count, 2)
                row = self.db.get_unresolved_exchange(user_id)
                self.assertEqual((row['status'], row['stage']), ('pending', 'credit'))
                self.assertEqual(self.db.get_order(order_id)['status'], 'executing')


class CancellationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = ExchangeHistory(str(Path(self.tmp.name) / 'cancel.db'), '')
        self.sutang = AsyncMock()
        self.mitang = AsyncMock()
        self.sutang.get_user_credit.return_value = CreditQueryResult(
            CreditQueryStatus.OK, credit=1000,
        )
        self.mitang.get_user_credit.return_value = CreditQueryResult(
            CreditQueryStatus.OK, credit=20,
        )
        self.patches = [
            patch.object(db_simple, 'history_db', self.db),
            patch.object(db_simple, 'sutang_api', self.sutang),
            patch.object(db_simple, 'mitang_api', self.mitang),
        ]
        for item in self.patches:
            item.start()

    async def asyncTearDown(self):
        for item in reversed(self.patches):
            item.stop()
        self.db._conn.close()
        self.tmp.cleanup()

    async def _new_order(self, tg_id=321):
        order_id, error = await db_simple.create_order(tg_id, 100, 10)
        self.assertEqual(error, '')
        return order_id

    async def test_query_child_cancellation_finishes_order_without_exchange(self):
        self.sutang.get_user_credit.side_effect = asyncio.CancelledError()
        order_id = await self._new_order()
        with self.assertRaises(asyncio.CancelledError):
            await db_simple.perform_exchange(321, order_id)
        order = self.db.get_order(order_id)
        self.assertEqual(order['status'], 'done')
        self.assertIsNone(order['transaction_id'])
        self.assertEqual(self.db.get_all_history(), [])
        self.sutang.update_user_credit.assert_not_awaited()
        self.mitang.update_user_credit.assert_not_awaited()

    async def test_parent_cancellation_during_query_finishes_order(self):
        started = asyncio.Event()

        async def slow_query(tg_id):
            started.set()
            await asyncio.Event().wait()

        self.sutang.get_user_credit.side_effect = slow_query
        self.mitang.get_user_credit.side_effect = slow_query
        order_id = await self._new_order()
        task = asyncio.create_task(db_simple.perform_exchange(321, order_id))
        await asyncio.wait_for(started.wait(), 1)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        order = self.db.get_order(order_id)
        self.assertEqual(order['status'], 'done')
        self.assertIsNone(order['transaction_id'])
        self.assertEqual(self.db.get_all_history(), [])
        self.sutang.update_user_credit.assert_not_awaited()

    async def test_write_cancellation_links_pending_and_never_replays(self):
        started = asyncio.Event()

        async def slow_debit(tg_id, delta):
            started.set()
            await asyncio.Event().wait()

        self.sutang.update_user_credit.side_effect = slow_debit
        order_id = await self._new_order()
        task = asyncio.create_task(db_simple.perform_exchange(321, order_id))
        await asyncio.wait_for(started.wait(), 1)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        row = self.db.get_unresolved_exchange(321)
        order = self.db.get_order(order_id)
        self.assertEqual((row['status'], row['stage']), ('pending', 'debit'))
        self.assertEqual(order['status'], 'done')
        self.assertEqual(order['transaction_id'], row['transaction_id'])
        self.mitang.update_user_credit.assert_not_awaited()
        self.assertEqual(self.sutang.update_user_credit.await_count, 1)

        repeated = await db_simple.perform_exchange(321, order_id)
        self.assertEqual(repeated, (False, db_simple.INVALID_ORDER_MESSAGE))
        self.assertEqual(self.sutang.update_user_credit.await_count, 1)
        next_order = await self._new_order()
        with self.assertRaises(db_simple.ExchangeReviewRequired):
            await db_simple.perform_exchange(321, next_order)
        self.assertEqual(self.sutang.update_user_credit.await_count, 1)
        self.mitang.update_user_credit.assert_not_awaited()


class LegacyMigrationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.directory = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def _paths(self, name='migration'):
        return self.directory / f'{name}.db', self.directory / f'{name}.json'

    def _seed_legacy_rows(self, db_path, rows):
        """创建当前 schema 后，以旧版方式写入缺少核对字段的合成记录。"""
        seed = ExchangeHistory(str(db_path), '')
        seed._conn.close()
        conn = sqlite3.connect(db_path)
        try:
            with conn:
                for tg_id, status, transaction_id, stage, detail in rows:
                    conn.execute(
                        'INSERT INTO exchanges(tg_id, sutang_change, mitang_change,'
                        ' sutang_before, sutang_after, mitang_before, mitang_after, timestamp,'
                        ' status, transaction_id, stage, detail) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)',
                        (
                            tg_id, -100, 10, 1000, None, 20, None,
                            '2026-01-02T03:04:05', status, transaction_id, stage, detail,
                        ),
                    )
        finally:
            conn.close()

    def test_corrupt_json_wrong_shapes_and_invalid_fields_fail_closed(self):
        invalid_documents = [
            '{not json',
            '{}',
            '[1]',
            json.dumps([_legacy_record(tg_id='202')]),
            json.dumps([_legacy_record(sutang_change=True)]),
            json.dumps([_legacy_record(mitang_change='10')]),
            json.dumps([_legacy_record(timestamp='not-a-time')]),
            json.dumps([_legacy_record(status='not-a-status')]),
        ]
        for index, document in enumerate(invalid_documents):
            with self.subTest(index=index):
                db_path, json_path = self._paths(f'invalid-{index}')
                json_path.write_text(document, encoding='utf-8')
                with self.assertRaises(Exception):
                    ExchangeHistory(str(db_path), str(json_path))
                self.assertTrue(json_path.exists(), '失败时不得把坏数据改名为已迁移')

    def test_unreadable_existing_json_fails_closed(self):
        db_path, json_path = self._paths('unreadable')
        json_path.write_text('[]', encoding='utf-8')
        with patch('builtins.open', side_effect=PermissionError('denied')):
            with self.assertRaises(PermissionError):
                ExchangeHistory(str(db_path), str(json_path))

    def test_empty_legacy_array_is_valid_and_renamed(self):
        db_path, json_path = self._paths('empty')
        json_path.write_text('[]', encoding='utf-8')
        db = ExchangeHistory(str(db_path), str(json_path))
        try:
            self.assertEqual(db.get_all_history(), [])
            self.assertFalse(json_path.exists())
            self.assertTrue(Path(str(json_path) + '.migrated').exists())
        finally:
            db._conn.close()

    def test_nonempty_sqlite_merges_unknown_and_resolvable_records(self):
        db_path, json_path = self._paths('merge')
        original = ExchangeHistory(str(db_path), '')
        original.create_exchange(101, 100, 10, 1000, 20)
        original._conn.close()
        records = [
            _legacy_record(
                tg_id=202, status='unknown', transaction_id='keep-transaction',
                stage='credit', detail='保留的核对说明',
            ),
            _legacy_record(tg_id=303, status='pending', transaction_id=None),
            _legacy_record(tg_id=404, status='success', transaction_id=None),
        ]
        json_path.write_text(json.dumps(records), encoding='utf-8')
        db = ExchangeHistory(str(db_path), str(json_path))
        try:
            self.assertEqual(len(db.get_all_history()), 4)
            unknown = db.get_unresolved_exchange(202)
            self.assertEqual(unknown['transaction_id'], 'keep-transaction')
            self.assertEqual(unknown['stage'], 'credit')
            self.assertEqual(unknown['detail'], '保留的核对说明')
            generated = db.get_unresolved_exchange(303)
            self.assertTrue(generated['transaction_id'].startswith('legacy_'))
            self.assertEqual(generated['stage'], 'legacy')
            self.assertIn('迁移', generated['detail'])
            self.assertIsNotNone(db.resolve_exchange('keep-transaction', 'success', '已核对'))
            self.assertIsNotNone(
                db.resolve_exchange(generated['transaction_id'], 'refunded', '已退款')
            )
            self.assertIsNone(db.get_unresolved_exchange(202))
            self.assertIsNone(db.get_unresolved_exchange(303))
            self.assertEqual(db.get_statistics(404)['total_exchanges'], 1)
        finally:
            db._conn.close()

    def test_restart_and_rename_failure_are_idempotent_and_adopt_null_rows(self):
        db_path, json_path = self._paths('repeat')
        records = [
            _legacy_record(tg_id=505, status='pending'),
            _legacy_record(tg_id=606, status='unknown'),
        ]
        json_path.write_text(json.dumps(records), encoding='utf-8')
        old = ExchangeHistory(str(db_path), '')
        # 模拟旧版本已迁入、但 transaction_id/stage/detail 全为 NULL 的记录。
        old._conn.execute(
            'INSERT INTO exchanges(tg_id, sutang_change, mitang_change, sutang_before,'
            ' sutang_after, mitang_before, mitang_after, timestamp, status)'
            ' VALUES(?,?,?,?,?,?,?,?,?)',
            (
                505, -100, 10, 1000, None, 20, None,
                '2026-01-02T03:04:05', 'pending',
            ),
        )
        old._conn.commit()
        old._conn.close()

        transaction_ids = []
        for _ in range(2):
            with patch('history.os.rename', side_effect=OSError('rename failed')):
                db = ExchangeHistory(str(db_path), str(json_path))
            try:
                self.assertEqual(len(db.get_all_history()), 2)
                transaction_ids.append({
                    row['tg_id']: row['transaction_id'] for row in db.get_all_history()
                })
                self.assertTrue(json_path.exists())
            finally:
                db._conn.close()
        self.assertEqual(transaction_ids[0], transaction_ids[1])
        self.assertTrue(all(value.startswith('legacy_') for value in transaction_ids[0].values()))

        db = ExchangeHistory(str(db_path), str(json_path))
        try:
            self.assertEqual(len(db.get_all_history()), 2)
            self.assertFalse(json_path.exists())
        finally:
            db._conn.close()
        reopened = ExchangeHistory(str(db_path), str(json_path))
        try:
            self.assertEqual(len(reopened.get_all_history()), 2)
        finally:
            reopened._conn.close()

    def test_migrated_backup_restores_null_unresolved_row_without_duplicate(self):
        db_path, json_path = self._paths('backup-only')
        self._seed_legacy_rows(db_path, [(808, 'pending', None, None, None)])
        backup_path = Path(str(json_path) + '.migrated')
        backup_path.write_text(
            json.dumps([_legacy_record(tg_id=808, status='pending')]), encoding='utf-8',
        )

        db = ExchangeHistory(str(db_path), str(json_path))
        try:
            self.assertFalse(json_path.exists())
            self.assertTrue(backup_path.exists(), '读取备份时不得再次 rename')
            self.assertEqual(len(db.get_all_history()), 1)
            restored = db.get_unresolved_exchange(808)
            transaction_id = restored['transaction_id']
            self.assertTrue(transaction_id.startswith('legacy_'))
            self.assertEqual(restored['stage'], 'legacy')
            self.assertIn('迁移', restored['detail'])
            self.assertIn('核对', restored['detail'])
        finally:
            db._conn.close()

        reopened = ExchangeHistory(str(db_path), str(json_path))
        try:
            self.assertEqual(len(reopened.get_all_history()), 1)
            restored = reopened.get_unresolved_exchange(808)
            self.assertEqual(restored['transaction_id'], transaction_id)
            resolved = reopened.resolve_exchange(transaction_id, 'failed', '已核对')
            self.assertEqual(resolved['status'], 'failed')
            self.assertIsNone(reopened.get_unresolved_exchange(808))
        finally:
            reopened._conn.close()

    def test_unresolved_database_rows_backfill_without_any_backup(self):
        db_path, json_path = self._paths('no-backup')
        self._seed_legacy_rows(db_path, [
            (808, 'pending', None, None, None),
            (909, 'unknown', '', '', ''),
            (1001, 'success', None, None, None),
        ])
        self.assertFalse(json_path.exists())
        self.assertFalse(Path(str(json_path) + '.migrated').exists())

        db = ExchangeHistory(str(db_path), str(json_path))
        try:
            self.assertEqual(len(db.get_all_history()), 3)
            null_row = db.get_user_history(808)[0]
            empty_row = db.get_user_history(909)[0]
            transaction_ids = {
                null_row['transaction_id'], empty_row['transaction_id'],
            }
            self.assertEqual(len(transaction_ids), 2)
            self.assertTrue(all(value.startswith('legacy_db_') for value in transaction_ids))
            for row in (null_row, empty_row):
                self.assertEqual(row['stage'], 'legacy')
                self.assertIn('回填', row['detail'])
                self.assertIn('核对', row['detail'])
            self.assertIsNone(db.get_user_history(1001)[0]['transaction_id'])
            self.assertEqual(db.get_statistics(1001)['total_exchanges'], 1)
        finally:
            db._conn.close()

        reopened = ExchangeHistory(str(db_path), str(json_path))
        try:
            self.assertEqual(len(reopened.get_all_history()), 3)
            self.assertEqual(
                {
                    reopened.get_user_history(808)[0]['transaction_id'],
                    reopened.get_user_history(909)[0]['transaction_id'],
                },
                transaction_ids,
            )
            for transaction_id, status in zip(transaction_ids, ('failed', 'refunded')):
                self.assertIsNotNone(reopened.resolve_exchange(transaction_id, status, '已核对'))
            self.assertIsNone(reopened.get_unresolved_exchange(808))
            self.assertIsNone(reopened.get_unresolved_exchange(909))
            self.assertIsNone(reopened.get_user_history(1001)[0]['transaction_id'])
        finally:
            reopened._conn.close()

    def test_disabled_legacy_path_never_reads_migrated_backup(self):
        db_path, _ = self._paths('disabled')
        self._seed_legacy_rows(db_path, [(1101, 'refund_failed', None, None, None)])
        checked_paths = []
        real_exists = os.path.exists

        def track_exists(path):
            checked_paths.append(path)
            return real_exists(path)

        with (
            patch('history.os.path.exists', side_effect=track_exists),
            patch('builtins.open', side_effect=AssertionError('disabled migration opened a file')),
        ):
            db = ExchangeHistory(str(db_path), '')
        try:
            self.assertNotIn('', checked_paths)
            self.assertNotIn('.migrated', checked_paths)
            row = db.get_unresolved_exchange(1101)
            self.assertTrue(row['transaction_id'].startswith('legacy_db_'))
            self.assertEqual(row['stage'], 'legacy')
            self.assertIn('回填', row['detail'])
        finally:
            db._conn.close()

    def test_true_old_sqlite_schema_is_altered_in_place(self):
        db_path, _ = self._paths('old-schema')
        conn = sqlite3.connect(db_path)
        try:
            conn.execute(
                'CREATE TABLE exchanges ('
                'id INTEGER PRIMARY KEY AUTOINCREMENT,'
                'tg_id INTEGER NOT NULL,'
                'sutang_change INTEGER NOT NULL,'
                'mitang_change INTEGER NOT NULL,'
                'sutang_before INTEGER, sutang_after INTEGER,'
                'mitang_before INTEGER, mitang_after INTEGER,'
                'timestamp TEXT NOT NULL, status TEXT NOT NULL)'
            )
            conn.execute(
                'INSERT INTO exchanges(tg_id, sutang_change, mitang_change, timestamp, status)'
                " VALUES(707,-100,10,'2026-01-01T00:00:00','success')"
            )
            conn.commit()
        finally:
            conn.close()
        db = ExchangeHistory(str(db_path), '')
        try:
            columns = {
                row['name'] for row in db._conn.execute('PRAGMA table_info(exchanges)')
            }
            self.assertTrue({'transaction_id', 'stage', 'detail'} <= columns)
            old_row = db.get_user_history(707)[0]
            self.assertIsNone(old_row['transaction_id'])
            self.assertEqual(db.get_statistics(707)['total_exchanges'], 1)
            transaction_id = db.create_exchange(707, 100, 10, 900, 20)
            self.assertTrue(transaction_id)
            self.assertEqual(len(db.get_all_history()), 2)
        finally:
            db._conn.close()


if __name__ == '__main__':
    unittest.main()
