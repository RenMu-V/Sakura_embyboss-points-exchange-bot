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


def _complete_terminal(transaction_id: str, order_id: str, status: str,
                       stage: str, remote_detail: str,
                       sutang_after=None, mitang_after=None) -> None:
    """终态流水和订单必须一起提交；失败时保留此前的 pending 流水。"""
    try:
        history_db.complete_exchange_and_order(
            transaction_id, order_id, status, stage, remote_detail,
            sutang_after, mitang_after,
        )
    except Exception as e:
        logger.error(
            '原子保存兑换终态失败 transaction_id=%s status=%s 异常类型=%s',
            transaction_id, status, type(e).__name__,
        )
        if status in ('success', 'failed', 'refunded'):
            action = f'请核对并标记 {status}'
        elif status == 'refund_failed':
            action = '流水仍保留待核对，请核实并处理退款'
        else:
            action = '流水仍保留待核对，请核实远端实际结果'
        raise ExchangeReviewRequired(
            transaction_id, stage,
            f'{remote_detail} 本地保存 {status} 终态并完成订单失败；{action}。',
        ) from e


def _remote_fact(started: bool, status) -> str:
    if not started:
        return '未执行'
    if status is None:
        return '已发起但结果未确认'
    return status.name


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
            # 旧未决流水阻止兑换时，当前确认订单也不能继续被首次核对回调编辑。
            try:
                cancelled = history_db.cancel_order(order_id, tg_id)
                if not cancelled:
                    logger.warning('旧未决流水阻断兑换，但取消当前订单未生效 order_id=%s', order_id)
            except Exception as e:
                logger.error('旧未决流水阻断兑换，取消当前订单失败，异常类型=%s', type(e).__name__)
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
        debit_started = credit_started = refund_started = False
        debit_status = credit_status = refund_status = None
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
                        debit_started = True
                        try:
                            debit = await sutang_api.update_user_credit(tg_id, -amount)
                            debit_status = debit.status
                        except asyncio.CancelledError:
                            raise
                        except Exception as e:
                            logger.error('酥糖扣款调用异常，异常类型=%s', type(e).__name__)
                            debit_status = CreditUpdateStatus.UNKNOWN
                        if debit_status not in (
                            CreditUpdateStatus.SUCCESS, CreditUpdateStatus.FAILED,
                            CreditUpdateStatus.UNKNOWN,
                        ):
                            debit_status = CreditUpdateStatus.UNKNOWN

                        if debit_status is CreditUpdateStatus.UNKNOWN:
                            detail = '酥糖扣款结果为 UNKNOWN，蜜糖加款尚未执行；请核对酥糖实际结果。'
                            _complete_terminal(transaction_id, order_id, 'unknown', stage, detail)
                            raise ExchangeReviewRequired(transaction_id, stage, detail)
                        if debit_status is CreditUpdateStatus.FAILED:
                            detail = '酥糖扣款明确 FAILED，蜜糖加款尚未执行。'
                            _complete_terminal(
                                transaction_id, order_id, 'failed', stage, detail,
                                sutang_before, mitang_before,
                            )
                            outcome = (False, '❌ 扣除酥值失败，本次未扣款，请稍后重试。')
                        else:
                            stage = 'credit'
                            try:
                                history_db.update_exchange(
                                    transaction_id, 'pending', stage,
                                    '酥糖扣款 SUCCESS，准备执行蜜糖加款。',
                                )
                            except Exception as e:
                                logger.error('保存加款前 pending 流水失败，异常类型=%s', type(e).__name__)
                                raise ExchangeReviewRequired(
                                    transaction_id, stage,
                                    '酥糖扣款已成功（SUCCESS），蜜糖加款尚未执行；'
                                    '本地保存 credit 阶段 pending 流水失败，请核对并处理。',
                                ) from e

                            credit_started = True
                            try:
                                credit = await mitang_api.update_user_credit(tg_id, amount_added)
                                credit_status = credit.status
                            except asyncio.CancelledError:
                                raise
                            except Exception as e:
                                logger.error('蜜糖加款调用异常，异常类型=%s', type(e).__name__)
                                credit_status = CreditUpdateStatus.UNKNOWN
                            if credit_status not in (
                                CreditUpdateStatus.SUCCESS, CreditUpdateStatus.FAILED,
                                CreditUpdateStatus.UNKNOWN,
                            ):
                                credit_status = CreditUpdateStatus.UNKNOWN

                            if credit_status is CreditUpdateStatus.UNKNOWN:
                                detail = '酥糖扣款 SUCCESS，蜜糖加款 UNKNOWN，退款尚未执行；请核对双方实际结果。'
                                _complete_terminal(transaction_id, order_id, 'unknown', stage, detail)
                                raise ExchangeReviewRequired(transaction_id, stage, detail)
                            if credit_status is CreditUpdateStatus.FAILED:
                                stage = 'refund'
                                try:
                                    history_db.update_exchange(
                                        transaction_id, 'pending', stage,
                                        '蜜糖加款明确 FAILED，准备执行一次酥糖退款。',
                                    )
                                except Exception as prep_error:
                                    # 中间状态保存失败不能跳过确定的补偿写操作。
                                    logger.error(
                                        '保存退款前 pending 流水失败，仍执行一次退款，异常类型=%s',
                                        type(prep_error).__name__,
                                    )
                                refund_started = True
                                try:
                                    refund = await sutang_api.update_user_credit(tg_id, amount)
                                    refund_status = refund.status
                                except asyncio.CancelledError:
                                    raise
                                except Exception as e:
                                    logger.error('酥糖退款调用异常，异常类型=%s', type(e).__name__)
                                    refund_status = CreditUpdateStatus.UNKNOWN
                                if refund_status not in (
                                    CreditUpdateStatus.SUCCESS, CreditUpdateStatus.FAILED,
                                    CreditUpdateStatus.UNKNOWN,
                                ):
                                    refund_status = CreditUpdateStatus.UNKNOWN

                                if refund_status is CreditUpdateStatus.SUCCESS:
                                    detail = '蜜糖加款明确 FAILED，酥糖退款 SUCCESS，酥值已退回。'
                                    _complete_terminal(
                                        transaction_id, order_id, 'refunded', stage, detail,
                                        sutang_before, mitang_before,
                                    )
                                    outcome = (False, '❌ 增加蜜糖值失败，已退回酥值。')
                                else:
                                    status = (
                                        'unknown' if refund_status is CreditUpdateStatus.UNKNOWN
                                        else 'refund_failed'
                                    )
                                    detail = (
                                        f'蜜糖加款明确 FAILED，酥糖退款 {refund_status.name}；'
                                        '请核对酥糖实际结果并处理退款。'
                                    )
                                    _complete_terminal(transaction_id, order_id, status, stage, detail)
                                    raise ExchangeReviewRequired(transaction_id, stage, detail)
                            else:
                                detail = '酥糖扣款 SUCCESS，蜜糖加款 SUCCESS，双方写接口均已成功。'
                                _complete_terminal(
                                    transaction_id, order_id, 'success', stage, detail,
                                    sutang_before - amount, mitang_before + amount_added,
                                )
                                outcome = (
                                    True,
                                    f'✅ 兑换成功！\n- 扣除酥值: {amount}\n- 增加蜜糖值: {amount_added}',
                                )
        except asyncio.CancelledError:
            # 同步关联订单与流水后重新抛出；绝不重放被取消的远端写请求。
            try:
                history_db.finish_order(order_id, transaction_id)
            except Exception as finish_error:
                logger.error('取消后完成订单失败，异常类型=%s', type(finish_error).__name__)
            raise
        except ExchangeReviewRequired:
            raise
        except Exception as e:
            logger.exception('兑换本地处理中断 order_id=%s stage=%s', order_id, stage)
            if transaction_id is None:
                try:
                    history_db.finish_order(order_id, None)
                except Exception as finish_error:
                    logger.error('完成失败订单失败，异常类型=%s', type(finish_error).__name__)
                return False, STORAGE_ERROR_MESSAGE
            detail = (
                f'本地处理在 {stage} 阶段中断；'
                f'酥糖扣款：{_remote_fact(debit_started, debit_status)}；'
                f'蜜糖加款：{_remote_fact(credit_started, credit_status)}；'
                f'酥糖退款：{_remote_fact(refund_started, refund_status)}；'
                '未自动重试任何远端写入，请核对未决流水。'
            )
            raise ExchangeReviewRequired(transaction_id, stage, detail) from e
        else:
            if transaction_id is None:
                try:
                    history_db.finish_order(order_id, None)
                except Exception as e:
                    logger.error('保存无流水订单结果失败，异常类型=%s', type(e).__name__)
                    return False, STORAGE_ERROR_MESSAGE

        if outcome[0]:
            logger.info('兑换成功 tg=%s %s酥→%s蜜糖', tg_id, amount, amount_added)
        return outcome
