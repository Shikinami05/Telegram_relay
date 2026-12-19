# Telegram_relay

一个 Telegram 双向私聊机器人。把机器人的链接发给别人，对方就能给你留言。你在 Telegram 里直接回复，机器人会把消息送回给对方，无需公开你的个人账号。

## 怎么收发消息

1. **收留言**。用管理员账号打开机器人，发送 `/start`，点「未讀留言」查看新消息。
2. **只回一句**。长按或右键点击机器人转来的那条留言，选择 Telegram 的「回复」，输入内容并发送。
3. **连续聊天**。在会话里点「持續回覆」。接下来直接发送的消息都会转给这个人，聊完点「退出回覆」。

只打开会话不会开启连续回复。多人管理时，每个人的回复对象互相独立，但未读状态共享。

文件路径和以斜杠开头的媒体说明可以直接回复。编辑已送出的回复不会同步到对方，请另发更正。连续发送同一相册时，15 秒内只计一次频控、回执一次，每张图片仍单独处理。

> 「刪除會話」只会把会话从所有管理员的列表移除，历史记录仍会保留。对方再次留言，会话就会重新出现。

机器人只处理私聊，支持文字、图片、视频、文件、语音和贴图等。界面使用繁体中文，消息保留原文。

## 已经装好了？

日常维护在 VPS 上执行。仅使用机器人聊天时，无需登录服务器。

| 想做什么 | 命令 |
| --- | --- |
| 检查服务是否正常 | `sudo tg-bot status` |
| 查看当前版本 | `sudo tg-bot version` |
| 备份聊天数据库 | `sudo tg-bot backup` |
| 更新到最新稳定版 | `sudo tg-bot update` |
| 查看最近 50 行日志 | `sudo tg-bot logs 50` |
| 检查 Telegram 消息推送 | `sudo tg-bot webhook` |

## 第一次安装

准备一台 Debian 或 Ubuntu 服务器（Python 3.10 以上）、一个指向服务器的域名、从 [BotFather](https://t.me/BotFather) 获取的 Bot Token，以及管理员的 Telegram 数字 ID。用有 sudo 权限的普通用户登录。

### 1. 下载项目

这是私有仓库。先确保服务器上的当前用户已安装 Git，并能通过 SSH 读取本仓库，例如使用只读部署密钥。安装和后续更新都需要这个权限。

```bash
git clone git@github.com:Shikinami05/Telegram_relay.git ~/tg-bot
cd ~/tg-bot
sudo bash scripts/install.sh --version latest
```

### 2. 按提示填写配置

- **Bot Token** 填 BotFather 发给你的令牌，只在服务器上输入。
- **管理员 ID** 填你自己的数字 ID，不能填 `@用户名`。
- **Webhook URL** 是 Telegram 推送消息的地址。用自己的域名替换下面的示例域名。

| HTTPS 端口 | Webhook URL 示例 |
| --- | --- |
| 默认用 443 | `https://bot.example.com/tg/webhook` |
| 443 已被占用时用 8443 | `https://bot.example.com:8443/tg/webhook` |

默认使用本地广告过滤，繁简体比对不改写原文。负责人可在「設定 → 防廣告」启用 AI。待审核的文字、媒体说明和隐藏链接会发送给所选服务商，不发送历史消息或媒体文件。

AI 模式下，管理员成功回复过的联系人免 AI 审核，黑名单与已启用的自定义封锁规则仍然优先。只打招呼、标为已读或手动放行不会获得免审资格。仅使用本地过滤时，所有人都按本地规则处理。

### 3. 配置 HTTPS 并试发消息

把命令里的域名和证书邮箱换成自己的，端口与上一步保持一致。

```bash
sudo bash scripts/configure-nginx.sh bot.example.com admin@example.com 443
sudo tg-bot status
```

确认健康检查显示 `"ok":true`。用管理员账号发送 `/start`，再用另一个非管理员账号给机器人发一句「你好」。管理员收到后用「回复」回一句，另一个账号收到回复就说明双向收发正常。

## 常见问题

- **收不到留言？** 先用 `sudo tg-bot webhook` 检查域名和端口，再到「設定」查看「暫存留言」，疑似广告可能被暂存。
- **更新时提示无权访问仓库？** 在安装目录执行 `git remote -v`，检查地址和部署密钥。旧版安装脚本会把地址改回 HTTPS，私有部署请使用上面的 SSH 方式。
- **要迁移服务器？** 先备份数据库，另行安全保存 `.env`。不要把令牌、数据库或备份提交到 GitHub。

[旧版详细手册](https://github.com/Shikinami05/Telegram_relay/blob/a973b4cf26f24146abc9f79f8554112f0701d775/README.md) 保留了环境变量、审核规则、回滚和开发测试说明。旧手册中的公开下载命令不适用于当前私有仓库。
