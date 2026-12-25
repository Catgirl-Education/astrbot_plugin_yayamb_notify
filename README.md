# astrbot_plugin_yayamb_notify

为 [AstrBot](https://github.com/AstrBotDevs/AstrBot) 开发的 **YAYAMB 通知与指令桥接插件**：

1. **接收 YAYAMB 平台群通知**：在 AstrBot 内启动轻量 `aiohttp` HTTP 回调服务，接收 YAYAMB `notify` 插件推送的 Bot 异常掉线、恢复上线、Runner 状态、平台重启维护及其他插件自定义通知并转发到指定 QQ 群。
2. **QQ 群 / 私聊指令控制**：支持 `/yb`（别名 `/yamb`、`/yayamb`），通过 YAYAMB Open API v1 一次性 **6 位配对码** 绑定个人令牌，权限校验完全复用 YAYAMB 后端。

## 安装与部署

1. 在 AstrBot 管理后台「插件市场 → 从 Git 仓库安装」填入本仓库地址：
   `https://github.com/Catgirl-Education/astrbot_plugin_yayamb_notify`
2. 若 AstrBot 运行在 Docker 容器中且 YAYAMB 运行在宿主机（如 macOS）：
   - 在 AstrBot 的 `docker-compose.yml` 中仅向宿主机本地回环暴露 Webhook 端口：
     ```yaml
     ports:
       - "127.0.0.1:8765:8765"
     ```
   - 插件配置中的 `yayamb_api_url` 填写 `http://host.docker.internal:3000`（按实际端口调整）。
3. 在 AstrBot 插件配置面板设置 `webhook_secret`（与 YAYAMB 后台「QQ 通知中心」保持一致），并在目标 QQ 管理群里由 AstrBot 管理员发送一次：
   ```
   /yb bindgroup admin
   ```
   即可自动采集该群的 `unified_msg_origin` 并启用通知推送。

## 指令列表

前缀为 `/yb`（同样支持 `/yamb`、`/yayamb`）：

- `/yb bind <6位配对码>` — 绑定当前 QQ 到 YAYAMB 账号（配对码在网页「个人设置 → API 令牌」生成，一次性消费）
- `/yb unbind` — 解除绑定并吊销本地令牌
- `/yb whoami` — 查看当前绑定的 YAYAMB 账号与角色
- `/yb list` / `/yb status` — 查看当前账号有权查看的 Bot 在线状态
- `/yb start <Bot名>` — 启动自己名下的 Bot
- `/yb stop <Bot名>` — 停止自己名下的 Bot
- `/yb say <Bot名> <消息或/命令>` — 让 Bot 在游戏内发言或执行命令（群聊自动拦截登录/改密/私聊类敏感命令）
- `/yb bindgroup [admin|user]` — 仅 AstrBot 管理员可用，登记当前 QQ 群为管理群或普通用户群

## 安全说明

- 本仓库不包含任何密钥、群号或服务器地址；所有运行时绑定数据均通过 `StarTools.get_data_dir()` 保存在 AstrBot 数据目录（与插件代码分离，更新插件不会丢失）。
- Webhook 回调使用 `Authorization: Bearer <webhook_secret>` 恒定时间比对校验。
