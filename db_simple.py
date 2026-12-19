# db_simple.py
"""积分兑换核心逻辑(API 模式)。

兑换确认通过短期订单固定金额与比例，并在积分写入前原子领取，确保按钮只能提交一次。
待核对流水仍会阻止该用户继续兑换。
"""
import asyncio
import logging
from datetime import datetime
from typing import Optional, Tuple

from credit_api import (
    sutang_api, mitang_api, CreditQueryResult, CreditQueryStatus, CreditUpdateStatus,
)
from history import history_db

logger = logging.getLogger(__name__)

MAX_EXCHANGE_AMOUNT = 1_000_000
INVALID_ORDER_MESSAGE = '该兑换确认已失效或已提交，请重新发起兑换。'
STORAGE_ERROR_MESSAGE = '❌ 交易存储不可用，兑换暂停，请联系管理员。'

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


async def get_user_points(tg_id: int) -> Tuple[CreditQueryResult, CreditQueryResult]:
    """并行查询两个服，保留每一侧的查询状态。"""
    unavailable = lambda: CreditQueryResult(CreditQueryStatus.UNAVAILABLE, reason='查询异常')
    try:
        results = await asyncio.gather(
            sutang_api.get_user_credit(tg_id),
            mitang_api.get_user_credit(tg_id),
            return_exceptions=True,
        )
        normalized = []
        for name, result in zip(('酥糖服', '蜜糖服'), results):
            if isinstance(result, CreditQueryResult):
                normalized.append(result)
            elif isinstance(result, asyncio.CancelledError):
                raise result
            elif isinstance(result, Exception):
                logger.warning('%s查询积分异常，异常类型=%s', name, type(result).__name__)
                normalized.append(unavailable())
            else:
                logger.warning('%s查询积分返回了无效结果类型', name)
                normalized.append(CreditQueryResult(CreditQueryStatus.INVALID, reason='查询结果格式异常'))
        return normalized[0], normalized[1]
    except Exception as e:
        logger.error('查询积分发生异常，异常类型=%s', type(e).__name__)
        return unavailable(), unavailable()


async def create_order(tg_id: int, amount: int, rate: int) -> Tuple[Optional[str], str]:
    """校验并创建十分钟内有效的兑换确认订单。"""
    if type(rate) is not int or rate <= 0:
        return None, '❌ 兑换比例配置错误，请联系管理员。'
    if type(amount) is not int or amount <= 0:
        return None, '❌ 兑换数量必须是正整数。'
    if amount % rate != 0:
        return None, f'❌ 兑换数量必须是 {rate} 的整数倍。'
    if amount > MAX_EXCHANGE_AMOUNT:
        return None, f'❌ 单笔兑换数量不能超过 {MAX_EXCHANGE_AMOUNT}。'
    if amount // rate <= 0:
        return None, f'❌ 至少需要 {rate} 酥值才能兑换 1 蜜糖值。'
    if history_db is None:
        return None, STORAGE_ERROR_MESSAGE
    try:
        return history_db.create_order(tg_id, amount, rate), ''
    except Exception as e:
        logger.error('创建兑换订单失败，异常类型=%s', type(e).__name__)
        return None, STORAGE_ERROR_MESSAGE


async def cancel_order(tg_id: int, order_id: str) -> bool:
    if history_db is None:
        return False
    try:
        return history_db.cancel_order(order_id, tg_id)
    except Exception as e:
        logger.error('取消兑换订单失败，异常类型=%s', type(e).__name__)
        return False


def _query_failure_message(server_name: str, result: CreditQueryResult) -> str:
    if result.status is CreditQueryStatus.NOT_BOUND:
        if server_name == '酥糖':
            return '❌ 您尚未在酥糖服注册或绑定TG账号。'
        return '❌ 您尚未在蜜糖服注册或绑定TG账号。'
    if result.status is CreditQueryStatus.UNAVAILABLE:
        return f'❌ {server_name}服暂时不可用，请稍后重试。'
    return f'❌ {server_name}服返回数据异常，请联系管理员。'


async def perform_exchange(tg_id: int, order_id: str) -> Tuple[bool, str]:
    lock = await _lock_for(tg_id)
    async with lock:
        if history_db is None:
            return False, STORAGE_ERROR_MESSAGE
        try:
            candidate = history_db.get_order(order_id)
        except Exception as e:
            logger.error('读取兑换订单失败，异常类型=%s', type(e).__name__)
            return False, STORAGE_ERROR_MESSAGE
        if (
            candidate is None
            or candidate['tg_id'] != tg_id
            or candidate['status'] != 'created'
            or candidate['expires_at'] <= datetime.now().isoformat()
        ):
            return False, INVALID_ORDER_MESSAGE
        unresolved = history_db.get_unresolved_exchange(tg_id)
        if unresolved:
            raise ExchangeReviewRequired(
                unresolved['transaction_id'], unresolved['stage'],
                '已有兑换尚未核对，已阻止再次兑换。',
            )
        try:
            order = history_db.claim_order(order_id, tg_id)
        except Exception as e:
            logger.error('领取兑换订单失败，异常类型=%s', type(e).__name__)
            return False, STORAGE_ERROR_MESSAGE
        if order is None:
            return False, INVALID_ORDER_MESSAGE

        amount = order['amount']
        amount_added = order['amount_added']
        transaction_id = None
        stage = 'query'
        try:
            sutang_query, mitang_query = await get_user_points(tg_id)
            for server_name, result in (
                ('酥糖', sutang_query), ('蜜糖', mitang_query),
            ):
                if result.status is not CreditQueryStatus.OK:
                    outcome = (False, _query_failure_message(server_name, result))
                    break
            else:
                sutang_before = sutang_query.credit
                mitang_before = mitang_query.credit
                if sutang_before < amount:
                    outcome = (
                        False,
                        f'❌ 酥值不足。当前: {sutang_before}，尝试兑换: {amount}',
                    )
                else:
                    try:
                        transaction_id = history_db.create_exchange(
                            tg_id, amount, amount_added, sutang_before, mitang_before,
                        )
                    except Exception:
                        # 交易记录未建立时不允许进行外部积分写入。
                        logger.exception('创建兑换流水失败 order_id=%s', order_id)
                        outcome = (False, STORAGE_ERROR_MESSAGE)
                    else:
                        stage = 'debit'
                        debit = await sutang_api.update_user_credit(tg_id, -amount)
                        if debit.status is CreditUpdateStatus.UNKNOWN:
                            history_db.update_exchange(transaction_id, 'unknown', stage, debit.reason)
                            raise ExchangeReviewRequired(transaction_id, stage, debit.reason)
                        if debit.status is CreditUpdateStatus.FAILED:
                            history_db.update_exchange(
                                transaction_id, 'failed', stage, debit.reason,
                                sutang_before, mitang_before,
                            )
                            outcome = (False, '❌ 扣除酥值失败，本次未扣款，请稍后重试。')
                        else:
                            stage = 'credit'
                            history_db.update_exchange(transaction_id, 'pending', stage, '扣款已成功，准备加款')
                            credit = await mitang_api.update_user_credit(tg_id, amount_added)
                            if credit.status is CreditUpdateStatus.UNKNOWN:
                                history_db.update_exchange(transaction_id, 'unknown', stage, credit.reason)
                                raise ExchangeReviewRequired(transaction_id, stage, credit.reason)
                            if credit.status is CreditUpdateStatus.FAILED:
                                stage = 'refund'
                                history_db.update_exchange(
                                    transaction_id, 'pending', stage,
                                    f'加款明确失败，准备退款：{credit.reason}',
                                )
                                refund = await sutang_api.update_user_credit(tg_id, amount)
                                if refund.status is CreditUpdateStatus.SUCCESS:
                                    history_db.update_exchange(
                                        transaction_id, 'refunded', stage, '已退款',
                                        sutang_before, mitang_before,
                                    )
                                    outcome = (False, '❌ 增加蜜糖值失败，已退回酥值。')
                                else:
                                    status = (
                                        'unknown' if refund.status is CreditUpdateStatus.UNKNOWN
                                        else 'refund_failed'
                                    )
                                    history_db.update_exchange(transaction_id, status, stage, refund.reason)
                                    raise ExchangeReviewRequired(transaction_id, stage, refund.reason)
                            else:
                                history_db.update_exchange(
                                    transaction_id, 'success', stage, '扣款和加款均成功',
                                    sutang_before - amount, mitang_before + amount_added,
                                )
                                outcome = (
                                    True,
                                    f'✅ 兑换成功！\n- 扣除酥值: {amount}\n- 增加蜜糖值: {amount_added}',
                                )
        except ExchangeReviewRequired as review_error:
            try:
                history_db.finish_order(order_id, transaction_id)
            except Exception as finish_error:
                logger.error('完成待核对订单失败，异常类型=%s', type(finish_error).__name__)
            raise review_error
        except Exception as e:
            logger.exception('兑换需核对 order_id=%s stage=%s', order_id, stage)
            if transaction_id is None:
                try:
                    history_db.finish_order(order_id, None)
                except Exception as finish_error:
                    logger.error('完成失败订单失败，异常类型=%s', type(finish_error).__name__)
                return False, STORAGE_ERROR_MESSAGE
            try:
                history_db.finish_order(order_id, transaction_id)
            except Exception as finish_error:
                logger.error('完成待核对订单失败，异常类型=%s', type(finish_error).__name__)
            raise ExchangeReviewRequired(
                transaction_id, stage, '执行或保存结果异常，需核对流水',
            ) from e
        else:
            try:
                history_db.finish_order(order_id, transaction_id)
            except Exception as e:
                logger.error('保存兑换订单结果失败，异常类型=%s', type(e).__name__)
                if transaction_id is not None:
                    raise ExchangeReviewRequired(
                        transaction_id, stage, '保存订单结果失败，需核对流水',
                    ) from e
                return False, STORAGE_ERROR_MESSAGE

        if outcome[0]:
            logger.info('兑换成功 tg=%s %s酥→%s蜜糖', tg_id, amount, amount_added)
        return outcome
