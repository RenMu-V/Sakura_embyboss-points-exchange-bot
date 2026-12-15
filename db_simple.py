# db_simple.py
"""积分兑换核心逻辑(API 模式)。

资金安全:
- 每用户一把 asyncio 锁:同一进程内串行化同一用户的兑换。
- 兑换数量必须是 rate 的整数倍(拒绝余数被吞)。
- 仅在蜜糖服明确未加款时退款；未知结果持久化并交由管理员核对。
"""
import asyncio
import logging
from typing import Optional, Tuple

from credit_api import sutang_api, mitang_api, CreditUpdateStatus
from history import history_db

logger = logging.getLogger(__name__)

_user_locks: dict = {}
_locks_guard = asyncio.Lock()


class ExchangeReviewRequired(RuntimeError):
    def __init__(self, transaction_id: str, stage: str, detail: str):
        self.transaction_id = transaction_id
        self.stage = stage
        super().__init__(f'交易编号：{transaction_id}；阶段：{stage}；{detail}')


async def _lock_for(tg_id: int) -> asyncio.Lock:
    async with _locks_guard:
        lock = _user_locks.get(tg_id)
        if lock is None:
            lock = asyncio.Lock()
            _user_locks[tg_id] = lock
        return lock


async def get_user_points(tg_id: int) -> Tuple[Optional[int], Optional[int]]:
    """并行查询两个服的积分;任一侧异常按 None 处理(未绑定/失败)。"""
    try:
        results = await asyncio.gather(
            sutang_api.get_user_credit(tg_id),
            mitang_api.get_user_credit(tg_id),
            return_exceptions=True,
        )
        sutang, mitang = results
        if isinstance(sutang, Exception):
            logger.error("酥糖服查询积分异常: %s", sutang)
            sutang = None
        if isinstance(mitang, Exception):
            logger.error("蜜糖服查询积分异常: %s", mitang)
            mitang = None
        return sutang, mitang
    except Exception as e:
        logger.error("查询积分出错: %s", e)
        return None, None


async def perform_exchange(tg_id: int, sutang_to_exchange: int, rate: int) -> Tuple[bool, str]:
    if rate <= 0:
        return False, "❌ 兑换比例配置错误，请联系管理员。"
    if sutang_to_exchange <= 0:
        return False, "❌ 兑换数量必须是正整数。"
    if sutang_to_exchange % rate != 0:
        return False, f"❌ 兑换数量必须是 {rate} 的整数倍。"
    mitang_to_add = sutang_to_exchange // rate
    if mitang_to_add <= 0:
        return False, f"❌ 至少需要 {rate} 酥值才能兑换 1 蜜糖值。"

    lock = await _lock_for(tg_id)
    async with lock:
        if history_db is None:
            return False, '❌ 交易存储不可用，兑换暂停，请联系管理员。'
        unresolved = history_db.get_unresolved_exchange(tg_id)
        if unresolved:
            raise ExchangeReviewRequired(
                unresolved['transaction_id'], unresolved['stage'],
                '已有兑换尚未核对，已阻止再次兑换。',
            )
        sutang_before, mitang_before = await get_user_points(tg_id)
        if sutang_before is None:
            return False, "❌ 您尚未在酥糖服注册或绑定TG账号。"
        if mitang_before is None:
            return False, "❌ 您尚未在蜜糖服注册或绑定TG账号。"
        if sutang_before < sutang_to_exchange:
            return False, f"❌ 酥值不足。当前: {sutang_before}，尝试兑换: {sutang_to_exchange}"

        transaction_id = history_db.create_exchange(
            tg_id, sutang_to_exchange, mitang_to_add, sutang_before, mitang_before,
        )
        stage = 'debit'
        try:
            debit = await sutang_api.update_user_credit(tg_id, -sutang_to_exchange)
            if debit.status is CreditUpdateStatus.UNKNOWN:
                history_db.update_exchange(transaction_id, 'unknown', stage, debit.reason)
                raise ExchangeReviewRequired(transaction_id, stage, debit.reason)
            if debit.status is CreditUpdateStatus.FAILED:
                history_db.update_exchange(transaction_id, 'failed', stage, debit.reason,
                                           sutang_before, mitang_before)
                return False, '❌ 扣除酥值失败，本次未扣款，请稍后重试。'

            stage = 'credit'
            history_db.update_exchange(transaction_id, 'pending', stage, '扣款已成功，准备加款')
            credit = await mitang_api.update_user_credit(tg_id, mitang_to_add)
            if credit.status is CreditUpdateStatus.UNKNOWN:
                history_db.update_exchange(transaction_id, 'unknown', stage, credit.reason)
                raise ExchangeReviewRequired(transaction_id, stage, credit.reason)
            if credit.status is CreditUpdateStatus.FAILED:
                stage = 'refund'
                history_db.update_exchange(transaction_id, 'pending', stage,
                                           f'加款明确失败，准备退款：{credit.reason}')
                refund = await sutang_api.update_user_credit(tg_id, sutang_to_exchange)
                if refund.status is CreditUpdateStatus.SUCCESS:
                    history_db.update_exchange(transaction_id, 'refunded', stage, '已退款',
                                               sutang_before, mitang_before)
                    return False, '❌ 增加蜜糖值失败，已退回酥值。'
                status = 'unknown' if refund.status is CreditUpdateStatus.UNKNOWN else 'refund_failed'
                history_db.update_exchange(transaction_id, status, stage, refund.reason)
                raise ExchangeReviewRequired(transaction_id, stage, refund.reason)

            history_db.update_exchange(
                transaction_id, 'success', stage, '扣款和加款均成功',
                sutang_before - sutang_to_exchange, mitang_before + mitang_to_add,
            )
        except ExchangeReviewRequired:
            raise
        except Exception as e:
            logger.exception('兑换需核对 transaction_id=%s stage=%s', transaction_id, stage)
            # 上一次已提交的 pending 状态仍可在重启后阻止重复兑换。
            raise ExchangeReviewRequired(transaction_id, stage, '执行或保存结果异常，需核对流水') from e

        logger.info("兑换成功 tg=%s %s酥→%s蜜糖", tg_id, sutang_to_exchange, mitang_to_add)
        return True, f"✅ 兑换成功！\n- 扣除酥值: {sutang_to_exchange}\n- 增加蜜糖值: {mitang_to_add}"
