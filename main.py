# main.py
import asyncio
import configparser
import functools
import logging
import os
import random
from logging.handlers import RotatingFileHandler
from datetime import datetime
from html import escape
from typing import Optional, Tuple

from telegram import (
    BotCommand, BotCommandScopeChat, BotCommandScopeDefault,
    Update, InlineKeyboardButton, InlineKeyboardMarkup,
)
from telegram.ext import (
    Application, CommandHandler, ContextTypes, CallbackQueryHandler,
    ConversationHandler, MessageHandler, filters,
)

from credit_api import CreditQueryResult, CreditQueryStatus, mitang_api, sutang_api
from history import history_db
from db_simple import (
    MAX_EXCHANGE_AMOUNT, ExchangeReviewRequired,
    cancel_order as db_cancel_order, create_order as db_create_order,
    get_user_points, perform_exchange as db_perform_exchange,
)

logger = logging.getLogger(__name__)

# 兼容旧引用，上限以数据层契约为准。
MAX_EXCHANGE = MAX_EXCHANGE_AMOUNT

# --- 配置加载 ---
config = configparser.ConfigParser()
config.read(os.path.join(os.path.dirname(os.path.abspath(__file__)), 'config.ini'), encoding='utf-8')

try:
    BOT_TOKEN = config['telegram']['token']
    EXCHANGE_RATE = int(config['settings']['exchange_rate'])
    ADMIN_IDS = [int(uid.strip()) for uid in config['admin']['user_ids'].split(',') if uid.strip()]
    NOTIFICATION_GROUP_IDS = []
    if 'notification' in config:
        if 'group_ids' in config['notification']:
            NOTIFICATION_GROUP_IDS = [int(i.strip()) for i in config['notification']['group_ids'].split(',') if i.strip()]
        elif 'group_id' in config['notification']:
            try:
                NOTIFICATION_GROUP_IDS = [int(config['notification']['group_id'])]
            except (ValueError, TypeError):
                pass
except KeyError as e:
    raise SystemExit(f"config.ini 缺少必要项: {e}")

WAITING_FOR_CUSTOM_AMOUNT = 1

_EXCHANGE_STATUS_LABELS = {
    'success': '✅ 成功',
    'failed': '❌ 未扣款',
    'refunded': '↩️ 已退款',
    'pending': '⚠️ 待核对',
    'unknown': '⚠️ 结果未知，待核对',
    'refund_failed': '🚨 退款失败，待处理',
    'resolved': '🛠 已人工处理',
}


def exchange_record_status(record) -> str:
    label = _EXCHANGE_STATUS_LABELS.get(record['status'], '❌ 失败')
    if record.get('transaction_id'):
        label += f"\n交易编号: {escape(str(record['transaction_id']))}"
    return label


def exchange_review_detail(record) -> str:
    if record['status'] not in ('pending', 'unknown', 'refund_failed'):
        return ''
    stage = {'debit': '酥糖扣款', 'credit': '蜜糖加款', 'refund': '酥糖退款'}.get(
        record.get('stage'), '未知阶段',
    )
    return f"\n阶段: {stage}\n说明: {escape(str(record.get('detail') or '需要核对'))}"


def _setup_logging() -> None:
    fmt = logging.Formatter("%(asctime)s - %(name)s - %(levelname)s - %(message)s")
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    sh = logging.StreamHandler()
    sh.setFormatter(fmt)
    root.addHandler(sh)
    # 关键:httpx/httpcore 的 INFO 日志会把 bot token 打进请求 URL(每次轮询都打),
    # 压到 WARNING 只留真正的错误。
    for _noisy in ("httpx", "httpcore"):
        logging.getLogger(_noisy).setLevel(logging.WARNING)
    try:
        fh = RotatingFileHandler("/app/logs/bot.log", maxBytes=5_000_000, backupCount=3, encoding="utf-8")
        fh.setFormatter(fmt)
        root.addHandler(fh)
    except Exception:
        pass


# --- 后台通知任务 ---
# 用户结果优先：通知统一丢到后台任务，失败只记日志，绝不影响兑换结果。
_background_tasks = set()
NOTIFICATION_SHUTDOWN_TIMEOUT = 5.0


def _spawn_notification(coro) -> asyncio.Task:
    task = asyncio.create_task(coro)
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)
    return task


async def wait_for_notifications() -> None:
    """等待当前已调度的后台通知结束（测试与关停流程共用）。"""
    while True:
        tasks = [task for task in _background_tasks if not task.done()]
        if not tasks:
            return
        await asyncio.gather(*tasks, return_exceptions=True)


async def _post_stop(application: Application) -> None:
    """Bot 停止后、关闭前给后台通知一个有界收尾窗口。

    post_stop 早于 Bot.shutdown；通知最多再跑 5 秒，超时统一取消并回收，
    避免悬挂任务或未处理异常。
    """
    tasks = [task for task in _background_tasks if not task.done()]
    if not tasks:
        return
    done, pending = await asyncio.wait(tasks, timeout=NOTIFICATION_SHUTDOWN_TIMEOUT)
    for task in done:
        try:
            task.result()
        except asyncio.CancelledError:
            pass
        except Exception as e:
            logger.warning('后台通知任务异常: %s', e)
    if pending:
        logger.warning('后台通知收尾超时，取消 %d 个未完成任务', len(pending))
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)


async def _close_credit_client(client):
    try:
        await client.close()
    except Exception as e:
        return e
    return None


async def _post_shutdown(application: Application) -> None:
    """并发关闭两个积分客户端；单个失败不影响另一个。"""
    results = await asyncio.gather(
        _close_credit_client(sutang_api), _close_credit_client(mitang_api),
        return_exceptions=True,
    )
    for name, result in zip(('酥糖', '蜜糖'), results):
        if isinstance(result, Exception):
            logger.warning('关闭%s积分客户端失败: %s', name, result)


# --- 通知 ---
async def send_admin_notification(context: ContextTypes.DEFAULT_TYPE, message: str) -> None:
    if not ADMIN_IDS:
        logger.warning("未配置管理员ID，无法发送通知。")
        return
    for admin_id in ADMIN_IDS:
        try:
            await context.bot.send_message(chat_id=admin_id, text=message, parse_mode='HTML')
        except Exception as e:
            logger.warning("向管理员 %s 发送通知失败: %s", admin_id, e)


_CONGRATS = [
    f"🎉 恭喜！又一位老板成功兑换！{{user_link}} 将 <code>{{amount}}</code> 酥值瞬间变成了 <code>{{amount_added}}</code> 蜜糖值，太给力了！",
    f"🥳 哇塞！{{user_link}} 完成了一次丝滑小连招！<code>{{amount}}</code> 酥值 → <code>{{amount_added}}</code> 蜜糖值，感谢支持！",
    f"💰 叮！您的账户到账 <code>{{amount_added}}</code> 蜜糖值！感谢 {{user_link}} 的慷慨投喂，服务器又能续费一秒了！",
    f"🚀 兑换成功！{{user_link}} 巧妙地将 <code>{{amount}}</code> 酥值打包成 <code>{{amount_added}}</code> 蜜糖值！感谢您的支持，爱您哟！💖",
    f"✨ 又一笔成功的交易！{{user_link}} 是个理财小能手！<code>{{amount}}</code> 酥值 → <code>{{amount_added}}</code> 蜜糖值，收益满满！",
    f"🍬➡️🍯 美妙的转化发生了！{{user_link}} 用 <code>{{amount}}</code> 酥糖换来了 <code>{{amount_added}}</code> 蜜糖，生活甜甜蜜蜜！",
    f"🧪 炼金术大师 {{user_link}} 出手了！<code>{{amount}}</code> 酥值经过神秘仪式，成功转化为 <code>{{amount_added}}</code> 蜜糖值！",
    f"🎮 任务完成！{{user_link}} 成功提交了 <code>{{amount}}</code> 酥值，兑换了 <code>{{amount_added}}</code> 蜜糖值！",
    f"👨‍🍳 大厨 {{user_link}} 正在烹饪！主料 <code>{{amount}}</code> 酥值，出锅了 <code>{{amount_added}}</code> 蜜糖值的美味佳肴！",
    f"🛸 UFO警报！{{user_link}} 注入了 <code>{{amount}}</code> 单位的酥值燃料，获得了 <code>{{amount_added}}</code> 单位的蜜糖能量！",
    f"📈 投资高手 {{user_link}} 操作！将 <code>{{amount}}</code> 酥值重组，成功升值到 <code>{{amount_added}}</code> 蜜糖值！",
]


async def send_group_notification(context: ContextTypes.DEFAULT_TYPE, user_id: int, amount: int, amount_added: int) -> None:
    if not NOTIFICATION_GROUP_IDS:
        return
    user_link = f'<a href="tg://user?id={user_id}">用户 {user_id}</a>'
    try:
        chat = await context.bot.get_chat(chat_id=user_id)
        if chat.first_name:
            display_name = chat.first_name + (f" {chat.last_name}" if chat.last_name else "")
            user_link = f'<a href="tg://user?id={user_id}">{escape(display_name)}</a>'
    except Exception as e:
        logger.warning("无法获取用户 %s 昵称: %s", user_id, e)

    message = random.choice(_CONGRATS).format(user_link=user_link, amount=amount, amount_added=amount_added)
    for group_id in NOTIFICATION_GROUP_IDS:
        try:
            await context.bot.send_message(chat_id=group_id, text=message, parse_mode='HTML')
        except Exception as e:
            logger.warning("向群组 %s 发送通知失败: %s", group_id, e)


# --- 共享 UI 片段(去掉重复) ---
def main_menu_markup() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("📊 查询积分", callback_data='query'),
            InlineKeyboardButton("🔄 开始兑换", callback_data='show_exchange'),
        ],
        [
            InlineKeyboardButton("📜 查看历史", callback_data='history'),
            InlineKeyboardButton("📖 获取帮助", callback_data='help'),
        ],
    ])


def main_menu_text(user) -> str:
    return (
        f"👋 老哥好，{user.mention_html()}！\n\n"
        "🍬 酥糖服(酥值) → 🍯 蜜糖服(蜜糖值)，只支持单向兑换。\n"
        f"比例给你摆这儿了：<code>{EXCHANGE_RATE}</code> 酥值 = 1 蜜糖值。\n\n"
        "想查积分、整兑换还是看历史，点按钮开始 👇"
    )


def help_message() -> str:
    return (
        "📖 <b>老哥帮助信息</b>\n\n"
        "兑换就这一条路：🍬 酥糖服(酥值) → 🍯 蜜糖服(蜜糖值)。\n"
        "蜜糖值不能反向换回酥值，下单前瞅准方向。\n"
        f"比例：<code>{EXCHANGE_RATE}</code> 酥值 = 1 蜜糖值；"
        f"单次上限 <code>{MAX_EXCHANGE_AMOUNT}</code> 酥值。\n"
        "自定义金额必须是正整数，而且是兑换比例的整数倍。\n\n"
        "<b>命令也给你备好了：</b>\n"
        "<code>/start</code> - 回主菜单\n"
        "<code>/query</code> - 查询两服积分\n"
        "<code>/exchange</code> - 开始兑换\n"
        "<code>/history</code> - 查看最近 10 条记录\n"
        "<code>/status</code> - 查看兑换规则\n"
        "<code>/cancel</code> - 取消自定义输入"
    )


def query_result_markup() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("🔄 开始兑换", callback_data='show_exchange'),
            InlineKeyboardButton("📜 查看历史", callback_data='history'),
        ],
        [
            InlineKeyboardButton("🔃 刷新积分", callback_data='query'),
            InlineKeyboardButton("🔙 返回主菜单", callback_data='back_to_main'),
        ],
    ])


def _query_side_lines(server_name: str, unit: str, result) -> str:
    """单侧查询结果：只有 OK 才展示余额，异常绝不误报为未绑定。

    上游 reason 可能含内部细节，一律不展示给用户。
    """
    if isinstance(result, CreditQueryResult) and result.status is CreditQueryStatus.OK:
        icon = '🍬' if server_name == '酥糖服' else '🍯'
        return (
            f"{icon} <b>{server_name}</b>\n"
            f"├ {unit}: <code>{escape(str(result.credit))}</code>\n"
            "└ 状态：✅ 查询正常"
        )
    status = result.status if isinstance(result, CreditQueryResult) else CreditQueryStatus.INVALID
    if status is CreditQueryStatus.NOT_BOUND:
        return (
            f"🔗 <b>{server_name}</b>\n"
            "├ 状态：尚未注册或绑定账号\n"
            "└ 先去对应服完成绑定，再来兑换"
        )
    if status is CreditQueryStatus.UNAVAILABLE:
        return (
            f"⚠️ <b>{server_name}</b>\n"
            "├ 状态：暂时不可用\n"
            "└ 请稍后重试，这边还没查到余额"
        )
    return (
        f"⚠️ <b>{server_name}</b>\n"
        "├ 状态：数据异常\n"
        "└ 请联系管理员排查，这边无法确认余额"
    )


def query_message(sutang_points, mitang_points) -> str:
    parts = [
        "📊 <b>老哥，两服积分给你瞅瞅</b>\n\n",
        _query_side_lines('酥糖服', '酥值', sutang_points),
        "\n\n",
        _query_side_lines('蜜糖服', '蜜糖值', mitang_points),
    ]
    both_ok = (
        isinstance(sutang_points, CreditQueryResult)
        and sutang_points.status is CreditQueryStatus.OK
        and isinstance(mitang_points, CreditQueryResult)
        and mitang_points.status is CreditQueryStatus.OK
    )
    if both_ok:
        parts.append(
            f"\n\n✨ <b>预计可兑换 <code>{sutang_points.credit // EXCHANGE_RATE}</code> 蜜糖值</b>\n"
            "按当前酥值估算，实际以兑换时的校验为准。"
        )
    elif not isinstance(sutang_points, CreditQueryResult) or sutang_points.status is not CreditQueryStatus.OK:
        parts.append("\n\n⚠️ 酥糖服查询正常后才能兑换，老哥先处理上面的状态。")
    if (
        isinstance(sutang_points, CreditQueryResult)
        and isinstance(mitang_points, CreditQueryResult)
        and sutang_points.status is CreditQueryStatus.NOT_BOUND
        and mitang_points.status is CreditQueryStatus.NOT_BOUND
    ):
        parts.append("\n两边都绑定好后，就能回来查积分、整兑换。")
    return ''.join(parts)


def history_result_markup() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("🔄 开始兑换", callback_data='show_exchange'),
            InlineKeyboardButton("📊 查询积分", callback_data='query'),
        ],
        [
            InlineKeyboardButton("🔃 刷新历史", callback_data='history'),
            InlineKeyboardButton("🔙 返回主菜单", callback_data='back_to_main'),
        ],
    ])


def history_message(records, stats) -> str:
    if not records:
        return (
            "📜 <b>老哥的兑换小账本</b>\n\n"
            "账本还空着，第一单等你安排。\n"
            "点下面的「开始兑换」选金额；还没绑定两服账号的话，先去绑定再来。"
        )
    parts = ["📜 <b>老哥的兑换小账本</b>\n最近的记录给你摆这儿了：\n\n"]
    for i, r in enumerate(records, 1):
        ts = datetime.fromisoformat(r['timestamp']).strftime('%m-%d %H:%M')
        label = exchange_record_status(r)
        if r['status'] == 'success':
            parts.append(f"{i}. {ts} {label}\n   {r['sutang_change']}酥值 → {r['mitang_change']}蜜糖值\n\n")
        else:
            parts.append(f"{i}. {ts} {label}\n\n")
    if stats['total_exchanges'] > 0:
        parts.append(f"📊 <b>成功兑换小结</b>\n成功兑换次数: {stats['total_exchanges']}\n"
                     f"累计成功兑换: {abs(stats['total_sutang'])}酥值 → {stats['total_mitang']}蜜糖值")
    return "".join(parts)


async def fetch_and_format_history(tg_id: int, limit: int = 10) -> str:
    if not history_db:
        return "❌ 历史记录暂时不可用，老哥稍后再试或联系管理员。"
    records = history_db.get_user_history(tg_id, limit=limit)
    stats = history_db.get_statistics(tg_id)
    return history_message(records, stats)


# --- 兑换 UI ---
def exchange_menu_text() -> str:
    return (
        "🍬➡️🍯 <b>老哥，想整多少？</b>\n\n"
        f"比例给你摆这儿了：<code>{EXCHANGE_RATE}</code> 酥值 = 1 蜜糖值\n"
        "方向：🍬 酥糖服(酥值) → 🍯 蜜糖服(蜜糖值)，只能单向兑换\n"
        f"单次上限：<code>{MAX_EXCHANGE_AMOUNT}</code> 酥值\n\n"
        "想整哪个直接点，也可以自定义；确认前还能再瞅一眼金额。"
    )


def exchange_markup() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton(
            f"{EXCHANGE_RATE * 20} 酥值 → 20 蜜糖值",
            callback_data=f'exchange:{EXCHANGE_RATE * 20}',
        )],
        [InlineKeyboardButton(
            f"{EXCHANGE_RATE * 100} 酥值 → 100 蜜糖值",
            callback_data=f'exchange:{EXCHANGE_RATE * 100}',
        )],
        [InlineKeyboardButton(
            f"{EXCHANGE_RATE * 200} 酥值 → 200 蜜糖值",
            callback_data=f'exchange:{EXCHANGE_RATE * 200}',
        )],
        [
            InlineKeyboardButton("🔢 自定义数量", callback_data='custom_amount'),
            InlineKeyboardButton("🔙 返回主菜单", callback_data='back_to_main'),
        ],
    ])


def back_to_main_markup() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("🔙 返回主菜单", callback_data='back_to_main')],
    ])


def back_to_exchange_markup() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[
        InlineKeyboardButton("🔙 返回兑换菜单", callback_data='show_exchange'),
        InlineKeyboardButton("🔙 返回主菜单", callback_data='back_to_main'),
    ]])


def exchange_result_markup() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("🔁 再次兑换", callback_data='show_exchange'),
            InlineKeyboardButton("📊 查询积分", callback_data='query'),
        ],
        [
            InlineKeyboardButton("📜 查看历史", callback_data='history'),
            InlineKeyboardButton("🔙 返回主菜单", callback_data='back_to_main'),
        ],
    ])


def exchange_confirmation(order_id: str, amount: int, rate: int) -> Tuple[str, InlineKeyboardMarkup]:
    """快捷与自定义共用的确认页；确认凭据是订单号而不是金额。"""
    amount_added = amount // rate
    text = (
        "🧾 <b>老哥，瞅一眼金额对不对</b>\n\n"
        f"💸 <b>支出</b>：<code>{amount}</code> 酥值\n"
        f"🍯 <b>到账</b>：<code>{amount_added}</code> 蜜糖值\n"
        "🔁 <b>方向</b>：🍬 酥糖服 → 🍯 蜜糖服\n"
        f"⚖️ <b>比例</b>：<code>{rate}</code> 酥值 = 1 蜜糖值\n\n"
        "⏱ 这份确认 10 分钟内有效；确认后不可重复提交，瞅准了再点。"
    )
    keyboard = InlineKeyboardMarkup([
        [InlineKeyboardButton("✅ 确认兑换", callback_data=f'confirm_exchange:{order_id}'),
         InlineKeyboardButton("❌ 取消", callback_data=f'cancel_exchange:{order_id}')],
        [InlineKeyboardButton("🔙 返回兑换菜单", callback_data='show_exchange')],
    ])
    return text, keyboard


def custom_amount_prompt() -> str:
    example_amount = EXCHANGE_RATE * 10
    return (
        "🔢 <b>老哥，输入要支出的酥值</b>\n"
        "规矩很简单：\n"
        "• 必须是正整数\n"
        f"• 必须是 <code>{EXCHANGE_RATE}</code> 的整数倍（{EXCHANGE_RATE} 酥值 = 1 蜜糖值）\n"
        f"• 单次不能超过 <code>{MAX_EXCHANGE_AMOUNT}</code> 酥值\n\n"
        f"比如输入 <code>{example_amount}</code>，就是支出 {example_amount} 酥值，"
        f"到账 {example_amount // EXCHANGE_RATE} 蜜糖值。\n"
        "输完直接发；想取消就点下面按钮，或发 /cancel。"
    )


def custom_amount_markup() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("🚫 取消输入", callback_data='cancel_custom_input')],
    ])


def format_exchange_result(success: bool, message: str, order: Optional[dict]) -> str:
    """只用已校验订单格式化结果；订单金额异常时原样返回数据层消息。"""
    if not isinstance(order, dict):
        return message
    try:
        amount = order['amount']
        amount_added = order['amount_added']
    except KeyError:
        return message
    if (
        type(amount) is not int or type(amount_added) is not int
        or amount <= 0 or amount_added <= 0
    ):
        return message

    if success:
        return (
            "🎉 <b>兑换成功啦，妥了老哥！</b>\n\n"
            f"💸 <b>支出</b>：<code>{amount}</code> 酥值\n"
            f"🍯 <b>到账</b>：<code>{amount_added}</code> 蜜糖值\n\n"
            "这单稳了，可以点「查询积分」瞅一眼余额。"
        )

    amount_lines = (
        "<b>本次申请</b>\n"
        f"支出 <code>{amount}</code> 酥值 → 预计到账 <code>{amount_added}</code> 蜜糖值"
    )
    # message 已遵循 perform_exchange 的 HTML 契约；保留原文，避免隐藏失败原因或重复转义。
    if '需要管理员核对' in message or '交易编号：' in message:
        return (
            "⚠️ <b>兑换待核对</b>\n\n"
            f"{amount_lines}\n\n"
            f"<b>结果详情</b>\n{message}\n\n"
            "先别重复兑换，把上面的交易编号发给管理员；核对完成前不要再次提交。"
        )
    if '已退回酥值' in message:
        return (
            "↩️ <b>兑换失败，酥值已退回</b>\n\n"
            f"{amount_lines}\n\n"
            f"<b>结果详情</b>\n{message}"
        )
    if '已失效或已提交' in message or '无效的兑换订单' in message:
        return (
            "⚠️ <b>这份确认已失效</b>\n\n"
            f"{amount_lines}\n\n"
            f"<b>结果详情</b>\n{message}\n\n"
            "先别重复点旧按钮；需要兑换就回菜单重新生成确认。"
        )
    return (
        "❌ <b>这次没换成</b>\n\n"
        f"{amount_lines}\n\n"
        f"<b>结果详情</b>\n{message}"
    )


# --- 核心业务 ---
def _order_amounts(order_id: str) -> Optional[dict]:
    """从订单读取通知用的固定金额；读不到就安全降级，绝不伪造金额。"""
    if not history_db:
        return None
    try:
        order = history_db.get_order(order_id)
    except Exception as e:
        logger.warning('读取兑换订单 %s 失败: %s', order_id, e)
        return None
    if not order:
        return None
    try:
        amounts = {
            'amount': int(order['amount']),
            'amount_added': int(order['amount_added']),
        }
    except (KeyError, TypeError, ValueError):
        logger.warning('兑换订单 %s 金额字段异常', order_id)
        return None
    # rate 只是确认页的展示元数据，通知不需要它，损坏也不影响真实金额。
    return amounts


def _order_amount_line(order_id: str, order: Optional[dict], prefix: str) -> str:
    if order:
        return f"{prefix}: <code>{order['amount']}</code> 酥值 → <code>{order['amount_added']}</code> 蜜糖值"
    return f"订单 <code>{escape(str(order_id))}</code>（金额详情不可用）"


async def _notify_exchange_success(context, tg_id: int, order_id: str, order: Optional[dict]) -> None:
    try:
        await send_admin_notification(
            context,
            f"🎉 <b>兑换成功通知</b>\n\n用户 ID: <code>{tg_id}</code>\n"
            + _order_amount_line(order_id, order, "兑换"),
        )
        if tg_id not in ADMIN_IDS and order:
            await send_group_notification(context, tg_id, order['amount'], order['amount_added'])
    except Exception as e:
        logger.warning('兑换成功通知失败 tg=%s: %s', tg_id, e)


async def _notify_exchange_review(context, tg_id: int, order_id: str, order: Optional[dict], error) -> None:
    try:
        await send_admin_notification(
            context,
            f'🚨 <b>兑换需要核对</b>\n用户 ID: <code>{tg_id}</code>\n'
            + _order_amount_line(order_id, order, '本次请求金额')
            + f'\n<code>{escape(str(error))}</code>',
        )
    except Exception as notify_error:
        logger.warning('待核对通知失败 tg=%s: %s', tg_id, notify_error)


async def _notify_exchange_error(context, tg_id: int, order_id: str, error) -> None:
    try:
        await send_admin_notification(
            context,
            f"🚨 <b>兑换系统错误</b>\n\n用户 ID: <code>{tg_id}</code>\n"
            f"订单: <code>{escape(str(order_id))}</code>\n"
            f"错误信息: <code>{escape(str(error))}</code>",
        )
    except Exception as notify_error:
        logger.warning('系统错误通知失败 tg=%s: %s', tg_id, notify_error)


async def perform_exchange(tg_id: int, order_id: str, context: ContextTypes.DEFAULT_TYPE) -> Tuple[bool, str]:
    """按订单执行兑换；用户结果立即返回，通知在后台发送且不影响结果。"""
    try:
        success, message = await db_perform_exchange(tg_id, order_id)
    except ExchangeReviewRequired as e:
        logger.warning('兑换待核对 tg=%s %s', tg_id, e)
        _spawn_notification(_notify_exchange_review(context, tg_id, order_id, _order_amounts(order_id), e))
        # 只让出一次事件循环使通知任务启动，不等待网络通知完成。
        await asyncio.sleep(0)
        return False, (
            '⚠️ 兑换需要管理员核对，请勿重复提交。\n'
            f'交易编号：{escape(str(e.transaction_id))}\n'
            '已尝试通知管理员；如需帮助，请提供以上交易编号。'
        )
    except Exception as e:
        logger.error("兑换操作出错: %s", e)
        _spawn_notification(_notify_exchange_error(context, tg_id, order_id, e))
        await asyncio.sleep(0)
        return False, "❌ 兑换失败：发生内部错误，请联系管理员。"
    if success:
        _spawn_notification(_notify_exchange_success(context, tg_id, order_id, _order_amounts(order_id)))
        await asyncio.sleep(0)
    return success, message


# --- 命令处理器 ---
async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_html(main_menu_text(update.effective_user), reply_markup=main_menu_markup())


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.message:
        await update.message.reply_text(help_message(), parse_mode='HTML')
    elif update.callback_query:
        await update.callback_query.edit_message_text(
            help_message(), reply_markup=main_menu_markup(), parse_mode='HTML')


async def query_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    tg_id = update.effective_user.id
    # 命令入口同样只产生一条消息：先 loading，再原地替换为结果。
    loading = await update.message.reply_html("⏳ 老哥稍等，正在查询两服积分...")
    sutang_points, mitang_points = await get_user_points(tg_id)
    await loading.edit_text(
        query_message(sutang_points, mitang_points),
        reply_markup=query_result_markup(), parse_mode='HTML',
    )


async def history_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    tg_id = update.effective_user.id
    await update.message.reply_html(
        await fetch_and_format_history(tg_id), reply_markup=history_result_markup(),
    )


async def admin_history_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    tg_id = update.effective_user.id
    if tg_id not in ADMIN_IDS:
        await update.message.reply_text("❌ 此命令仅限管理员使用")
        return
    if not history_db:
        await update.message.reply_text("❌ 历史记录功能暂时不可用")
        return
    records = history_db.get_all_history(limit=20)
    if not records:
        await update.message.reply_text("暂无交易记录")
        return
    entries = []
    for i, r in enumerate(records, 1):
        ts = datetime.fromisoformat(r['timestamp']).strftime('%m-%d %H:%M')
        label = exchange_record_status(r)
        entries.append(f"{i}. {ts} 用户{r['tg_id']} {label}{exchange_review_detail(r)}\n   申请: {r['sutang_change']}酥值 → {r['mitang_change']}蜜糖值\n\n")
    # 交易编号和待核对说明较长，按条分页，避免超过 Telegram 的消息长度限制。
    for offset in range(0, len(entries), 5):
        await update.message.reply_html('📊 <b>所有交易记录</b>\n\n' + ''.join(entries[offset:offset + 5]))


async def _resolve_name(context, uid: int) -> str:
    try:
        c = await context.bot.get_chat(uid)
        name = c.first_name or c.title or ""
        if getattr(c, 'last_name', None):
            name += f" {c.last_name}"
        return name or str(uid)
    except Exception:
        return ""


async def admin_stats_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """管理员:兑换总览(总额 / 人数 / 按用户 TOP)。"""
    if update.effective_user.id not in ADMIN_IDS:
        await update.message.reply_text("❌ 此命令仅限管理员使用")
        return
    if not history_db:
        await update.message.reply_text("❌ 历史记录功能暂时不可用")
        return

    overall = history_db.get_overall_stats()
    top = history_db.get_top_users(limit=20)

    # 尽量解析用户昵称(best-effort,失败就只显示 tg_id)
    names = {}
    if top:
        results = await asyncio.gather(
            *[_resolve_name(context, u['tg_id']) for u in top], return_exceptions=True
        )
        for u, nm in zip(top, results):
            if isinstance(nm, str) and nm:
                names[u['tg_id']] = nm

    lines = [
        "📊 <b>兑换总览</b>",
        "",
        f"总兑换次数: <code>{overall['total_exchanges']}</code>",
        f"参与人数: <code>{overall['unique_users']}</code>",
        f"累计兑换: <code>{abs(overall['total_sutang'])}</code> 酥值 → <code>{overall['total_mitang']}</code> 蜜糖值",
        "",
        "<b>按用户 TOP20</b>(按兑换酥值量)",
    ]
    for i, u in enumerate(top, 1):
        nm = names.get(u['tg_id'], "")
        label = f"{escape(nm)} " if nm else ""
        lines.append(f"{i}. {label}<code>{u['tg_id']}</code>: {u['cnt']}次 | {abs(u['s'])}酥→{u['m']}蜜糖")
    await update.message.reply_html("\n".join(lines))


async def admin_user_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """管理员:查单个用户 /admin_user <tg_id>"""
    if update.effective_user.id not in ADMIN_IDS:
        await update.message.reply_text("❌ 此命令仅限管理员使用")
        return
    if not history_db:
        await update.message.reply_text("❌ 历史记录功能暂时不可用")
        return
    if not context.args:
        await update.message.reply_text("用法: /admin_user &lt;tg_id&gt;")
        return
    try:
        target = int(context.args[0])
    except ValueError:
        await update.message.reply_text("❌ tg_id 必须是数字。")
        return

    stats = history_db.get_statistics(target)
    recs = history_db.get_user_history(target, limit=10)
    name = await _resolve_name(context, target)
    head = f"👤 <b>{escape(name)}</b> <code>{target}</code>" if name else f"👤 用户 <code>{target}</code>"
    lines = [head, "",
             f"兑换次数: <code>{stats['total_exchanges']}</code>",
             f"累计: <code>{abs(stats['total_sutang'])}</code> 酥值 → <code>{stats['total_mitang']}</code> 蜜糖值", ""]
    if recs:
        lines.append("<b>最近记录</b>")
        for r in recs:
            ts = datetime.fromisoformat(r['timestamp']).strftime('%m-%d %H:%M')
            label = exchange_record_status(r)
            # label/detail 内部已转义，避免二次 escape。
            lines.append(f"{ts} {label + exchange_review_detail(r)} | 申请: {r['sutang_change']}酥→{r['mitang_change']}蜜糖")
    else:
        lines.append("暂无兑换记录。")
    await update.message.reply_html("\n".join(lines))


async def admin_reviews_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """管理员:列出待核对的兑换记录。"""
    if update.effective_user.id not in ADMIN_IDS:
        await update.message.reply_text("❌ 此命令仅限管理员使用")
        return
    if not history_db:
        await update.message.reply_text("❌ 历史记录功能暂时不可用")
        return
    records = history_db.get_unresolved_exchanges(limit=20)
    if not records:
        await update.message.reply_text("✅ 没有待核对的兑换记录。")
        return
    lines = ["⚠️ <b>待核对兑换</b>", ""]
    for r in records:
        ts = datetime.fromisoformat(r['timestamp']).strftime('%m-%d %H:%M')
        lines.append(
            f"<code>{escape(r['transaction_id'] or '-')}</code> 用户 <code>{r['tg_id']}</code>\n"
            f"状态: {escape(r['status'])} | 阶段: {escape(str(r.get('stage') or '-'))} | {ts}\n"
            f"申请: {r['sutang_change']}酥值 → {r['mitang_change']}蜜糖值\n"
            f"说明: {escape(str(r.get('detail') or '-'))}"
        )
    lines.append("")
    lines.append("处理: /resolve &lt;交易编号&gt; &lt;success|failed|refunded|resolved&gt; [备注]")
    for offset in range(0, len(lines), 40):
        await update.message.reply_html("\n".join(lines[offset:offset + 40]))


async def admin_resolve_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """管理员:手动标记待核对记录为终态 /resolve <txid> <status> [备注]"""
    if update.effective_user.id not in ADMIN_IDS:
        await update.message.reply_text("❌ 此命令仅限管理员使用")
        return
    if not history_db:
        await update.message.reply_text("❌ 历史记录功能暂时不可用")
        return
    if len(context.args) < 2:
        await update.message.reply_text(
            "用法: /resolve <交易编号> <success|failed|refunded|resolved> [备注]\n"
            "success=已确认到账(计入统计) / failed=已确认未扣款 / refunded=已退款 / resolved=已人工处理"
        )
        return
    transaction_id = context.args[0].strip()
    status = context.args[1].strip().lower()
    detail = ' '.join(context.args[2:]).strip()
    try:
        record = history_db.resolve_exchange(transaction_id, status, detail)
    except ValueError as e:
        await update.message.reply_text(f"❌ {e}")
        return
    if not record:
        await update.message.reply_text("❌ 未找到该交易编号，或记录已处理。")
        return
    await update.message.reply_html(
        f"✅ 已标记 <code>{escape(transaction_id)}</code> 为 <b>{escape(status)}</b>。\n"
        f"用户 <code>{record['tg_id']}</code> 的兑换限制已解除。"
    )
    try:
        await context.bot.send_message(
            chat_id=record['tg_id'],
            text=f"🔧 您的兑换申请（交易编号 {transaction_id}）已由管理员处理：{status}。"
                 "现在可以重新发起兑换。",
        )
    except Exception as e:
        logger.warning('通知用户 %s 处理结果失败: %s', record['tg_id'], e)


async def exchange_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_html(exchange_menu_text(), reply_markup=exchange_markup())


async def status_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_html(
        "🔧 <b>兑换规则，给老哥摆这儿</b>\n\n"
        f"⚖️ 兑换比例：<code>{EXCHANGE_RATE}</code> 酥值 = 1 蜜糖值\n"
        "🔁 兑换方向：🍬 酥糖服 → 🍯 蜜糖服\n"
        "⚠️ 当前只支持单向兑换，蜜糖值不能反向换回酥值。\n\n"
        "想整一笔就发 /exchange；先查余额就发 /query。"
    )


# --- 按钮回调 ---
# 同一订单的确认/取消回调按 order_id 串行，避免旧按钮覆盖获胜流程的最终消息。
_order_locks = {}
_order_locks_guard = asyncio.Lock()


async def _order_lock(order_id: str) -> asyncio.Lock:
    async with _order_locks_guard:
        lock = _order_locks.get(order_id)
        if lock is None:
            lock = asyncio.Lock()
            _order_locks[order_id] = lock
        return lock


async def _created_order_for_callback(tg_id: int, order_id: str, query):
    """校验回调订单归属与状态。

    返回 created 订单表示当前回调获胜；已被处理/取消的订单保持原消息不变。
    """
    if not history_db:
        await query.edit_message_text(
            "❌ 交易存储不可用，老哥请稍后重试，先别重复点。",
            reply_markup=back_to_exchange_markup(), parse_mode='HTML',
        )
        return None
    try:
        order = history_db.get_order(order_id)
    except Exception as e:
        logger.warning('读取订单 %s 失败: %s', order_id, e)
        await query.edit_message_text(
            "❌ 交易存储不可用，老哥请稍后重试，先别重复点。",
            reply_markup=back_to_exchange_markup(), parse_mode='HTML',
        )
        return None
    if not order or order.get('tg_id') != tg_id:
        await query.edit_message_text(
            "❌ 无效的兑换订单，老哥回兑换菜单重新发起。", reply_markup=back_to_exchange_markup(),
        )
        return None
    if order.get('status') != 'created':
        # 顶部已 answer；executing/done/cancelled 一律不再 edit，避免覆盖获胜流程。
        return None
    return order


async def _handle_confirm_exchange(query, tg_id: int, order_id: str, context) -> int:
    if not order_id:
        await query.edit_message_text(
            "❌ 无效的确认数据，老哥回兑换菜单重新选。", reply_markup=back_to_exchange_markup(),
        )
        return ConversationHandler.END
    async with await _order_lock(order_id):
        order = await _created_order_for_callback(tg_id, order_id, query)
        if order is None:
            return ConversationHandler.END
        await query.edit_message_text("⏳ 正在处理兑换，老哥稍等，别重复点...")
        success, message = await perform_exchange(tg_id, order_id, context)
        result_text = format_exchange_result(success, message, order)
        # 锁一直持有到最终消息写完，后到的确认/取消只能看到非 created 状态。
        await query.edit_message_text(result_text, reply_markup=exchange_result_markup(), parse_mode='HTML')
    return ConversationHandler.END


async def _handle_cancel_exchange(query, tg_id: int, order_id: str) -> int:
    if not order_id:
        await query.edit_message_text(
            "❌ 无效的取消数据，老哥回兑换菜单重新选。", reply_markup=back_to_exchange_markup(),
        )
        return ConversationHandler.END
    async with await _order_lock(order_id):
        order = await _created_order_for_callback(tg_id, order_id, query)
        if order is None:
            return ConversationHandler.END
        cancelled = await db_cancel_order(tg_id, order_id)
        # 取消后订单已不再 created；锁内原子取消失败的场景仍给出明确返回路径。
        text = (
            "✅ 兑换已取消，没扣款，放心。" if cancelled
            else "⚠️ 订单已失效或已提交，无法取消。老哥先瞅一眼兑换结果，别重复提交。"
        )
        await query.edit_message_text(text, reply_markup=back_to_exchange_markup())
    return ConversationHandler.END


async def button_callback_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    action = query.data or ''
    tg_id = update.effective_user.id

    # 除“自定义数量”进入等待输入外，任何按钮都结束旧的等待状态，
    # 避免之后的普通数字被误当成兑换金额。
    if action == 'custom_amount':
        await query.edit_message_text(
            custom_amount_prompt(), reply_markup=custom_amount_markup(), parse_mode='HTML')
        return WAITING_FOR_CUSTOM_AMOUNT

    if action == 'back_to_main':
        await query.edit_message_text(main_menu_text(update.effective_user), reply_markup=main_menu_markup(), parse_mode='HTML')
        return ConversationHandler.END

    if action == 'query':
        await query.edit_message_text("⏳ 老哥稍等，正在查询两服积分...")
        sutang_points, mitang_points = await get_user_points(tg_id)
        await query.edit_message_text(
            query_message(sutang_points, mitang_points),
            reply_markup=query_result_markup(), parse_mode='HTML',
        )
        return ConversationHandler.END

    if action == 'history':
        await query.edit_message_text(
            await fetch_and_format_history(tg_id),
            reply_markup=history_result_markup(), parse_mode='HTML',
        )
        return ConversationHandler.END

    if action == 'show_exchange':
        await query.edit_message_text(exchange_menu_text(), reply_markup=exchange_markup(), parse_mode='HTML')
        return ConversationHandler.END

    if action == 'help':
        await help_command(update, context)
        return ConversationHandler.END

    if action == 'cancel_custom_input':
        await query.edit_message_text(
            "🚫 已取消输入，没创建兑换订单。老哥想整别的直接点。",
            reply_markup=main_menu_markup(),
        )
        return ConversationHandler.END

    if action.startswith('confirm_exchange:'):
        return await _handle_confirm_exchange(query, tg_id, action.split(':', 1)[1].strip(), context)

    if action.startswith('cancel_exchange:'):
        return await _handle_cancel_exchange(query, tg_id, action.split(':', 1)[1].strip())

    if action.startswith('exchange:'):
        try:
            amount = int(action.split(':')[1])
        except (ValueError, IndexError):
            await query.edit_message_text(
                "❌ 无效的按钮数据，老哥回兑换菜单重新选。", reply_markup=back_to_exchange_markup(),
            )
            return ConversationHandler.END
        order_id, error = await db_create_order(tg_id, amount, EXCHANGE_RATE)
        if order_id is None:
            await query.edit_message_text(
                error or "❌ 创建兑换订单失败，请稍后重试。",
                reply_markup=back_to_exchange_markup(), parse_mode='HTML',
            )
            return ConversationHandler.END
        text, keyboard = exchange_confirmation(order_id, amount, EXCHANGE_RATE)
        await query.edit_message_text(text, reply_markup=keyboard, parse_mode='HTML')
        return ConversationHandler.END

    await query.edit_message_text(
        "🤔 未知操作：这个按钮可能已经过期，老哥回主菜单重新点。",
        reply_markup=back_to_main_markup(),
    )
    return ConversationHandler.END


# --- 自定义数量 ---
async def handle_custom_amount(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    tg_id = update.effective_user.id
    text = update.message.text if update.message and update.message.text else None
    amount = None
    if text is not None:
        try:
            amount = int(text.strip())
        except ValueError:
            amount = None
    # 无效输入一律提示完整约束，方便用户直接改正。
    if amount is None or amount <= 0 or amount % EXCHANGE_RATE != 0 or amount > MAX_EXCHANGE_AMOUNT:
        await update.message.reply_text(
            "😅 这串金额不对，老哥按下面的规矩再发一次：\n\n" + custom_amount_prompt(),
            reply_markup=custom_amount_markup(), parse_mode='HTML',
        )
        return WAITING_FOR_CUSTOM_AMOUNT

    order_id, error = await db_create_order(tg_id, amount, EXCHANGE_RATE)
    if order_id is None:
        await update.message.reply_text(
            error or "❌ 创建兑换订单失败，请稍后重试。",
            reply_markup=back_to_exchange_markup(), parse_mode='HTML',
        )
        return ConversationHandler.END
    confirm_text, keyboard = exchange_confirmation(order_id, amount, EXCHANGE_RATE)
    await update.message.reply_text(confirm_text, reply_markup=keyboard, parse_mode='HTML')
    return ConversationHandler.END


async def cancel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    await update.message.reply_html(
        "🚫 操作已取消，没扣款，放心。\n\n" + main_menu_text(update.effective_user),
        reply_markup=main_menu_markup(),
    )
    return ConversationHandler.END


def _command_handlers():
    return [
        ("start", start_command),
        ("help", help_command),
        ("query", query_command),
        ("exchange", exchange_command),
        ("status", status_command),
        ("history", history_command),
        ("admin_history", admin_history_command),
        ("admin_stats", admin_stats_command),
        ("admin_user", admin_user_command),
        ("admin_reviews", admin_reviews_command),
        ("resolve", admin_resolve_command),
    ]


def _exit_conversation_on_command(handler):
    """等待自定义金额时收到命令：先执行命令，再结束会话，避免残留等待状态。"""
    @functools.wraps(handler)
    async def wrapped(update, context):
        await handler(update, context)
        return ConversationHandler.END
    return wrapped


async def unknown_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """自定义输入等待中收到未知命令：明确退出等待，不把后续数字当金额。"""
    await update.message.reply_text(
        "已退出自定义输入，没创建兑换订单。老哥重新点入口就行。",
        reply_markup=back_to_main_markup(),
    )
    return ConversationHandler.END


def build_conversation_handler() -> ConversationHandler:
    return ConversationHandler(
        entry_points=[CallbackQueryHandler(button_callback_handler, pattern='^custom_amount$')],
        states={
            WAITING_FOR_CUSTOM_AMOUNT: [
                # 等待输入时按钮仍走统一回调，由其返回 END 清理会话。
                CallbackQueryHandler(button_callback_handler),
                MessageHandler(filters.TEXT & ~filters.COMMAND, handle_custom_amount),
            ],
        },
        fallbacks=[
            CommandHandler('cancel', cancel),
            *[CommandHandler(name, _exit_conversation_on_command(handler))
              for name, handler in _command_handlers()],
            # 已知命令之后兜底所有其他命令，只执行一次并清理等待状态。
            MessageHandler(filters.COMMAND, unknown_command),
        ],
        per_message=False,
        allow_reentry=True,
    )


def register_handlers(application: Application) -> None:
    application.add_handler(build_conversation_handler())
    for name, handler in _command_handlers():
        application.add_handler(CommandHandler(name, handler))
    application.add_handler(CommandHandler("cancel", cancel))
    application.add_handler(CallbackQueryHandler(button_callback_handler))


async def _post_init(application: Application) -> None:
    user_commands = [
        ("start", "开始使用机器人"),
        ("query", "查询积分"),
        ("exchange", "开始兑换"),
        ("history", "查看交易历史"),
        ("status", "查看系统状态"),
        ("help", "获取帮助信息"),
    ]
    admin_commands = user_commands + [
        ("admin_stats", "管理员:兑换总览"),
        ("admin_user", "管理员:查单个用户"),
        ("admin_history", "管理员:最近交易"),
        ("admin_reviews", "管理员:待核对兑换"),
        ("resolve", "管理员:处理待核对兑换"),
    ]
    # 普通用户只看基础命令；管理员通过各自私聊 scope 追加管理命令。
    await application.bot.set_my_commands(
        [BotCommand(c, d) for c, d in user_commands],
        scope=BotCommandScopeDefault(),
    )
    for admin_id in ADMIN_IDS:
        try:
            await application.bot.set_my_commands(
                [BotCommand(c, d) for c, d in admin_commands],
                scope=BotCommandScopeChat(chat_id=admin_id),
            )
        except Exception as e:
            # 单个管理员 scope 失败不影响其余初始化。
            logger.warning("设置管理员 %s 命令菜单失败: %s", admin_id, e)
    logger.info("Bot 命令列表已设置")


def main() -> None:
    _setup_logging()
    if not BOT_TOKEN:
        logger.error("未找到 BOT_TOKEN！请在 config.ini 中配置。")
        return

    application = (
        Application.builder()
        .token(BOT_TOKEN)
        .post_init(_post_init)
        .post_stop(_post_stop)
        .post_shutdown(_post_shutdown)
        .build()
    )
    register_handlers(application)

    logger.info("积分兑换 Bot 正在启动...")
    application.run_polling()


if __name__ == "__main__":
    main()
