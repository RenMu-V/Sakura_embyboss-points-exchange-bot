# credit_api.py
"""两个积分服的 HTTP API 客户端。

安全要点:
- api token 仍走 URL query(与服务器接口约定一致),但**绝不打进日志**。
- 复用同一个 aiohttp.ClientSession(连接池),不再每次请求新建 session。
"""
import aiohttp
import asyncio
import logging
import configparser
import os
from dataclasses import dataclass
from enum import Enum
from typing import Optional

logger = logging.getLogger(__name__)

_CONFIG_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'config.ini')
_SECTIONS = {'sutang': 'api_sutang', 'mitang': 'api_mitang'}


class CreditUpdateStatus(Enum):
    SUCCESS = 'success'
    FAILED = 'failed'
    UNKNOWN = 'unknown'


class CreditQueryStatus(Enum):
    OK = 'ok'
    NOT_BOUND = 'not_bound'
    UNAVAILABLE = 'unavailable'
    INVALID = 'invalid'


@dataclass(frozen=True)
class CreditQueryResult:
    status: CreditQueryStatus
    credit: Optional[int] = None
    reason: str = ''


@dataclass(frozen=True)
class CreditUpdateResult:
    status: CreditUpdateStatus
    reason: str = ''

    def __bool__(self):
        raise TypeError('请显式检查积分更新结果的 status')


class CreditAPIClient:
    def __init__(self, server_type: str):
        if server_type not in _SECTIONS:
            raise ValueError("server_type 必须是 'sutang' 或 'mitang'")
        self.server_type = server_type
        cfg = configparser.ConfigParser()
        cfg.read(_CONFIG_PATH, encoding='utf-8')
        section = _SECTIONS[server_type]
        if section not in cfg:
            raise ValueError(f"config.ini 缺少 [{section}] 节")
        self.base_url = cfg[section]['base_url'].rstrip('/')
        self.api_token = cfg[section]['api_token']
        # 只有上游保证“拒绝且未修改积分”的业务码才能加入此配置。
        self.definite_failure_codes = frozenset(
            int(code.strip())
            for code in cfg[section].get('definite_failure_codes', '').split(',')
            if code.strip()
        )
        if 200 in self.definite_failure_codes:
            raise ValueError('definite_failure_codes 不能包含成功码 200')
        self.not_bound_codes = frozenset(
            int(code.strip())
            for code in cfg[section].get('not_bound_codes', '').split(',')
            if code.strip()
        )
        self._session: Optional[aiohttp.ClientSession] = None

    def _session_or_create(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=12))
        return self._session

    async def close(self) -> None:
        if self._session is not None and not self._session.closed:
            await self._session.close()

    def _safe_reason(self, reason: str) -> str:
        """避免上游文案意外回显配置中的 token。"""
        if self.api_token:
            return reason.replace(self.api_token, '[已隐藏]')
        return reason

    async def get_user_credit(self, tg_id: int) -> CreditQueryResult:
        try:
            url = f"{self.base_url}/user/user_info"
            session = self._session_or_create()
            async with session.get(url, params={"token": self.api_token, "tg": str(tg_id)}) as resp:
                logger.info("%s get_user_credit tg=%s status=%s", self.server_type, tg_id, resp.status)
                if resp.status != 200:
                    logger.warning("%s 查询积分 HTTP %s", self.server_type, resp.status)
                    return CreditQueryResult(CreditQueryStatus.UNAVAILABLE, reason=f'HTTP {resp.status}')
                try:
                    data = await resp.json()
                except (aiohttp.ClientConnectionError, aiohttp.ClientPayloadError,
                        asyncio.TimeoutError, OSError) as e:
                    logger.warning("%s 查询积分响应读取中断，异常类型=%s", self.server_type, type(e).__name__)
                    return CreditQueryResult(CreditQueryStatus.UNAVAILABLE, reason='积分服务响应中断')
                except Exception:
                    logger.warning("%s 查询积分响应无法解析为 JSON", self.server_type)
                    return CreditQueryResult(CreditQueryStatus.INVALID, reason='响应不是有效 JSON')

                if not isinstance(data, dict):
                    return CreditQueryResult(CreditQueryStatus.INVALID, reason='响应结构异常')
                code = data.get('code')
                if type(code) is not int:
                    return CreditQueryResult(CreditQueryStatus.INVALID, reason='业务码格式异常')
                if code == 200:
                    balance_data = data.get('data')
                    if not isinstance(balance_data, dict) or 'iv' not in balance_data:
                        return CreditQueryResult(CreditQueryStatus.INVALID, reason='响应缺少积分余额')
                    credit = balance_data['iv']
                    if type(credit) is not int or credit < 0:
                        return CreditQueryResult(CreditQueryStatus.INVALID, reason='积分余额格式异常')
                    return CreditQueryResult(CreditQueryStatus.OK, credit=credit)
                if code in self.not_bound_codes:
                    message = data.get('message', '')
                    if not isinstance(message, str):
                        message = ''
                    detail = self._safe_reason(message.strip())[:120]
                    reason = f'尚未注册或绑定{": " + detail if detail else ""}'
                    return CreditQueryResult(CreditQueryStatus.NOT_BOUND, reason=reason)
                message = data.get('message', '')
                if not isinstance(message, str):
                    message = ''
                message = self._safe_reason(message.strip())[:120]
                reason = f'业务码 {code}' + (f'：{message}' if message else '')
                return CreditQueryResult(CreditQueryStatus.INVALID, reason=reason)
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as e:
            # 请求 URL 含 token，日志仅记录异常类型。
            logger.warning("%s 查询积分暂不可用，异常类型=%s", self.server_type, type(e).__name__)
            return CreditQueryResult(CreditQueryStatus.UNAVAILABLE, reason='积分服务暂时不可用')
        except Exception as e:
            logger.error("%s 查询积分发生异常，异常类型=%s", self.server_type, type(e).__name__)
            return CreditQueryResult(CreditQueryStatus.INVALID, reason='查询响应异常')

    async def update_user_credit(self, tg_id: int, credit_change: int) -> CreditUpdateResult:
        try:
            url = f"{self.base_url}/user/update_credit"
            session = self._session_or_create()
            async with session.post(
                url,
                params={"token": self.api_token},
                json={"tg": str(tg_id), "credit": credit_change},
                headers={"Content-Type": "application/json"},
                allow_redirects=False,
            ) as resp:
                logger.info("%s update_credit tg=%s delta=%s status=%s",
                            self.server_type, tg_id, credit_change, resp.status)
                if resp.status == 200:
                    result = await resp.json()
                    if isinstance(result, dict):
                        code = result.get('code')
                        if type(code) is int and code == 200:
                            return CreditUpdateResult(CreditUpdateStatus.SUCCESS)
                        if type(code) is int and code in self.definite_failure_codes:
                            return CreditUpdateResult(CreditUpdateStatus.FAILED, f'接口明确拒绝，业务码 {code}')
                    return CreditUpdateResult(CreditUpdateStatus.UNKNOWN, '响应未能确认积分更新结果')
                else:
                    logger.error("%s HTTP %s", self.server_type, resp.status)
                return CreditUpdateResult(CreditUpdateStatus.UNKNOWN, f'HTTP {resp.status}，无法确认是否已执行')
        except aiohttp.ClientConnectorError:
            # 连接尚未建立，请求未送达；异常文本可能含带 token 的 URL。
            logger.warning('%s update_user_credit 连接未建立', self.server_type)
            return CreditUpdateResult(CreditUpdateStatus.FAILED, '连接未建立，请求未送达')
        except Exception as e:
            logger.error('%s update_user_credit 结果未知: %s', self.server_type, type(e).__name__)
            return CreditUpdateResult(CreditUpdateStatus.UNKNOWN, f'请求异常：{type(e).__name__}')


sutang_api = CreditAPIClient('sutang')
mitang_api = CreditAPIClient('mitang')
