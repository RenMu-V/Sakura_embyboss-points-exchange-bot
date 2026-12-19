"""兑换订单状态机与查询结果分类的离线测试。"""
import asyncio
import configparser
from datetime import datetime
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp

_data = tempfile.TemporaryDirectory()
os.environ['DATA_DIR'] = _data.name

# 模块初始化只读合成配置，不打开真实 config.ini。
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
    CreditAPIClient, CreditQueryResult, CreditQueryStatus, CreditUpdateResult,
    CreditUpdateStatus,
)
import credit_api
import db_simple
from history import ExchangeHistory
_config_read_patch.stop()


def tearDownModule():
    global_history = db_simple.history_db
    if global_history is not None:
        global_history._conn.close()
    _data.cleanup()


def _api_client(server_type='sutang'):
    """构造内存客户端，避免测试过程读取配置文件。"""
    client = CreditAPIClient.__new__(CreditAPIClient)
    client.server_type = server_type
    client.base_url = f'https://{server_type}.invalid'
    client.api_token = f'TEST_{server_type.upper()}_TOKEN'
    client.definite_failure_codes = frozenset()
    client.not_bound_codes = frozenset({404}) if server_type == 'sutang' else frozenset()
    client._session = None
    return client


class QueryClassificationTests(unittest.IsolatedAsyncioTestCase):
    async def _query(self, payload=None, http_status=200, exception=None,
                     json_exception=None, server_type='sutang'):
        client = _api_client(server_type)
        response = AsyncMock()
        response.status = http_status
        response.json.return_value = payload
        if json_exception is not None:
            response.json.side_effect = json_exception
        session = MagicMock()
        session.get.return_value.__aenter__.return_value = response
        if exception is not None:
            session.get.return_value.__aenter__.side_effect = exception
        with patch.object(client, '_session_or_create', return_value=session):
            result = await client.get_user_credit(321)
        return result

    def test_not_bound_codes_are_loaded_from_optional_configuration(self):
        with tempfile.TemporaryDirectory() as directory:
            config_path = Path(directory) / 'synthetic.ini'
            config_path.write_text(
                '[api_sutang]\nbase_url=https://sutang.invalid\napi_token=TEST_TOKEN\n'
                'definite_failure_codes=\nnot_bound_codes=404, 422\n',
                encoding='utf-8',
            )
            with patch.object(credit_api, '_CONFIG_PATH', str(config_path)):
                client = CreditAPIClient('sutang')
        self.assertEqual(client.not_bound_codes, frozenset({404, 422}))

    async def test_ok_and_configured_not_bound(self):
        result = await self._query({'code': 200, 'data': {'iv': 17}})
        self.assertEqual(result, CreditQueryResult(CreditQueryStatus.OK, credit=17))
        result = await self._query({'code': 404, 'message': 'not registered'})
        self.assertIs(result.status, CreditQueryStatus.NOT_BOUND)
        self.assertIn('not registered', result.reason)

    async def test_unavailable_transport_and_http(self):
        for http_status, exception in (
            (503, None),
            (200, asyncio.TimeoutError()),
            (200, aiohttp.ClientConnectorError(MagicMock(), OSError('offline'))),
            (200, aiohttp.ServerDisconnectedError()),
        ):
            with self.subTest(http_status=http_status, exception=type(exception).__name__ if exception else None):
                result = await self._query(
                    {'code': 200, 'data': {'iv': 1}}, http_status=http_status, exception=exception,
                )
                self.assertIs(result.status, CreditQueryStatus.UNAVAILABLE)
        interrupted_body = await self._query(json_exception=aiohttp.ServerDisconnectedError())
        self.assertIs(interrupted_body.status, CreditQueryStatus.UNAVAILABLE)

    async def test_invalid_response_shapes_and_values(self):
        cases = [
            {'code': 200, 'data': {'iv': '3'}},
            {'code': 200, 'data': {'iv': -1}},
            {'code': 200, 'data': {'iv': True}},
            {'code': 200, 'data': {}},
            {'code': '200', 'data': {'iv': 3}},
            {'code': True, 'data': {'iv': 3}},
            {'code': 403, 'message': 'rejected'},
            [],
        ]
        for payload in cases:
            with self.subTest(payload=payload):
                result = await self._query(payload)
                self.assertIs(result.status, CreditQueryStatus.INVALID)
        invalid_json = await self._query(exception=ValueError('bad json'))
        self.assertIs(invalid_json.status, CreditQueryStatus.INVALID)

    async def test_invalid_reason_does_not_expose_token(self):
        token = 'TEST_SUTANG_TOKEN'
        result = await self._query({'code': 403, 'message': f'rejected {token}'})
        self.assertIn('业务码 403', result.reason)
        self.assertNotIn(token, result.reason)


class OrderTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = ExchangeHistory(str(Path(self.tmp.name) / 'orders.db'), '')
        self.sutang = AsyncMock()
        self.mitang = AsyncMock()
        self.sutang.get_user_credit.return_value = CreditQueryResult(CreditQueryStatus.OK, credit=5000)
        self.mitang.get_user_credit.return_value = CreditQueryResult(CreditQueryStatus.OK, credit=25)
        self.sutang.update_user_credit.return_value = CreditUpdateResult(CreditUpdateStatus.SUCCESS)
        self.mitang.update_user_credit.return_value = CreditUpdateResult(CreditUpdateStatus.SUCCESS)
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

    async def _new_order(self, tg_id=101, amount=100, rate=10):
        order_id, error = await db_simple.create_order(tg_id, amount, rate)
        self.assertEqual(error, '')
        self.assertRegex(order_id, r'^[0-9a-f]{32}$')
        return order_id

    async def test_same_order_can_only_be_submitted_once(self):
        order_id = await self._new_order()
        first = await db_simple.perform_exchange(101, order_id)
        self.assertTrue(first[0])
        query_counts = (self.sutang.get_user_credit.await_count, self.mitang.get_user_credit.await_count)
        write_counts = (self.sutang.update_user_credit.await_count, self.mitang.update_user_credit.await_count)
        second = await db_simple.perform_exchange(101, order_id)
        self.assertEqual(second, (False, db_simple.INVALID_ORDER_MESSAGE))
        self.assertEqual(query_counts, (self.sutang.get_user_credit.await_count, self.mitang.get_user_credit.await_count))
        self.assertEqual(write_counts, (self.sutang.update_user_credit.await_count, self.mitang.update_user_credit.await_count))
        self.assertEqual(self.db.get_order(order_id)['status'], 'done')

    async def test_new_order_expires_after_ten_minutes(self):
        order_id = await self._new_order(tg_id=105)
        order = self.db.get_order(order_id)
        created_at = datetime.fromisoformat(order['created_at'])
        expires_at = datetime.fromisoformat(order['expires_at'])
        self.assertEqual((expires_at - created_at).total_seconds(), 600)

    async def test_concurrent_confirmation_runs_one_write_flow(self):
        order_id = await self._new_order()

        async def slow_success(tg_id, delta):
            await asyncio.sleep(0.01)
            return CreditUpdateResult(CreditUpdateStatus.SUCCESS)

        self.sutang.update_user_credit.side_effect = slow_success
        self.mitang.update_user_credit.side_effect = slow_success
        results = await asyncio.gather(
            db_simple.perform_exchange(101, order_id),
            db_simple.perform_exchange(101, order_id),
        )
        self.assertEqual(sum(1 for success, _ in results if success), 1)
        self.assertEqual(self.sutang.update_user_credit.await_count, 1)
        self.assertEqual(self.mitang.update_user_credit.await_count, 1)

    async def test_wrong_user_cancelled_expired_and_missing_orders_do_not_query(self):
        owned_order = await self._new_order(tg_id=111)
        cancelled_order = await self._new_order(tg_id=112)
        self.assertTrue(await db_simple.cancel_order(112, cancelled_order))
        expired_order = await self._new_order(tg_id=113)
        with self.db._lock, self.db._conn:
            self.db._conn.execute(
                "UPDATE exchange_orders SET expires_at='2000-01-01T00:00:00' WHERE order_id=?",
                (expired_order,),
            )

        for user_id, order_id in (
            (999, owned_order), (112, cancelled_order), (113, expired_order), (114, 'missing-order'),
        ):
            with self.subTest(user_id=user_id, order_id=order_id):
                result = await db_simple.perform_exchange(user_id, order_id)
                self.assertEqual(result, (False, db_simple.INVALID_ORDER_MESSAGE))
        self.sutang.get_user_credit.assert_not_awaited()
        self.mitang.get_user_credit.assert_not_awaited()
        self.sutang.update_user_credit.assert_not_awaited()
        self.mitang.update_user_credit.assert_not_awaited()

    async def test_amount_and_rate_are_taken_from_order(self):
        order_id = await self._new_order(tg_id=121, amount=500, rate=25)
        success, _ = await db_simple.perform_exchange(121, order_id)
        self.assertTrue(success)
        self.sutang.update_user_credit.assert_awaited_once_with(121, -500)
        self.mitang.update_user_credit.assert_awaited_once_with(121, 20)
        row = self.db.get_user_history(121)[0]
        self.assertEqual((row['sutang_change'], row['mitang_change']), (-500, 20))

    async def test_create_order_validates_business_limits(self):
        for amount, rate in ((100, 0), (0, 10), (101, 10), (1_000_010, 10)):
            with self.subTest(amount=amount, rate=rate):
                order_id, message = await db_simple.create_order(131, amount, rate)
                self.assertIsNone(order_id)
                self.assertTrue(message)
        with self.db._lock:
            count = self.db._conn.execute('SELECT COUNT(*) FROM exchange_orders').fetchone()[0]
        self.assertEqual(count, 0)

    async def test_unavailable_or_invalid_queries_never_write(self):
        failure_statuses = (CreditQueryStatus.UNAVAILABLE, CreditQueryStatus.INVALID)
        case_number = 0
        for server in ('sutang', 'mitang'):
            for status in failure_statuses:
                with self.subTest(server=server, status=status):
                    self.sutang.get_user_credit.reset_mock()
                    self.mitang.get_user_credit.reset_mock()
                    self.sutang.update_user_credit.reset_mock()
                    self.mitang.update_user_credit.reset_mock()
                    good = CreditQueryResult(CreditQueryStatus.OK, credit=5000)
                    bad = CreditQueryResult(status, reason='offline or malformed')
                    self.sutang.get_user_credit.return_value = bad if server == 'sutang' else good
                    self.mitang.get_user_credit.return_value = bad if server == 'mitang' else good
                    user_id = 140 + case_number
                    case_number += 1
                    order_id = await self._new_order(tg_id=user_id)
                    result = await db_simple.perform_exchange(user_id, order_id)
                    self.assertFalse(result[0])
                    self.sutang.update_user_credit.assert_not_awaited()
                    self.mitang.update_user_credit.assert_not_awaited()

    async def test_not_bound_keeps_existing_message_and_never_writes(self):
        self.sutang.get_user_credit.return_value = CreditQueryResult(CreditQueryStatus.NOT_BOUND)
        order_id = await self._new_order(tg_id=170)
        success, message = await db_simple.perform_exchange(170, order_id)
        self.assertFalse(success)
        self.assertIn('尚未在酥糖服注册或绑定TG账号', message)
        self.sutang.update_user_credit.assert_not_awaited()
        self.mitang.update_user_credit.assert_not_awaited()


if __name__ == '__main__':
    unittest.main()
