# history.py
"""兑换历史存储:SQLite(标准库,单文件、带事务),替代原来的全量读写 JSON。

首次启动会自动把旧的 /app/data/exchange_history.json 迁移进来并改名为 .migrated。
写入用线程锁串行化,避免并发丢失记录。
"""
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
        self._migrate_legacy(legacy_json)
        logger.info("历史记录就绪(db=%s)", db_path)

    def _migrate_legacy(self, legacy_json: str) -> None:
        if not os.path.exists(legacy_json):
            return
        try:
            with open(legacy_json, encoding='utf-8') as f:
                records = json.load(f)
        except Exception as e:
            logger.error("读取旧 JSON 历史失败: %s", e)
            return
        if not isinstance(records, list) or not records:
            return
        with self._lock:
            n = self._conn.execute("SELECT COUNT(*) FROM exchanges").fetchone()[0]
            if n != 0:
                return
            for r in records:
                self._conn.execute(
                    "INSERT INTO exchanges(tg_id, sutang_change, mitang_change, sutang_before,"
                    " sutang_after, mitang_before, mitang_after, timestamp, status)"
                    " VALUES(?,?,?,?,?,?,?,?,?)",
                    (
                        r.get('tg_id'), r.get('sutang_change'), r.get('mitang_change'),
                        r.get('sutang_before'), r.get('sutang_after'),
                        r.get('mitang_before'), r.get('mitang_after'),
                        r.get('timestamp') or datetime.now().isoformat(),
                        r.get('status', 'success'),
                    ),
                )
            self._conn.commit()
            logger.info("已从旧 JSON 迁移 %d 条历史到 SQLite", len(records))
            try:
                os.rename(legacy_json, legacy_json + ".migrated")
            except Exception as e:
                logger.warning("重命名旧 JSON 失败: %s", e)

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
