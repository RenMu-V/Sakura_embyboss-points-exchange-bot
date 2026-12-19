# history.py
"""兑换历史存储:SQLite(标准库,单文件、带事务),替代原来的全量读写 JSON。

首次启动会自动把旧的 /app/data/exchange_history.json 迁移进来并改名为 .migrated。
写入用线程锁串行化,避免并发丢失记录。
"""
import hashlib
import json
import logging
import os
import sqlite3
import threading
from uuid import uuid4
from datetime import datetime, timedelta
from typing import Dict, List, Optional

logger = logging.getLogger(__name__)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS exchanges (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    tg_id INTEGER NOT NULL,
    sutang_change INTEGER NOT NULL,
    mitang_change INTEGER NOT NULL,
    sutang_before INTEGER,
    sutang_after INTEGER,
    mitang_before INTEGER,
    mitang_after INTEGER,
    timestamp TEXT NOT NULL,
    status TEXT NOT NULL,
    transaction_id TEXT,
    stage TEXT,
    detail TEXT
)
"""

_ORDERS_SCHEMA = """
CREATE TABLE IF NOT EXISTS exchange_orders (
    order_id TEXT PRIMARY KEY,
    tg_id INTEGER NOT NULL,
    amount INTEGER NOT NULL,
    amount_added INTEGER NOT NULL,
    rate INTEGER NOT NULL,
    status TEXT NOT NULL,
    transaction_id TEXT,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL
)
"""

# 需要管理员核对的状态；这些记录会阻止该用户再次兑换。
_UNRESOLVED_STATUSES = ('pending', 'unknown', 'refund_failed')
# 管理员可手动终态。
_RESOLVABLE_STATUSES = ('success', 'failed', 'refunded', 'resolved')


class ExchangeHistory:
    def __init__(self, db_path: str = "/app/data/exchange_history.db",
                 legacy_json: str = "/app/data/exchange_history.json"):
        self.db_path = db_path
        self._lock = threading.Lock()
        os.makedirs(os.path.dirname(db_path), exist_ok=True)
        self._conn = sqlite3.connect(db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute(_SCHEMA)
            self._conn.execute(_ORDERS_SCHEMA)
            columns = {row['name'] for row in self._conn.execute('PRAGMA table_info(exchanges)')}
            for name in ('transaction_id', 'stage', 'detail'):
                if name not in columns:
                    self._conn.execute(f'ALTER TABLE exchanges ADD COLUMN {name} TEXT')
            self._conn.execute('CREATE UNIQUE INDEX IF NOT EXISTS exchanges_transaction_id ON exchanges(transaction_id)')
            self._conn.commit()
        try:
            self._migrate_legacy(legacy_json)
            self._backfill_unresolved_legacy_rows()
        except Exception:
            self._conn.close()
            raise
        logger.info("历史记录就绪(db=%s)", db_path)

    @staticmethod
    def _normalize_legacy_record(record, index: int) -> Dict:
        """校验并补全旧记录；任何可疑数据都必须阻止兑换存储启动。"""
        if not isinstance(record, dict):
            raise ValueError(f'旧 JSON 第 {index} 条记录不是对象')

        def integer(name: str, optional: bool = False):
            value = record.get(name)
            if optional and value is None:
                return None
            if type(value) is not int:
                raise ValueError(f'旧 JSON 第 {index} 条记录的 {name} 无效')
            return value

        tg_id = integer('tg_id')
        if tg_id <= 0:
            raise ValueError(f'旧 JSON 第 {index} 条记录的 tg_id 无效')
        values = {
            'tg_id': tg_id,
            'sutang_change': integer('sutang_change'),
            'mitang_change': integer('mitang_change'),
            'sutang_before': integer('sutang_before', optional=True),
            'sutang_after': integer('sutang_after', optional=True),
            'mitang_before': integer('mitang_before', optional=True),
            'mitang_after': integer('mitang_after', optional=True),
        }
        timestamp = record.get('timestamp')
        if not isinstance(timestamp, str) or not timestamp.strip():
            raise ValueError(f'旧 JSON 第 {index} 条记录的 timestamp 无效')
        try:
            datetime.fromisoformat(timestamp)
        except (TypeError, ValueError) as e:
            raise ValueError(f'旧 JSON 第 {index} 条记录的 timestamp 无效') from e
        status = record.get('status')
        valid_statuses = set(_UNRESOLVED_STATUSES + _RESOLVABLE_STATUSES)
        if status not in valid_statuses:
            raise ValueError(f'旧 JSON 第 {index} 条记录的 status 无效')

        transaction_id = record.get('transaction_id')
        if transaction_id is not None and not isinstance(transaction_id, str):
            raise ValueError(f'旧 JSON 第 {index} 条记录的 transaction_id 无效')
        if not transaction_id:
            canonical = json.dumps(
                {'index': index, 'record': record},
                ensure_ascii=False, sort_keys=True, separators=(',', ':'),
            ).encode('utf-8')
            transaction_id = 'legacy_' + hashlib.sha256(canonical).hexdigest()

        stage = record.get('stage')
        detail = record.get('detail')
        if stage is not None and not isinstance(stage, str):
            raise ValueError(f'旧 JSON 第 {index} 条记录的 stage 无效')
        if detail is not None and not isinstance(detail, str):
            raise ValueError(f'旧 JSON 第 {index} 条记录的 detail 无效')
        values.update({
            'timestamp': timestamp,
            'status': status,
            'transaction_id': transaction_id,
            'stage': stage or 'legacy',
            'detail': detail or (
                '旧 JSON 未决流水迁移，请管理员核对远端结果。'
                if status in _UNRESOLVED_STATUSES else '旧 JSON 历史记录迁移。'
            ),
        })
        return values

    def _migrate_legacy(self, legacy_json: str) -> None:
        if not legacy_json:
            # 空路径明确禁用文件迁移，不能误读当前目录下的 .migrated。
            return
        source = legacy_json
        should_rename = os.path.exists(legacy_json)
        if not should_rename:
            source = legacy_json + '.migrated'
            if not os.path.exists(source):
                return
        # 读取、JSON 解析和结构校验失败均向上抛出，由模块入口 fail-closed。
        with open(source, encoding='utf-8') as f:
            records = json.load(f)
        if not isinstance(records, list):
            raise ValueError('旧 JSON 历史根结构必须是数组')
        normalized = [
            self._normalize_legacy_record(record, index)
            for index, record in enumerate(records)
        ]

        # 稳定 transaction_id + 唯一索引保证重复启动幂等；旧版已迁移的 NULL
        # transaction_id 记录按原字段认领，避免 rename 失败后再次插入。
        with self._lock, self._conn:
            for values in normalized:
                transaction_id = values['transaction_id']
                exists = self._conn.execute(
                    'SELECT id FROM exchanges WHERE transaction_id=?', (transaction_id,),
                ).fetchone()
                if exists is not None:
                    continue
                legacy_row = self._conn.execute(
                    'SELECT id FROM exchanges'
                    ' WHERE (transaction_id IS NULL OR transaction_id=\'\')'
                    ' AND tg_id=? AND sutang_change=? AND mitang_change=?'
                    ' AND sutang_before IS ? AND sutang_after IS ?'
                    ' AND mitang_before IS ? AND mitang_after IS ?'
                    ' AND timestamp=? AND status=? ORDER BY id LIMIT 1',
                    (
                        values['tg_id'], values['sutang_change'], values['mitang_change'],
                        values['sutang_before'], values['sutang_after'],
                        values['mitang_before'], values['mitang_after'],
                        values['timestamp'], values['status'],
                    ),
                ).fetchone()
                if legacy_row is not None:
                    self._conn.execute(
                        'UPDATE exchanges SET transaction_id=?, stage=?, detail=?'
                        " WHERE id=? AND (transaction_id IS NULL OR transaction_id='')",
                        (
                            transaction_id, values['stage'], values['detail'],
                            legacy_row['id'],
                        ),
                    )
                    continue
                self._conn.execute(
                    'INSERT OR IGNORE INTO exchanges(tg_id, sutang_change, mitang_change,'
                    ' sutang_before, sutang_after, mitang_before, mitang_after, timestamp,'
                    ' status, transaction_id, stage, detail) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)',
                    (
                        values['tg_id'], values['sutang_change'], values['mitang_change'],
                        values['sutang_before'], values['sutang_after'],
                        values['mitang_before'], values['mitang_after'],
                        values['timestamp'], values['status'], transaction_id,
                        values['stage'], values['detail'],
                    ),
                )
        logger.info("已幂等合并 %d 条旧 JSON 历史到 SQLite", len(normalized))
        if should_rename:
            try:
                os.rename(legacy_json, legacy_json + ".migrated")
            except Exception as e:
                # 已提交的数据仍可安全启动；下次启动会按 transaction_id 去重。
                logger.warning("重命名旧 JSON 失败: %s", e)

    def _backfill_unresolved_legacy_rows(self) -> None:
        """为旧版已迁入 SQLite、但无法 resolve 的未决行补齐稳定核对字段。"""
        with self._lock, self._conn:
            rows = self._conn.execute(
                'SELECT * FROM exchanges WHERE status IN (?,?,?)'
                " AND (transaction_id IS NULL OR transaction_id='') ORDER BY id",
                _UNRESOLVED_STATUSES,
            ).fetchall()
            for row in rows:
                row_content = {name: row[name] for name in row.keys() if name != 'id'}
                canonical = json.dumps(
                    {'id': row['id'], 'row': row_content},
                    ensure_ascii=False, sort_keys=True, separators=(',', ':'), default=repr,
                ).encode('utf-8')
                transaction_id = 'legacy_db_' + hashlib.sha256(canonical).hexdigest()
                cursor = self._conn.execute(
                    'UPDATE exchanges SET transaction_id=?, stage=?, detail=?'
                    " WHERE id=? AND status IN (?,?,?)"
                    " AND (transaction_id IS NULL OR transaction_id='')",
                    (
                        transaction_id,
                        row['stage'] or 'legacy',
                        row['detail'] or '旧 SQLite 未决流水回填，请管理员核对远端结果。',
                        row['id'], *_UNRESOLVED_STATUSES,
                    ),
                )
                if cursor.rowcount != 1:
                    raise RuntimeError('回填旧未决流水失败')
        if rows:
            logger.info("已回填 %d 条旧 SQLite 未决流水的核对字段", len(rows))

    def create_order(self, tg_id: int, amount: int, rate: int, ttl_seconds: int = 600) -> str:
        """创建待确认订单，金额与兑换比例在此固定。"""
        order_id = uuid4().hex
        now = datetime.now()
        created_at = now.isoformat()
        expires_at = (now + timedelta(seconds=ttl_seconds)).isoformat()
        amount_added = amount // rate
        with self._lock, self._conn:
            self._conn.execute(
                'INSERT INTO exchange_orders(order_id, tg_id, amount, amount_added, rate, status,'
                ' transaction_id, created_at, expires_at) VALUES(?,?,?,?,?,?,?,?,?)',
                (order_id, tg_id, amount, amount_added, rate, 'created', None, created_at, expires_at),
            )
        return order_id

    def claim_order(self, order_id: str, tg_id: int) -> Optional[Dict]:
        """仅一次领取未过期且属于该用户的订单。"""
        now = datetime.now().isoformat()
        with self._lock, self._conn:
            cursor = self._conn.execute(
                "UPDATE exchange_orders SET status='executing'"
                " WHERE order_id=? AND tg_id=? AND status='created' AND expires_at>?",
                (order_id, tg_id, now),
            )
            if cursor.rowcount != 1:
                return None
            row = self._conn.execute(
                'SELECT * FROM exchange_orders WHERE order_id=?', (order_id,),
            ).fetchone()
        return dict(row) if row else None

    def finish_order(self, order_id: str, transaction_id: Optional[str]) -> None:
        with self._lock, self._conn:
            cursor = self._conn.execute(
                "UPDATE exchange_orders SET status='done', transaction_id=?"
                " WHERE order_id=? AND status='executing'",
                (transaction_id, order_id),
            )
            if cursor.rowcount != 1:
                raise RuntimeError('待完成订单不存在或状态已变化')

    def cancel_order(self, order_id: str, tg_id: int) -> bool:
        with self._lock, self._conn:
            cursor = self._conn.execute(
                "UPDATE exchange_orders SET status='cancelled'"
                " WHERE order_id=? AND tg_id=? AND status='created'",
                (order_id, tg_id),
            )
        return cursor.rowcount == 1

    def get_order(self, order_id: str) -> Optional[Dict]:
        with self._lock:
            row = self._conn.execute(
                'SELECT * FROM exchange_orders WHERE order_id=?', (order_id,),
            ).fetchone()
        return dict(row) if row else None

    def record_exchange(self, tg_id: int, sutang_change: int, mitang_change: int,
                        sutang_before: int = None, sutang_after: int = None,
                        mitang_before: int = None, mitang_after: int = None,
                        status: str = 'success') -> None:
        try:
            with self._lock:
                self._conn.execute(
                    "INSERT INTO exchanges(tg_id, sutang_change, mitang_change, sutang_before,"
                    " sutang_after, mitang_before, mitang_after, timestamp, status)"
                    " VALUES(?,?,?,?,?,?,?,?,?)",
                    (tg_id, sutang_change, mitang_change, sutang_before, sutang_after,
                     mitang_before, mitang_after, datetime.now().isoformat(), status),
                )
                self._conn.commit()
        except Exception as e:
            logger.error("记录兑换历史失败: %s", e)

    def create_exchange(self, tg_id: int, amount: int, amount_added: int,
                        sutang_before: int, mitang_before: int) -> str:
        transaction_id = uuid4().hex
        with self._lock, self._conn:
            self._conn.execute(
                'INSERT INTO exchanges(tg_id, sutang_change, mitang_change, sutang_before,'
                ' mitang_before, timestamp, status, transaction_id, stage, detail)'
                ' VALUES(?,?,?,?,?,?,?,?,?,?)',
                (tg_id, -amount, amount_added, sutang_before, mitang_before,
                 datetime.now().isoformat(), 'pending', transaction_id, 'debit', '准备扣款'),
            )
        return transaction_id

    def update_exchange(self, transaction_id: str, status: str, stage: str,
                        detail: str, sutang_after=None, mitang_after=None) -> None:
        with self._lock, self._conn:
            cursor = self._conn.execute(
                'UPDATE exchanges SET status=?, stage=?, detail=?, sutang_after=?, mitang_after=?'
                ' WHERE transaction_id=?',
                (status, stage, detail, sutang_after, mitang_after, transaction_id),
            )
            if cursor.rowcount != 1:
                raise RuntimeError('兑换记录不存在')

    def complete_exchange_and_order(self, transaction_id: str, order_id: str,
                                    status: str, stage: str, detail: str,
                                    sutang_after=None, mitang_after=None) -> None:
        """原子保存兑换终态并完成 executing 订单，任一方失败则整体回滚。"""
        with self._lock, self._conn:
            exchange_cursor = self._conn.execute(
                'UPDATE exchanges SET status=?, stage=?, detail=?, sutang_after=?, mitang_after=?'
                ' WHERE transaction_id=?',
                (status, stage, detail, sutang_after, mitang_after, transaction_id),
            )
            if exchange_cursor.rowcount != 1:
                raise RuntimeError('兑换记录不存在')
            order_cursor = self._conn.execute(
                "UPDATE exchange_orders SET status='done', transaction_id=?"
                " WHERE order_id=? AND status='executing'",
                (transaction_id, order_id),
            )
            if order_cursor.rowcount != 1:
                raise RuntimeError('待完成订单不存在或状态已变化')

    def get_unresolved_exchange(self, tg_id: int) -> Optional[Dict]:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM exchanges WHERE tg_id=? AND status IN ('pending', 'unknown', 'refund_failed')"
                ' ORDER BY id DESC LIMIT 1', (tg_id,),
            ).fetchone()
        return dict(row) if row else None

    def get_unresolved_exchanges(self, limit: int = 20) -> List[Dict]:
        """所有待核对记录，供管理员处理。"""
        with self._lock:
            rows = self._conn.execute(
                'SELECT * FROM exchanges WHERE status IN (?,?,?) ORDER BY id DESC LIMIT ?',
                (*_UNRESOLVED_STATUSES, limit),
            ).fetchall()
        return [dict(r) for r in rows]

    def resolve_exchange(self, transaction_id: str, status: str, detail: str = '') -> Optional[Dict]:
        """把待核对记录标记为终态；返回更新后的记录，None 表示不存在或已处理。"""
        if status not in _RESOLVABLE_STATUSES:
            raise ValueError(f'status 必须是 {"/".join(_RESOLVABLE_STATUSES)}')
        with self._lock, self._conn:
            row = self._conn.execute(
                'SELECT * FROM exchanges WHERE transaction_id=? AND status IN (?,?,?)',
                (transaction_id, *_UNRESOLVED_STATUSES),
            ).fetchone()
            if row is None:
                return None
            self._conn.execute(
                'UPDATE exchanges SET status=?, detail=? WHERE transaction_id=?'
                " AND status IN (?,?,?)",
                (status, detail or f'管理员标记为 {status}', transaction_id, *_UNRESOLVED_STATUSES),
            )
            updated = dict(row)
            updated['status'] = status
            updated['detail'] = detail or f'管理员标记为 {status}'
            return updated

    def get_user_history(self, tg_id: int, limit: int = 10) -> List[Dict]:
        try:
            with self._lock:
                rows = self._conn.execute(
                    "SELECT * FROM exchanges WHERE tg_id=? ORDER BY id DESC LIMIT ?",
                    (tg_id, limit),
                ).fetchall()
            return [dict(r) for r in rows]
        except Exception as e:
            logger.error("获取用户历史失败: %s", e)
            return []

    def get_all_history(self, limit: int = 50) -> List[Dict]:
        try:
            with self._lock:
                rows = self._conn.execute(
                    "SELECT * FROM exchanges ORDER BY id DESC LIMIT ?", (limit,),
                ).fetchall()
            return [dict(r) for r in rows]
        except Exception as e:
            logger.error("获取所有历史失败: %s", e)
            return []

    def get_statistics(self, tg_id: int = None) -> Dict:
        try:
            with self._lock:
                if tg_id:
                    row = self._conn.execute(
                        "SELECT COUNT(*) AS n, COALESCE(SUM(sutang_change),0) AS s,"
                        " COALESCE(SUM(mitang_change),0) AS m"
                        " FROM exchanges WHERE tg_id=? AND status='success'", (tg_id,),
                    ).fetchone()
                else:
                    row = self._conn.execute(
                        "SELECT COUNT(*) AS n, COALESCE(SUM(sutang_change),0) AS s,"
                        " COALESCE(SUM(mitang_change),0) AS m"
                        " FROM exchanges WHERE status='success'",
                    ).fetchone()
            return {
                'daily_stats': [],
                'total_exchanges': row['n'],
                'total_sutang': row['s'],
                'total_mitang': row['m'],
            }
        except Exception as e:
            logger.error("获取统计信息失败: %s", e)
            return {'daily_stats': [], 'total_exchanges': 0, 'total_sutang': 0, 'total_mitang': 0}

    def get_overall_stats(self) -> Dict:
        """全局总览:总次数 / 参与人数 / 累计酥值(负)/ 累计蜜糖值。"""
        try:
            with self._lock:
                row = self._conn.execute(
                    "SELECT SUM(CASE WHEN status='success' THEN 1 ELSE 0 END) AS n,"
                    " COUNT(DISTINCT CASE WHEN status='success' THEN tg_id END) AS users,"
                    " COALESCE(SUM(CASE WHEN status='success' THEN sutang_change ELSE 0 END),0) AS s,"
                    " COALESCE(SUM(CASE WHEN status='success' THEN mitang_change ELSE 0 END),0) AS m"
                    " FROM exchanges"
                ).fetchone()
            return {
                'total_exchanges': row['n'] or 0,
                'unique_users': row['users'] or 0,
                'total_sutang': row['s'],
                'total_mitang': row['m'],
            }
        except Exception as e:
            logger.error("获取总览统计失败: %s", e)
            return {'total_exchanges': 0, 'unique_users': 0, 'total_sutang': 0, 'total_mitang': 0}

    def get_top_users(self, limit: int = 20) -> List[Dict]:
        """按兑换酥值量排序的用户汇总(sutang_change 为负,故 ORDER BY s ASC)。"""
        try:
            with self._lock:
                rows = self._conn.execute(
                    "SELECT tg_id, COUNT(*) AS cnt,"
                    " COALESCE(SUM(CASE WHEN status='success' THEN sutang_change ELSE 0 END),0) AS s,"
                    " COALESCE(SUM(CASE WHEN status='success' THEN mitang_change ELSE 0 END),0) AS m"
                    " FROM exchanges WHERE status='success' GROUP BY tg_id ORDER BY s ASC LIMIT ?",
                    (limit,),
                ).fetchall()
            return [dict(r) for r in rows]
        except Exception as e:
            logger.error("获取用户汇总失败: %s", e)
            return []


import os as _os

_data_dir = _os.environ.get("DATA_DIR", "/app/data")
try:
    history_db = ExchangeHistory(
        db_path=_os.path.join(_data_dir, "exchange_history.db"),
        legacy_json=_os.path.join(_data_dir, "exchange_history.json"),
    )
except Exception as e:
    logger.error("历史记录模块初始化失败: %s", e)
    history_db = None
