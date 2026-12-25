from __future__ import annotations

import asyncio
import hmac
import json
import os
import re
import time
from pathlib import Path
from typing import Any

import aiohttp
from aiohttp import web

try:
    from astrbot.api import AstrBotConfig, logger
    from astrbot.api.event import AstrMessageEvent, MessageChain, filter
    from astrbot.api.star import Context, Star, StarTools
except ImportError:  # pragma: no cover - allows offline unit testing without AstrBot installed
    AstrBotConfig = dict  # type: ignore[misc,assignment]
    Context = Any  # type: ignore[misc,assignment]

    class _DummyLogger:
        def info(self, *args: Any, **kwargs: Any) -> None: ...
        def warning(self, *args: Any, **kwargs: Any) -> None: ...
        def error(self, *args: Any, **kwargs: Any) -> None: ...

    logger = _DummyLogger()

    class Star:  # type: ignore[no-redef]
        def __init__(self, context: Any = None) -> None:
            self.context = context

    class StarTools:  # type: ignore[no-redef]
        @staticmethod
        def get_data_dir() -> Path:
            return Path(".")

    class MessageChain:  # type: ignore[no-redef]
        def message(self, text: str) -> "MessageChain":
            return self

    class _DummyFilter:
        @staticmethod
        def command(*args: Any, **kwargs: Any):
            return lambda fn: fn

    filter = _DummyFilter()  # type: ignore[assignment]
    AstrMessageEvent = Any  # type: ignore[misc,assignment]


SENSITIVE_CHAT_RE = re.compile(
    r"^/(login|l|register|reg|changepassword|cp|msg|tell|w|whisper|r)\b",
    re.IGNORECASE,
)

STATUS_LABELS = {
    "online": "🟢 在线",
    "connecting": "🟡 连接中",
    "reconnecting": "🟠 重连中",
    "authorizing": "🔵 授权中",
    "offline": "⚪ 离线",
    "error": "🔴 异常",
}

STATUS_SORT_ORDER = {
    "online": 0,
    "connecting": 1,
    "reconnecting": 2,
    "authorizing": 3,
    "error": 4,
    "offline": 5,
}

LIST_CACHE_TTL_SEC = 600


def sort_bots_for_display(bots: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Sort Bots with online first, then active/connecting, then offline, alphabetically."""
    return sorted(
        bots,
        key=lambda b: (
            STATUS_SORT_ORDER.get((b.get("state") or {}).get("status", "offline"), 9),
            0 if b.get("canManage") else 1,
            _bot_label(b).lower(),
        ),
    )


def format_position(pos: dict[str, Any] | None) -> str:
    if not isinstance(pos, dict):
        return ""
    x, y, z = pos.get("x"), pos.get("y"), pos.get("z")
    if x is None or y is None or z is None:
        return ""
    try:
        return f"({int(round(float(x)))}, {int(round(float(y)))}, {int(round(float(z)))})"
    except (TypeError, ValueError):
        return ""


def parse_yb_command(message_str: str) -> list[str]:
    """Strip leading /yb, /yamb, or /yayamb command prefix and return remaining tokens."""
    text = (message_str or "").strip()
    if not text:
        return []
    m = re.match(r"^[/!！]?(?:yayamb|yamb|yb)(?:\s+(.*))?$", text, re.IGNORECASE | re.DOTALL)
    if not m:
        return []
    rest = (m.group(1) or "").strip()
    if not rest:
        return []
    return rest.split()


def extract_say_payload(message_str: str) -> tuple[str, str] | None:
    """Extract (bot_query, text) preserving internal spaces for `/yb say <bot> <text>`."""
    text = (message_str or "").strip()
    m = re.match(
        r"^[/!！]?(?:yayamb|yamb|yb)\s+(?:say|chat)\s+(\S+)\s+(.+)$",
        text,
        re.IGNORECASE | re.DOTALL,
    )
    if not m:
        return None
    return m.group(1).strip(), m.group(2).strip()


def is_sensitive_chat_command(text: str) -> bool:
    return bool(SENSITIVE_CHAT_RE.match((text or "").strip()))


def verify_bearer_secret(auth_header: str, expected_secret: str) -> bool:
    if not expected_secret:
        return True
    if not auth_header.startswith("Bearer "):
        return False
    provided = auth_header[7:].strip()
    return hmac.compare_digest(provided, expected_secret)


def match_bot(bots: list[dict[str, Any]], query: str) -> tuple[dict[str, Any] | None, str | None]:
    """Match a Bot by exact MC username, remark name, or UUID prefix (case-insensitive)."""
    needle = query.strip().lower()
    if not needle:
        return None, "请提供 Bot 名称"

    exact = [
        b
        for b in bots
        if (b.get("mcUsername") or "").lower() == needle
        or (b.get("name") or "").lower() == needle
        or (b.get("id") or "").lower() == needle
    ]
    if len(exact) == 1:
        return exact[0], None
    if len(exact) > 1:
        names = "、".join(_bot_label(b) for b in exact[:5])
        return None, f"匹配到多个同名 Bot（{names}），请使用更精确的名称"

    partial = [
        b
        for b in bots
        if needle in (b.get("mcUsername") or "").lower()
        or needle in (b.get("name") or "").lower()
        or (b.get("id") or "").lower().startswith(needle)
    ]
    if len(partial) == 1:
        return partial[0], None
    if len(partial) > 1:
        names = "、".join(_bot_label(b) for b in partial[:5])
        return None, f"匹配到多个 Bot（{names}），请输入更完整的名称"
    return None, f"未找到名为「{query}」的 Bot"


def _bot_label(bot: dict[str, Any]) -> str:
    mc = (bot.get("mcUsername") or "").strip()
    remark = (bot.get("name") or "").strip()
    if mc and remark and mc != remark:
        return f"{mc} ({remark})"
    return mc or remark or str(bot.get("id", ""))[:8]


class YayambNotifyPlugin(Star):
    """YAYAMB Webhook 群通知接收 + Open API v1 账号绑定与指令桥接插件。"""

    def __init__(self, context: Context, config: AstrBotConfig | None = None):
        super().__init__(context)
        self.config: dict[str, Any] = dict(config) if config else {}
        self.data_dir: Path = StarTools.get_data_dir()
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.bindings_path = self.data_dir / "bindings.json"
        self.groups_path = self.data_dir / "groups.json"

        self._bindings: dict[str, dict[str, Any]] = self._load_json(self.bindings_path)
        self._groups: dict[str, dict[str, Any]] = self._load_json(self.groups_path)
        self._cooldowns: dict[str, float] = {}
        self._list_cache: dict[str, tuple[float, list[str]]] = {}

        self._http_session: aiohttp.ClientSession | None = None
        self._webhook_runner: web.AppRunner | None = None
        self._webhook_site: web.TCPSite | None = None
        self._webhook_started = False

        try:
            loop = asyncio.get_running_loop()
            loop.create_task(self._ensure_webhook_started())
        except RuntimeError:
            pass

    async def initialize(self) -> None:
        await self._ensure_webhook_started()

    async def terminate(self) -> None:
        if self._webhook_runner is not None:
            try:
                await self._webhook_runner.cleanup()
            except Exception as err:
                logger.warning(f"[yayamb] 关闭 Webhook 服务失败: {err}")
            finally:
                self._webhook_runner = None
                self._webhook_site = None
                self._webhook_started = False
        if self._http_session is not None and not self._http_session.closed:
            await self._http_session.close()
            self._http_session = None

    # -------------------- 持久化辅助 --------------------

    @staticmethod
    def _load_json(path: Path) -> dict[str, Any]:
        if not path.exists():
            return {}
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except Exception as err:
            logger.warning(f"[yayamb] 读取数据文件 {path.name} 失败: {err}")
            return {}

    @staticmethod
    def _save_json(path: Path, data: dict[str, Any], private: bool = False) -> None:
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        if private:
            try:
                os.chmod(tmp, 0o600)
            except OSError:
                pass
        tmp.replace(path)

    def _save_bindings(self) -> None:
        self._save_json(self.bindings_path, self._bindings, private=True)

    def _save_groups(self) -> None:
        self._save_json(self.groups_path, self._groups, private=False)

    # -------------------- 配置读取 --------------------

    def _api_base(self) -> str:
        return str(self.config.get("yayamb_api_url") or "").strip().rstrip("/")

    def _admin_groups(self) -> set[str]:
        return {str(x).strip() for x in (self.config.get("admin_groups") or []) if str(x).strip()}

    def _user_groups(self) -> set[str]:
        return {str(x).strip() for x in (self.config.get("user_groups") or []) if str(x).strip()}

    def _is_group_allowed(self, group_id: str) -> bool:
        return group_id in self._admin_groups() or group_id in self._user_groups()

    def _remember_group_umo(self, group_id: str, umo: str) -> None:
        if not group_id or not umo:
            return
        cur = self._groups.get(group_id, {})
        if cur.get("umo") == umo:
            return
        self._groups[group_id] = {
            "umo": umo,
            "updated_at": int(time.time()),
        }
        self._save_groups()

    # -------------------- Webhook 接收服务 --------------------

    async def _ensure_webhook_started(self) -> None:
        if self._webhook_started:
            return
        if not bool(self.config.get("webhook_enabled", True)):
            return
        self._webhook_started = True
        host = str(self.config.get("webhook_host") or "0.0.0.0").strip() or "0.0.0.0"
        port = int(self.config.get("webhook_port") or 8765)
        raw_path = str(self.config.get("webhook_path") or "/yayamb/notify").strip()
        path = raw_path if raw_path.startswith("/") else f"/{raw_path}"

        app = web.Application(client_max_size=256 * 1024)
        app.router.add_post(path, self._handle_webhook)
        app.router.add_get("/health", self._handle_health)

        runner = web.AppRunner(app, access_log=None)
        try:
            await runner.setup()
            site = web.TCPSite(runner, host, port)
            await site.start()
            self._webhook_runner = runner
            self._webhook_site = site
            logger.info(f"[yayamb] Webhook 通知接收服务已启动：http://{host}:{port}{path}")
        except Exception as err:
            self._webhook_started = False
            await runner.cleanup()
            logger.error(f"[yayamb] 启动 Webhook 通知服务失败（{host}:{port}）: {err}")

    async def _handle_health(self, _request: web.Request) -> web.Response:
        return web.json_response({"ok": True, "groups": len(self._groups)})

    def _resolve_target_umo(self, requested_group_id: str | None) -> tuple[str | None, str | None]:
        # 1. If payload explicitly requested a groupId, try cached UMO or build from default_notify_umo prefix
        req_gid = str(requested_group_id).strip() if requested_group_id else ""
        default_umo = str(self.config.get("default_notify_umo") or "").strip()

        if req_gid:
            rec = self._groups.get(req_gid)
            if rec and rec.get("umo"):
                return str(rec["umo"]), req_gid
            if default_umo and default_umo.endswith(f":{req_gid}"):
                return default_umo, req_gid
            if default_umo and ":GroupMessage:" in default_umo:
                prefix = default_umo.split(":GroupMessage:", 1)[0]
                return f"{prefix}:GroupMessage:{req_gid}", req_gid

        # 2. Direct default_notify_umo from config (works immediately without any chat command)
        if default_umo:
            gid = default_umo.rsplit(":", 1)[-1] if ":" in default_umo else default_umo
            return default_umo, gid

        # 3. Fallback to default_notify_group or first cached admin group
        candidates: list[str] = []
        default_gid = str(self.config.get("default_notify_group") or "").strip()
        if default_gid:
            candidates.append(default_gid)
        candidates.extend(sorted(self._admin_groups()))

        for gid in candidates:
            rec = self._groups.get(gid)
            if rec and rec.get("umo"):
                return str(rec["umo"]), gid
        return None, (req_gid or (candidates[0] if candidates else None))

    async def _handle_webhook(self, request: web.Request) -> web.Response:
        secret = str(self.config.get("webhook_secret") or "").strip()
        auth_header = request.headers.get("Authorization", "")
        if not verify_bearer_secret(auth_header, secret):
            return web.json_response({"ok": False, "message": "无效密钥"}, status=401)

        try:
            body = await request.json()
        except Exception:
            return web.json_response({"ok": False, "message": "无效 JSON"}, status=400)
        if not isinstance(body, dict):
            return web.json_response({"ok": False, "message": "请求体必须是对象"}, status=400)

        text = str(body.get("text") or "").strip()
        if not text:
            title = str(body.get("title") or "YAYAMB 通知").strip()
            msg = str(body.get("message") or "").strip()
            text = f"[YAYAMB] {title}\n{msg}".strip()

        req_group = body.get("groupId")
        umo, resolved_gid = self._resolve_target_umo(str(req_group) if req_group else None)
        if not umo:
            return web.json_response(
                {
                    "ok": False,
                    "message": (
                        f"尚未配置目标群（{resolved_gid or '默认群'}）的 UMO，"
                        "请在 AstrBot 插件配置中填写 default_notify_umo"
                    ),
                },
                status=400,
            )

        try:
            chain = MessageChain().message(text)
            await self.context.send_message(umo, chain)
            return web.json_response({"ok": True, "groupId": resolved_gid})
        except Exception as err:
            logger.error(f"[yayamb] 推送 QQ 群消息失败（group={resolved_gid}）: {err}")
            return web.json_response({"ok": False, "message": str(err)}, status=502)

    # -------------------- YAYAMB Open API v1 客户端 --------------------

    async def _get_session(self) -> aiohttp.ClientSession:
        if self._http_session is None or self._http_session.closed:
            timeout = aiohttp.ClientTimeout(total=12)
            self._http_session = aiohttp.ClientSession(timeout=timeout)
        return self._http_session

    async def _api_request(
        self,
        method: str,
        path: str,
        token: str | None = None,
        json_body: dict[str, Any] | None = None,
    ) -> tuple[int, dict[str, Any]]:
        base = self._api_base()
        if not base:
            return 0, {"ok": False, "message": "未配置 YAYAMB 后端地址（yayamb_api_url）"}
        headers: dict[str, str] = {"Accept": "application/json"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        url = f"{base}{path}"
        session = await self._get_session()
        try:
            async with session.request(method, url, headers=headers, json=json_body) as resp:
                try:
                    data = await resp.json(content_type=None)
                except Exception:
                    data = {"ok": False, "message": f"后端返回非 JSON（HTTP {resp.status}）"}
                if not isinstance(data, dict):
                    data = {"ok": resp.status < 400, "data": data}
                return resp.status, data
        except asyncio.TimeoutError:
            return 504, {"ok": False, "message": "连接 YAYAMB 后端超时"}
        except Exception as err:
            return 502, {"ok": False, "message": f"无法连接 YAYAMB 后端：{err}"}

    # -------------------- 群/私聊指令处理 --------------------

    def _check_cooldown(self, sender_id: str) -> int:
        cd = max(0, int(self.config.get("command_cooldown_sec", 3) or 0))
        if cd <= 0:
            return 0
        now = time.monotonic()
        last = self._cooldowns.get(sender_id, 0.0)
        remain = cd - (now - last)
        if remain > 0:
            return int(remain) + 1
        self._cooldowns[sender_id] = now
        return 0

    def _help_text(self) -> str:
        return (
            "YAYAMB 助手指令（前缀 /yb，兼容 /yamb、/yayamb）：\n"
            "• /yb bind <6位配对码> — 绑定个人 YAYAMB 账号\n"
            "• /yb unbind — 解除绑定并吊销本地令牌\n"
            "• /yb whoami — 查看当前绑定的平台账号\n"
            "• /yb list — 查看全部 Bot 状态并生成序号（别名 status）\n"
            "• /yb olist — 仅查看在线 Bot 并生成序号（别名 ol）\n"
            "• /yb info [序号/Bot名] — 查看单只 Bot 详情（坐标/血量/插件）\n"
            "• /yb start [序号/Bot名] — 启动 Bot 并返回上线结果\n"
            "• /yb stop [序号/Bot名] — 停止 Bot 并确认离线\n"
            "• /yb restart [序号/Bot名] — 一键重启 Bot\n"
            "• /yb say <序号/Bot名> <内容> — 发送消息或 /命令并带回游戏回执\n"
            "提示：序号来自最近一次 /yb list 或 /yb olist（10 分钟有效）；名下仅 1 只 Bot 时可省略名称。"
        )

    def _resolve_bot_target(
        self,
        sender_id: str,
        candidates: list[dict[str, Any]],
        query: str | None,
        require_manage: bool = True,
    ) -> tuple[dict[str, Any] | None, str | None, str]:
        """Resolve a Bot by index (from user's recent list), name/prefix, or sole-bot default."""
        pool = [b for b in candidates if b.get("canManage", True)] if require_manage else candidates
        if not query:
            if len(pool) == 1:
                return pool[0], None, ""
            if len(pool) == 0:
                return None, "当前没有可操作的 Bot。", ""
            return None, "你名下有多只 Bot，请指定序号或名称（先发 /yb list 查看序号）。", ""

        q = query.strip()
        if re.fullmatch(r"\d+", q):
            idx = int(q)
            cached = self._list_cache.get(sender_id)
            if not cached or time.monotonic() - cached[0] > LIST_CACHE_TTL_SEC:
                return None, "编号已过期或尚未查看列表，请先发送 /yb list 或 /yb olist 刷新编号。", ""
            ids = cached[1]
            if idx < 1 or idx > len(ids):
                return None, f"编号超出范围（当前列表共 {len(ids)} 只 Bot）。", ""
            target_id = ids[idx - 1]
            found = next((b for b in candidates if b.get("id") == target_id), None)
            if not found:
                return None, f"编号 [{idx}] 对应的 Bot 已不存在，请重新 /yb list。", ""
            if require_manage and not found.get("canManage", True):
                return None, f"无权操作 [{idx}] {_bot_label(found)}（仅号主或管理员可控）。", ""
            return found, None, f"[{idx}] "

        bot, err = match_bot(pool, q)
        return bot, err, ""

    async def _wait_for_bot_status(
        self,
        bot_id: str,
        token: str,
        desired_statuses: set[str],
        timeout_sec: float,
    ) -> dict[str, Any] | None:
        deadline = time.monotonic() + timeout_sec
        latest: dict[str, Any] | None = None
        while time.monotonic() < deadline:
            await asyncio.sleep(0.8)
            st, res = await self._api_request("GET", f"/api/v1/bots/{bot_id}", token=token)
            if st != 200 or not res.get("ok"):
                continue
            bot_data = res.get("data")
            if not isinstance(bot_data, dict):
                continue
            latest = bot_data
            cur_status = (bot_data.get("state") or {}).get("status", "offline")
            if cur_status in desired_statuses or cur_status == "error":
                return bot_data
        return latest

    async def _fetch_recent_chat_replies(
        self,
        bot_id: str,
        token: str,
        since_epoch: float,
        sent_text: str,
    ) -> list[str]:
        st, res = await self._api_request(
            "GET", f"/api/events?botId={bot_id}&kind=chat", token=token
        )
        if st != 200:
            return []
        events = res.get("events")
        if not isinstance(events, list):
            return []
        replies: list[str] = []
        sent_norm = sent_text.strip()
        for ev in events:
            if not isinstance(ev, dict):
                continue
            chat_meta = ev.get("chat") if isinstance(ev.get("chat"), dict) else {}
            if chat_meta.get("channel") == "actionbar":
                continue
            if chat_meta.get("direction") == "outgoing":
                continue
            at_str = str(ev.get("at") or "")
            if at_str:
                try:
                    # Parse ISO-8601 timestamp (Z or +00:00)
                    from datetime import datetime

                    ev_ts = datetime.fromisoformat(at_str.replace("Z", "+00:00")).timestamp()
                    if ev_ts < since_epoch - 0.5:
                        continue
                except Exception:
                    pass
            msg = str(ev.get("message") or "").strip()
            if not msg or msg == sent_norm:
                continue
            replies.append(msg)
        # /api/events returns newest-first; reverse so replies read chronologically, cap to 5 lines
        replies.reverse()
        return replies[-5:]

    @filter.command("yb", alias={"yamb", "yayamb"})
    async def handle_yb(self, event: AstrMessageEvent):
        group_id = str(event.get_group_id() or "").strip()
        sender_id = str(event.get_sender_id() or "").strip()
        is_private = not group_id

        # 严格会话白名单：未在白名单的群一律静默不响应，并阻止穿透给 LLM
        if is_private:
            if not bool(self.config.get("allow_private_chat", True)):
                event.stop_event()
                return
        else:
            if not self._is_group_allowed(group_id):
                event.stop_event()
                return
            self._remember_group_umo(group_id, event.unified_msg_origin)

        tokens = parse_yb_command(event.message_str or "")
        sub = tokens[0].lower() if tokens else "help"

        if sub in ("help", "?", "帮助"):
            yield event.plain_result(self._help_text())
            return

        if sub == "bind":
            if len(tokens) < 2 or not re.fullmatch(r"\d{6}", tokens[1]):
                yield event.plain_result(
                    "用法：/yb bind <6位配对码>\n请先在 YAYAMB「个人设置 → API 令牌」生成 6 位配对码。"
                )
                return
            code = tokens[1]
            status, res = await self._api_request(
                "POST",
                "/api/v1/auth/exchange",
                json_body={"code": code, "deviceName": f"QQ Bot ({sender_id})"},
            )
            if status != 200 or not res.get("ok"):
                yield event.plain_result(f"绑定失败：{res.get('message') or f'HTTP {status}'}")
                return
            data = res.get("data") or {}
            user = data.get("user") or {}
            token = str(data.get("token") or "")
            if not token:
                yield event.plain_result("绑定失败：后端未返回有效令牌")
                return
            old_binding = self._bindings.get(sender_id)
            if old_binding and old_binding.get("token"):
                await self._api_request(
                    "POST", "/api/v1/auth/revoke", token=str(old_binding["token"]), json_body={}
                )
            self._bindings[sender_id] = {
                "token": token,
                "token_prefix": data.get("tokenPrefix", ""),
                "username": user.get("username", ""),
                "nickname": user.get("nickname", ""),
                "is_admin": bool(user.get("isAdmin")),
                "bound_at": int(time.time()),
            }
            self._save_bindings()
            display = user.get("nickname") or user.get("username") or "未知用户"
            yield event.plain_result(f"绑定成功！当前 QQ 已关联 YAYAMB 账号：{display}（令牌仅保存在本地）。")
            return

        binding = self._bindings.get(sender_id)
        if not binding or not binding.get("token"):
            yield event.plain_result(
                "你尚未绑定 YAYAMB 账号。\n请先在网页「个人设置 → API 令牌」生成 6 位配对码，然后发送：/yb bind <6位配对码>"
            )
            return

        token = str(binding["token"])

        if sub == "unbind":
            await self._api_request("POST", "/api/v1/auth/revoke", token=token, json_body={})
            self._bindings.pop(sender_id, None)
            self._save_bindings()
            yield event.plain_result("已解除当前 QQ 的 YAYAMB 绑定，并吊销本地令牌。")
            return

        if sub == "whoami":
            status, res = await self._api_request("GET", "/api/v1/me", token=token)
            if status == 401:
                yield event.plain_result("本地令牌已失效或已在网页端吊销，请使用 /yb bind <配对码> 重新绑定。")
                return
            if status != 200 or not res.get("ok"):
                yield event.plain_result(f"查询失败：{res.get('message') or f'HTTP {status}'}")
                return
            user = res.get("data") or {}
            if isinstance(user.get("user"), dict):
                user = user["user"]
            name = user.get("nickname") or user.get("username") or "未知"
            role = "管理员" if user.get("isAdmin") else "普通用户"
            yield event.plain_result(f"当前已绑定 YAYAMB 账号：{name}（{role}）")
            return

        if sub in ("list", "status", "ls", "olist", "ol"):
            online_only = sub in ("olist", "ol") or (
                len(tokens) >= 2 and tokens[1].lower() in ("online", "on", "o")
            )
            status, res = await self._api_request("GET", "/api/v1/bots", token=token)
            if status == 401:
                yield event.plain_result("令牌已失效，请重新 /yb bind <6位配对码>。")
                return
            if status != 200 or not res.get("ok"):
                yield event.plain_result(f"查询失败：{res.get('message') or f'HTTP {status}'}")
                return
            data = res.get("data") or {}
            all_bots = sort_bots_for_display(data.get("bots") or [])
            runner_ok = data.get("runnerConnected", False)
            if not all_bots:
                yield event.plain_result("当前没有可查看的 Bot。")
                return

            online_count = sum(
                1 for b in all_bots if (b.get("state") or {}).get("status") == "online"
            )
            shown = (
                [
                    b
                    for b in all_bots
                    if (b.get("state") or {}).get("status")
                    in ("online", "connecting", "reconnecting", "authorizing")
                ]
                if online_only
                else all_bots
            )
            if not shown:
                yield event.plain_result(
                    f"当前没有在线的 Bot（共 {len(all_bots)} 只离线 · 运行端：{'已连接' if runner_ok else '离线'}）。"
                )
                return

            shown_capped = shown[:25]
            self._list_cache[sender_id] = (time.monotonic(), [str(b["id"]) for b in shown_capped])

            title = "在线 Bot" if online_only else "Bot 状态"
            header = (
                f"📋 YAYAMB {title}（🟢 {online_count} / 共 {len(all_bots)} · "
                f"运行端：{'已连接' if runner_ok else '离线'}）"
            )
            lines = [header]
            for idx, b in enumerate(shown_capped, start=1):
                st = (b.get("state") or {}).get("status", "offline")
                st_label = STATUS_LABELS.get(st, st)
                tag = " [公共]" if b.get("isPublic") and not b.get("canManage") else ""
                lines.append(f"[{idx}] {_bot_label(b)}{tag} · {st_label}")
            if len(shown) > len(shown_capped):
                lines.append(f"… 仅展示前 {len(shown_capped)} 只（共 {len(shown)} 只）")
            lines.append("💡 可直接用序号操作，例如：/yb info 1、/yb stop 1、/yb say 1 /tps")
            yield event.plain_result("\n".join(lines))
            return

        if sub == "info":
            status, list_res = await self._api_request("GET", "/api/v1/bots", token=token)
            if status == 401:
                yield event.plain_result("令牌已失效，请重新 /yb bind <6位配对码>。")
                return
            if status != 200 or not list_res.get("ok"):
                yield event.plain_result(
                    f"获取 Bot 列表失败：{list_res.get('message') or f'HTTP {status}'}"
                )
                return
            all_bots = (list_res.get("data") or {}).get("bots") or []
            query = tokens[1] if len(tokens) >= 2 else None
            target, err, idx_prefix = self._resolve_bot_target(
                sender_id, all_bots, query, require_manage=False
            )
            if err or not target:
                yield event.plain_result(err or "未找到目标 Bot")
                return
            d_status, d_res = await self._api_request(
                "GET", f"/api/v1/bots/{target['id']}", token=token
            )
            detail = d_res.get("data") if (d_status == 200 and d_res.get("ok")) else target
            st_obj = detail.get("state") or {}
            st = st_obj.get("status", "offline")
            lines = [
                f"🤖 {idx_prefix}{_bot_label(detail)}",
                f"状态：{STATUS_LABELS.get(st, st)} · 号主：{detail.get('ownerName') or '未知'}",
            ]
            pos_str = format_position(st_obj.get("position"))
            if pos_str:
                lines.append(f"坐标：{pos_str}")
            hp = st_obj.get("health")
            food = st_obj.get("food")
            if hp is not None or food is not None:
                lines.append(f"生命：{hp if hp is not None else '-'} · 饥饿：{food if food is not None else '-'}")
            plugins = detail.get("plugins") or []
            if plugins:
                lines.append(f"插件：{', '.join(str(p) for p in plugins)}")
            yield event.plain_result("\n".join(lines))
            return

        if sub in ("start", "stop", "restart", "say", "chat"):
            remain = self._check_cooldown(sender_id)
            if remain > 0:
                yield event.plain_result(f"操作太频繁，请 {remain} 秒后再试。")
                return

            if sub in ("start", "stop", "restart"):
                bot_query: str | None = tokens[1] if len(tokens) >= 2 else None
                chat_text = ""
            else:
                parsed = extract_say_payload(event.message_str or "")
                if not parsed:
                    yield event.plain_result("用法：/yb say <序号/Bot名> <消息或/命令>")
                    return
                bot_query, chat_text = parsed
                if not is_private and is_sensitive_chat_command(chat_text):
                    yield event.plain_result("安全提示：群聊中禁止通过 /yb say 发送登录、改密或私聊类敏感指令。")
                    return

            status, list_res = await self._api_request("GET", "/api/v1/bots", token=token)
            if status == 401:
                yield event.plain_result("令牌已失效，请重新 /yb bind <6位配对码>。")
                return
            if status != 200 or not list_res.get("ok"):
                yield event.plain_result(f"获取 Bot 列表失败：{list_res.get('message') or f'HTTP {status}'}")
                return

            all_bots = (list_res.get("data") or {}).get("bots") or []
            target, err, idx_prefix = self._resolve_bot_target(
                sender_id, all_bots, bot_query, require_manage=True
            )
            if err or not target:
                yield event.plain_result(err or "未找到可控制的 Bot")
                return

            bot_id = str(target["id"])
            label = f"{idx_prefix}{_bot_label(target)}"

            if sub == "stop":
                t0 = time.monotonic()
                c_status, c_res = await self._api_request(
                    "POST", f"/api/v1/ctrl/{bot_id}/stop", token=token, json_body={}
                )
                if c_status != 200 or not c_res.get("ok"):
                    yield event.plain_result(f"❌ 停止失败：{c_res.get('message') or f'HTTP {c_status}'}")
                    return
                final_bot = await self._wait_for_bot_status(bot_id, token, {"offline"}, timeout_sec=6.0)
                final_st = ((final_bot or {}).get("state") or {}).get("status", "offline")
                elapsed = time.monotonic() - t0
                if final_st == "offline":
                    yield event.plain_result(f"✅ {label} 已停止下线（{elapsed:.1f}s）。")
                else:
                    yield event.plain_result(
                        f"⏳ 已发送停止指令给 {label}，当前状态：{STATUS_LABELS.get(final_st, final_st)}。"
                    )
                return

            if sub == "start":
                t0 = time.monotonic()
                c_status, c_res = await self._api_request(
                    "POST", f"/api/v1/ctrl/{bot_id}/start", token=token, json_body={}
                )
                if c_status != 200 or not c_res.get("ok"):
                    yield event.plain_result(f"❌ 启动失败：{c_res.get('message') or f'HTTP {c_status}'}")
                    return
                final_bot = await self._wait_for_bot_status(bot_id, token, {"online"}, timeout_sec=10.0)
                st_obj = (final_bot or {}).get("state") or {}
                final_st = st_obj.get("status", "connecting")
                elapsed = time.monotonic() - t0
                if final_st == "online":
                    pos_str = format_position(st_obj.get("position"))
                    extra = f"，坐标 {pos_str}" if pos_str else ""
                    yield event.plain_result(f"🟢 {label} 已成功上线（{elapsed:.1f}s{extra}）。")
                elif final_st == "error":
                    yield event.plain_result(f"🔴 {label} 启动异常，请到网页端查看详细日志。")
                else:
                    yield event.plain_result(
                        f"⏳ {label} 正在连接中（当前：{STATUS_LABELS.get(final_st, final_st)}），可稍后 /yb info 查看。"
                    )
                return

            if sub == "restart":
                t0 = time.monotonic()
                s1, r1 = await self._api_request(
                    "POST", f"/api/v1/ctrl/{bot_id}/stop", token=token, json_body={}
                )
                if s1 != 200 or not r1.get("ok"):
                    yield event.plain_result(f"❌ 重启失败（停止阶段）：{r1.get('message') or f'HTTP {s1}'}")
                    return
                await self._wait_for_bot_status(bot_id, token, {"offline"}, timeout_sec=6.0)
                s2, r2 = await self._api_request(
                    "POST", f"/api/v1/ctrl/{bot_id}/start", token=token, json_body={}
                )
                if s2 != 200 or not r2.get("ok"):
                    yield event.plain_result(f"❌ 重启失败（启动阶段）：{r2.get('message') or f'HTTP {s2}'}")
                    return
                final_bot = await self._wait_for_bot_status(bot_id, token, {"online"}, timeout_sec=10.0)
                st_obj = (final_bot or {}).get("state") or {}
                final_st = st_obj.get("status", "connecting")
                elapsed = time.monotonic() - t0
                if final_st == "online":
                    pos_str = format_position(st_obj.get("position"))
                    extra = f"，坐标 {pos_str}" if pos_str else ""
                    yield event.plain_result(f"🟢 {label} 重启完成并已上线（{elapsed:.1f}s{extra}）。")
                elif final_st == "error":
                    yield event.plain_result(f"🔴 {label} 重启后连接异常，请到网页端查看日志。")
                else:
                    yield event.plain_result(
                        f"⏳ {label} 已重启并正在连接中（当前：{STATUS_LABELS.get(final_st, final_st)}）。"
                    )
                return

            # say / chat
            sent_epoch = time.time()
            c_status, c_res = await self._api_request(
                "POST",
                f"/api/v1/ctrl/{bot_id}/chat",
                token=token,
                json_body={"text": chat_text},
            )
            if c_status != 200 or not c_res.get("ok"):
                yield event.plain_result(f"❌ 发送失败：{c_res.get('message') or f'HTTP {c_status}'}")
                return
            await asyncio.sleep(1.5)
            replies = await self._fetch_recent_chat_replies(bot_id, token, sent_epoch, chat_text)
            if replies:
                echo_lines = "\n".join(f"• {line}" for line in replies)
                yield event.plain_result(
                    f"✅ 已让 {label} 执行：{chat_text}\n📨 服务器回执：\n{echo_lines}"
                )
            else:
                yield event.plain_result(
                    f"✅ 已让 {label} 发送：{chat_text}\n（1.5 秒内未收到新的服务器聊天回执）"
                )
            return

        yield event.plain_result(f"未知子指令「{sub}」。\n{self._help_text()}")
