# Sakura_embyboss 积分兑换机器人

用于两个积分服务之间兑换积分的 Telegram 机器人。当前支持从来源服务兑换到目标服务；其他积分系统可根据 API 接口进行适配。

## 你需要准备

- 一台已安装 Docker 和 Docker Compose 的服务器。
- 一个 Telegram Bot Token（通过 [@BotFather](https://t.me/BotFather) 创建）。
- 两个积分服务的 API 地址和 API Token。
- 管理员的 Telegram 用户 ID。

## 安装

```bash
git clone https://github.com/RenMu-V/Sakura_embyboss-points-exchange-bot.git
cd Sakura_embyboss-points-exchange-bot
cp config.example.ini config.ini
```

编辑 `config.ini`，按下面的说明填写配置，然后启动：

```bash
mkdir -p data logs
sudo chown -R 10001:10001 data logs
docker compose up -d --build
```

查看运行日志：

```bash
docker compose logs -f
```

## 配置

打开 `config.ini`，填写以下项目：

| 配置 | 填写内容 |
| --- | --- |
| `[telegram]` 的 `token` | Telegram Bot Token |
| `[api_sutang]` | 来源服务的 API 地址和 Token |
| `[api_mitang]` | 目标服务的 API 地址和 Token |
| API 配置中的 `not_bound_codes` | 可选。该服务以 HTTP 200 返回时，表示用户尚未注册或绑定的业务码。多个值用英文逗号分隔，默认留空 |
| `[settings]` 的 `exchange_rate` | 兑换比例。例如 `5` 表示 5 个来源积分兑换 1 个目标积分 |
| `[admin]` 的 `user_ids` | 管理员 Telegram 用户 ID；多人用英文逗号分隔 |
| `[notification]` 的 `group_ids` | 可选的通知群组 ID；多个群组用英文逗号分隔 |

请勿将填有真实 Token 的 `config.ini` 上传到公开仓库。

## 使用机器人

- `/start`：打开机器人菜单。
- `/query`：查看两边的积分余额。
- `/exchange`：选择兑换金额并确认。
- `/history`：查看自己的兑换记录。

兑换确认订单有效期为 10 分钟，每个确认按钮只能成功提交一次。订单过期或已提交后，需要重新发起兑换。

管理员还可以使用 `/admin_history`、`/admin_stats` 和 `/admin_user <用户ID>` 查看记录与统计。

## 异常交易

如果积分服务响应超时，导致无法确认是否已处理，机器人会暂停该笔交易，显示交易编号并通知管理员。为避免重复扣款或重复到账，该用户需要先完成核对才能继续兑换。

余额查询会区分用户尚未注册或绑定、积分服务暂时不可用和服务响应数据异常。`not_bound_codes` 命中的业务码会显示为尚未绑定；网络连接失败、超时或非成功 HTTP 状态会提示服务暂不可用；其他格式错误或未识别的业务错误码会提示联系管理员。查询未成功时不会发起积分扣款或加款。

管理员先检查来源服务和目标服务的实际流水，再执行：

```text
/admin_reviews
/resolve <交易编号> <success|failed|refunded|resolved> [备注]
```

选择与实际处理结果相符的状态。`/resolve` 只更新本机器人的记录，不会修改积分服务中的积分。

## 更新

更新前先备份 `config.ini` 和 `data/`，然后在项目目录运行：

```bash
git pull
docker compose up -d --build
```

`config.ini`、`data/` 和 `logs/` 不会包含在镜像中；兑换记录保存在 `data/`。

当前订单串行锁为单进程实现，同一 data 目录只能运行一个 Bot 实例；不要让多个副本共享同一 SQLite。

## 进阶：积分服务 API

来源服务和目标服务需要提供以下接口：

- 查询：`GET /user/user_info?token=...&tg=...`，成功时返回 `{"code":200,"data":{"iv":积分余额}}`。
- 更新：`POST /user/update_credit?token=...`，JSON 内容为 `{"tg":"用户ID","credit":变更积分}`。正数表示加分，负数表示扣分；成功时返回整数 `"code":200`。

其他错误默认视为“处理结果未知”，不会据此自动退款。只有确认某个业务错误码一定代表积分未修改，才可将它填写到对应服务的 `definite_failure_codes`。

## 本地测试

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
cp config.example.ini config.ini
.venv/bin/python -m unittest discover -s tests -v
```

测试使用模拟接口和临时数据库，不会调用真实积分服务。

## 许可证

[MIT](LICENSE)。

## 致谢

感谢花花的 [Sakura_embyboss](https://github.com/berry8838/Sakura_embyboss) 项目，以及 [python-telegram-bot](https://github.com/python-telegram-bot/python-telegram-bot) 项目。
