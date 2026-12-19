# main.py
import asyncio
import configparser
import logging
import os
import random
from logging.handlers import RotatingFileHandler
from datetime import datetime
from html import escape
from typing import Tuple

from telegram import BotCommand, Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    Application, CommandHandler, ContextTypes, CallbackQueryHandler,
    ConversationHandler, MessageHandler, filters,
)

from history import history_db
from credit_api import CreditQueryStatus
from db_simple import (
    INVALID_ORDER_MESSAGE,
    cancel_order as db_cancel_order,
    create_order as db_create_order,
    get_user_points,
    perform_exchange as db_perform_exchange,
    ExchangeReviewRequired,
)

logger = logging.getLogger(__name__)

MAX_EXCHANGE = 1_000_000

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
        label += f"\n交易编号: {record['transaction_id']}"
    return label


def exchange_review_detail(record) -> str:
    if record['status'] not in ('pending', 'unknown', 'refund_failed'):
        return ''
    stage = {'debit': '酥糖扣款', 'credit': '蜜糖加款', 'refund': '酥糖退款'}.get(
        record.get('stage'), '未知阶段',
    )
    return f"\n阶段: {stage}\n说明: {record.get('detail') or '需要核对'}"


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
            user_link = f'<a href="tg://user?id={user_id}">{display_name}</a>'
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
        [InlineKeyboardButton("📊 查询积分", callback_data='query')],
        [InlineKeyboardButton("🔄 开始兑换", callback_data='show_exchange')],
        [InlineKeyboardButton("📜 查看历史", callback_data='history')],
        [InlineKeyboardButton("📖 获取帮助", callback_data='help')],
    ])


def main_menu_text(user) -> str:
    return (f"你好 {user.mention_html()}！\n\n"
            "欢迎使用积分兑换机器人。\n"
            "⚠️ <b>注意：本系统仅支持单向兑换</b>\n"
            "🍬 酥糖服(酥值) → 🍯 蜜糖服(蜜糖值)\n\n"
            "📌 <b>可用命令：</b>\n"
            "/query - 查询你在两个服的积分\n"
            "/exchange - 点击按钮或输入数量进行兑换\n"
            "/history - 查看最近的交易记录\n"
            "/help - 获取帮助信息")


def help_message() -> str:
    return ("📖 <b>帮助信息 - 单向兑换系统</b>\n\n"
            "⚠️ <b>重要说明：</b>本系统仅支持从酥糖服兑换到蜜糖服\n"
            "🍬 酥糖服(酥值) → 🍯 蜜糖服(蜜糖值)\n"
            "反向兑换(蜜糖→酥糖)暂不支持！\n\n"
            f"<b>兑换比例:</b> {EXCHANGE_RATE} 酥值 = 1 蜜糖值\n\n"
            "<b>命令详解:</b>\n"
            "1. <code>/exchange</code> - 显示快捷兑换按钮\n"
            "2. <code>/history</code> - 查看最近 10 条兑换记录\n"
            "3. <code>/query</code> - 查询两个服的当前积分")


def _credit_status_text(result, unit_name: str) -> str:
    """把查询分类转换为用户提示，不向上游用户展示原始异常或 token。"""
    if result.status is CreditQueryStatus.OK:
        return f"{unit_name}: <code>{result.credit}</code>"
    if result.status is CreditQueryStatus.NOT_BOUND:
        return "❌ 尚未注册或绑定 Telegram 账号"
    if result.status is CreditQueryStatus.UNAVAILABLE:
        return "⚠️ 服务暂时不可用，请稍后重试"
    return "❌ 返回数据异常，请联系管理员"


def query_message(sutang_result, mitang_result) -> str:
    parts = [
        "📊 <b>您的积分信息</b>\n",
        f"🍬 <b>酥糖服</b>\n   {_credit_status_text(sutang_result, '酥值')}\n",
        f"🍯 <b>蜜糖服</b>\n   {_credit_status_text(mitang_result, '蜜糖值')}",
    ]
    if sutang_result.status is CreditQueryStatus.OK:
        parts.append(
            f"\n💰 <b>可兑换数量</b>\n   最多可兑换 "
            f"<code>{sutang_result.credit // EXCHANGE_RATE}</code> 蜜糖值"
        )
    if CreditQueryStatus.NOT_BOUND in (sutang_result.status, mitang_result.status):
        parts.append("\n请先在相应服务器注册或绑定 Telegram 账号后再进行兑换。")
    return "\n".join(parts)


def history_message(records, stats) -> str:
    if not records:
        return "📜 **交易记录**\n\n暂无交易记录。\n使用 /exchange 开始兑换！"
    parts = ["📜 **最近交易记录**\n\n"]
    for i, r in enumerate(records, 1):
        ts = datetime.fromisoformat(r['timestamp']).strftime('%m-%d %H:%M')
        label = exchange_record_status(r)
        if r['status'] == 'success':
            parts.append(f"{i}. {ts} {label}\n   {r['sutang_change']}酥值 → {r['mitang_change']}蜜糖值\n\n")
        else:
            parts.append(f"{i}. {ts} {label}\n\n")
    if stats['total_exchanges'] > 0:
        parts.append(f"📊 **统计**\n总兑换次数: {stats['total_exchanges']}\n"
                     f"累计兑换: {abs(stats['total_sutang'])}酥值 → {stats['total_mitang']}蜜糖值")
    return "".join(parts)


async def fetch_and_format_history(tg_id: int, limit: int = 10) -> str:
    if not history_db:
        return "❌ 历史记录功能暂时不可用"
    records = history_db.get_user_history(tg_id, limit=limit)
    stats = history_db.get_statistics(tg_id)
    return history_message(records, stats)


# --- 核心业务 ---
def _order_for_notification(order_id: str):
    if history_db is None:
        return None
    try:
        return history_db.get_order(order_id)
    except Exception as e:
        logger.error('读取订单通知明细失败，异常类型=%s', type(e).__name__)
        return None


async def perform_exchange(tg_id: int, order_id: str, context: ContextTypes.DEFAULT_TYPE) -> Tuple[bool, str]:
    # 通知金额也只能来自订单，不能信任按钮回调中的任何金额。
    order = _order_for_notification(order_id)
    amount = order['amount'] if order else None
    amount_added = order['amount_added'] if order else None
    order_detail = (
        f'兑换: <code>{amount}</code> 酥值 → <code>{amount_added}</code> 蜜糖值\n'
        if order else f'订单号: <code>{escape(order_id)}</code>\n'
    )
    try:
        success, message = await db_perform_exchange(tg_id, order_id)
        if success:
            if order is None:
                logger.error('兑换成功但订单通知明细不可用 order_id=%s', order_id)
            await send_admin_notification(
                context,
                f"🎉 <b>兑换成功通知</b>\n\n用户 ID: <code>{tg_id}</code>\n{order_detail}",
            )
            if order is not None and tg_id not in ADMIN_IDS:
                await send_group_notification(context, tg_id, amount, amount_added)
        return success, message
    except ExchangeReviewRequired as e:
        logger.warning('兑换待核对 tg=%s %s', tg_id, e)
        await send_admin_notification(
            context,
            f'🚨 <b>兑换需要核对</b>\n用户 ID: <code>{tg_id}</code>\n'
            f'{order_detail}<code>{escape(str(e))}</code>',
        )
        return False, (
            '⚠️ 兑换需要管理员核对，请勿重复提交。\n'
            f'交易编号：{e.transaction_id}\n'
            '已尝试通知管理员；如需帮助，请提供以上交易编号。'
        )
    except Exception as e:
        logger.error("兑换操作出错，异常类型=%s", type(e).__name__)
        await send_admin_notification(
            context,
            f"🚨 <b>兑换系统错误</b>\n\n用户 ID: <code>{tg_id}</code>\n"
            f"{order_detail}错误信息: <code>{escape(str(e))}</code>",
        )
        return False, "❌ 兑换失败：发生内部错误，请联系管理员。"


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
    await update.message.reply_text("⏳ 正在查询您的积分，请稍候...")
    sutang_points, mitang_points = await get_user_points(tg_id)
    await update.message.reply_html(query_message(sutang_points, mitang_points))


async def history_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    tg_id = update.effective_user.id
    await update.message.reply_text(await fetch_and_format_history(tg_id), parse_mode='Markdown')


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
    parts = ["📊 **所有交易记录**\n\n"]
    for i, r in enumerate(records, 1):
        ts = datetime.fromisoformat(r['timestamp']).strftime('%m-%d %H:%M')
        label = exchange_record_status(r)
        parts.append(f"{i}. {ts} 用户{r['tg_id']} {label}{exchange_review_detail(r)}\n   申请: {r['sutang_change']}酥值 → {r['mitang_change']}蜜糖值\n\n")
    # 交易编号和待核对说明较长，按条分页，避免超过 Telegram 的消息长度限制。
    for offset in range(1, len(parts), 5):
        await update.message.reply_text('📊 所有交易记录\n\n' + ''.join(parts[offset:offset + 5]))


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
        label = f"{nm} " if nm else ""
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
    head = f"👤 <b>{name}</b> <code>{target}</code>" if name else f"👤 用户 <code>{target}</code>"
    lines = [head, "",
             f"兑换次数: <code>{stats['total_exchanges']}</code>",
             f"累计: <code>{abs(stats['total_sutang'])}</code> 酥值 → <code>{stats['total_mitang']}</code> 蜜糖值", ""]
    if recs:
        lines.append("<b>最近记录</b>")
        for r in recs:
            ts = datetime.fromisoformat(r['timestamp']).strftime('%m-%d %H:%M')
            label = exchange_record_status(r)
            lines.append(f"{ts} {escape(label + exchange_review_detail(r))} | 申请: {r['sutang_change']}酥→{r['mitang_change']}蜜糖")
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
    await update.message.reply_text("请选择要兑换的金额:", reply_markup=exchange_markup())


async def status_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_html(
        "🔧 <b>兑换系统状态</b>\n\n"
        f"🍬→🍯 兑换比例: {EXCHANGE_RATE}:1\n"
        "📊 兑换方向: 酥糖服 → 蜜糖服\n"
        "⚠️ 状态: 单向兑换（仅支持酥糖换蜜糖）\n\n"
        "使用 /exchange 选择按钮或输入数量进行兑换")


def exchange_markup() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton(f"兑换 {EXCHANGE_RATE * 20} 酥值", callback_data=f'exchange:{EXCHANGE_RATE * 20}')],
        [InlineKeyboardButton(f"兑换 {EXCHANGE_RATE * 100} 酥值", callback_data=f'exchange:{EXCHANGE_RATE * 100}')],
        [InlineKeyboardButton(f"兑换 {EXCHANGE_RATE * 200} 酥值", callback_data=f'exchange:{EXCHANGE_RATE * 200}')],
        [InlineKeyboardButton("🔢 自定义数量", callback_data='custom_amount')],
        [InlineKeyboardButton("🔙 返回主菜单", callback_data='back_to_main')],
    ])


def exchange_confirmation_text(amount: int) -> str:
    return (
        f"⚠️ <b>请确认兑换信息</b>\n\n"
        f"您将兑换 <code>{amount}</code> 酥值\n"
        f"您将获得 <code>{amount // EXCHANGE_RATE}</code> 蜜糖值\n\n"
        f"🍬 酥糖服 → 🍯 蜜糖服\n比例: {EXCHANGE_RATE}:1\n\n"
        "确认有效期为 10 分钟，确认按钮仅可提交一次。\n请确认您的操作："
    )


def exchange_confirmation_markup(order_id: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("✅ 确认兑换", callback_data=f'confirm_exchange:{order_id}'),
         InlineKeyboardButton("❌ 取消", callback_data=f'cancel_exchange:{order_id}')],
        [InlineKeyboardButton("🔙 返回", callback_data='show_exchange')],
    ])


# --- 按钮回调 ---
async def button_callback_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    action = query.data
    tg_id = update.effective_user.id

    if action == 'back_to_main':
        await query.edit_message_text(main_menu_text(update.effective_user), reply_markup=main_menu_markup(), parse_mode='HTML')
        return

    if action == 'query':
        await query.edit_message_text("⏳ 正在查询您的积分，请稍候...")
        sutang_points, mitang_points = await get_user_points(tg_id)
        await query.edit_message_text(query_message(sutang_points, mitang_points), reply_markup=main_menu_markup(), parse_mode='HTML')
        return

    if action == 'history':
        await query.edit_message_text(await fetch_and_format_history(tg_id), reply_markup=main_menu_markup(), parse_mode='Markdown')
        return

    if action == 'show_exchange':
        await query.edit_message_text("请选择要兑换的金额:", reply_markup=exchange_markup())
        return

    if action == 'help':
        await help_command(update, context)
        return

    if action == 'custom_amount':
        await query.edit_message_text("请输入您想要兑换的酥值数量（正整数）:\n\n输入 /cancel 可随时取消并返回主菜单。")
        return WAITING_FOR_CUSTOM_AMOUNT

    if action.startswith('confirm_exchange:'):
        order_id = action.split(':', 1)[1]
        if not order_id:
            await query.edit_message_text("❌ 无效的确认数据。")
            return
        await query.edit_message_text("⏳ 正在处理兑换，请稍候...")
        success, message = await perform_exchange(tg_id, order_id, context)
        await query.edit_message_text(message)
        return

    if action.startswith('cancel_exchange:'):
        order_id = action.split(':', 1)[1]
        cancelled = bool(order_id) and await db_cancel_order(tg_id, order_id)
        if cancelled:
            text = "🚫 兑换已取消。"
        else:
            text = INVALID_ORDER_MESSAGE
        await query.edit_message_text(
            text + "\n\n" + main_menu_text(update.effective_user),
            reply_markup=main_menu_markup(), parse_mode='HTML',
        )
        return

    if action.startswith('exchange:'):
        try:
            amount = int(action.split(':')[1])
        except (ValueError, IndexError):
            await query.edit_message_text("❌ 无效的按钮数据。")
            return
        order_id, error = await db_create_order(tg_id, amount, EXCHANGE_RATE)
        if order_id is None:
            await query.edit_message_text(error, reply_markup=exchange_markup())
            return
        await query.edit_message_text(
            exchange_confirmation_text(amount),
            reply_markup=exchange_confirmation_markup(order_id), parse_mode='HTML',
        )
        return

    await query.edit_message_text("❌ 未知操作。")


# --- 自定义数量 ---
async def handle_custom_amount(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    text = update.message.text if update.message and update.message.text else None
    if text is None:
        await update.message.reply_text("❌ 请输入数字，或输入 /cancel 取消。")
        return WAITING_FOR_CUSTOM_AMOUNT
    try:
        amount = int(text.strip())
    except ValueError:
        await update.message.reply_text("❌ 输入无效，请输入一个正整数。\n或输入 /cancel 取消。")
        return WAITING_FOR_CUSTOM_AMOUNT
    if amount <= 0:
        await update.message.reply_text("❌ 请输入一个正整数，或输入 /cancel 取消。")
        return WAITING_FOR_CUSTOM_AMOUNT
    if amount % EXCHANGE_RATE != 0:
        await update.message.reply_text(f"❌ 兑换数量必须是 {EXCHANGE_RATE} 的整数倍。\n请重新输入，或 /cancel 取消。")
        return WAITING_FOR_CUSTOM_AMOUNT
    if amount > MAX_EXCHANGE:
        await update.message.reply_text(f"❌ 单次兑换不能超过 {MAX_EXCHANGE} 酥值。")
        return WAITING_FOR_CUSTOM_AMOUNT

    order_id, error = await db_create_order(update.effective_user.id, amount, EXCHANGE_RATE)
    if order_id is None:
        await update.message.reply_text(error)
        return WAITING_FOR_CUSTOM_AMOUNT
    await update.message.reply_text(
        exchange_confirmation_text(amount),
        reply_markup=exchange_confirmation_markup(order_id), parse_mode='HTML',
    )
    return ConversationHandler.END


async def cancel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    await update.message.reply_html("🚫 操作已取消。\n\n" + main_menu_text(update.effective_user), reply_markup=main_menu_markup())
    return ConversationHandler.END


async def _post_init(application: Application) -> None:
    commands = [
        ("start", "开始使用机器人"),
        ("query", "查询积分"),
        ("exchange", "开始兑换"),
        ("history", "查看交易历史"),
        ("status", "查看系统状态"),
        ("help", "获取帮助信息"),
        ("admin_stats", "管理员:兑换总览"),
        ("admin_user", "管理员:查单个用户"),
        ("admin_history", "管理员:最近交易"),
        ("admin_reviews", "管理员:待核对兑换"),
        ("admin_resolve", "管理员:处理待核对兑换"),
    ]
    await application.bot.set_my_commands([BotCommand(c, d) for c, d in commands])
    logger.info("Bot 命令列表已设置")


def main() -> None:
    _setup_logging()
    if not BOT_TOKEN:
        logger.error("未找到 BOT_TOKEN！请在 config.ini 中配置。")
        return

    application = Application.builder().token(BOT_TOKEN).post_init(_post_init).build()

    conv_handler = ConversationHandler(
        entry_points=[CallbackQueryHandler(button_callback_handler, pattern='^custom_amount$')],
        states={WAITING_FOR_CUSTOM_AMOUNT: [MessageHandler(filters.TEXT & ~filters.COMMAND, handle_custom_amount)]},
        fallbacks=[CommandHandler('cancel', cancel)],
    )
    application.add_handler(conv_handler)
    application.add_handler(CommandHandler("start", start_command))
    application.add_handler(CommandHandler("help", help_command))
    application.add_handler(CommandHandler("query", query_command))
    application.add_handler(CommandHandler("exchange", exchange_command))
    application.add_handler(CommandHandler("status", status_command))
    application.add_handler(CommandHandler("history", history_command))
    application.add_handler(CommandHandler("admin_history", admin_history_command))
    application.add_handler(CommandHandler("admin_stats", admin_stats_command))
    application.add_handler(CommandHandler("admin_user", admin_user_command))
    application.add_handler(CommandHandler("admin_reviews", admin_reviews_command))
    application.add_handler(CommandHandler("resolve", admin_resolve_command))
    application.add_handler(CallbackQueryHandler(button_callback_handler))

    logger.info("积分兑换 Bot 正在启动...")
    application.run_polling()


if __name__ == "__main__":
    main()
