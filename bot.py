"""Telegram bot: mỗi Forum Topic = một dự án, chat trong topic sẽ chạy Claude Code trong thư mục dự án đó."""

import asyncio
import html
import json
import logging
import os
import re
import secrets
import shlex
import signal
import time
from pathlib import Path

from claude_agent_sdk import (
    AssistantMessage,
    ClaudeAgentOptions,
    ClaudeSDKClient,
    PermissionResultAllow,
    PermissionResultDeny,
    ResultMessage,
    SystemMessage,
    TextBlock,
    ToolPermissionContext,
    ToolUseBlock,
)
from telegram import BotCommand, ForceReply, InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ParseMode
from telegram.error import BadRequest
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

BASE_DIR = Path(__file__).resolve().parent


def load_env(path: Path) -> None:
    if not path.exists():
        return
    for line in path.read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, value = line.split("=", 1)
            os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


load_env(BASE_DIR / ".env")

TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]
ALLOWED_USERS = {int(x) for x in os.environ.get("ALLOWED_USER_IDS", "").replace(" ", "").split(",") if x}
def parse_allowed_roots(raw: str, projects_root: Path) -> list[Path]:
    roots: list[Path] = []
    for item in [str(projects_root), *raw.split(",")]:
        item = item.strip()
        if not item:
            continue
        p = Path(item).expanduser().resolve()
        if p not in roots:
            roots.append(p)
    return roots


PROJECTS_ROOT = Path(os.environ.get("PROJECTS_ROOT", str(Path.home() / "projects"))).expanduser().resolve()
ALLOWED_ROOTS = parse_allowed_roots(os.environ.get("ALLOWED_ROOTS", ""), PROJECTS_ROOT)
CLAUDE_BIN = os.environ.get("CLAUDE_BIN") or None  # None = dùng bản claude đi kèm SDK
DEFAULT_MODE = os.environ.get("CLAUDE_PERMISSION_MODE", "acceptEdits")
# Tách "Bash(git:*), Read Bash(npm run test)" thành từng rule, giữ nguyên khoảng trắng trong ngoặc
ALLOWED_TOOLS = re.findall(r"[^\s,()]+(?:\([^)]*\))?", os.environ.get("CLAUDE_ALLOWED_TOOLS", ""))
APPROVAL_TIMEOUT = int(os.environ.get("APPROVAL_TIMEOUT_SECONDS", "900"))
CMD_TIMEOUT = int(os.environ.get("CMD_TIMEOUT_SECONDS", "120"))
CMD_OUTPUT_LIMIT = 12000
AGY_BIN = os.environ.get("AGY_BIN", "agy")
AGY_SETTINGS = Path(os.environ.get("AGY_SETTINGS",
                                   str(Path.home() / ".gemini/antigravity-cli/settings.json"))).expanduser()
DEFAULT_ENGINE = os.environ.get("DEFAULT_ENGINE", "agy")
ENGINES = {"claude": "Claude Code", "agy": "Antigravity"}
ENGINE_ICONS = {"claude": "📁", "agy": "🪐"}
# Chế độ quyền mặc định khi tạo topic hoặc chuyển engine
ENGINE_DEFAULT_MODE = {
    "claude": DEFAULT_MODE,
    "agy": os.environ.get("AGY_PERMISSION_MODE", "bypassPermissions"),
}
# Trường lưu id phiên của từng engine trong state
SESSION_FIELD = {"claude": "session_id", "agy": "agy_conversation_id"}
STATE_FILE = BASE_DIR / "state.json"

PERMISSION_MODES = ("default", "acceptEdits", "plan", "bypassPermissions")
MODE_LABELS = {
    "default": "🔐 default – hỏi cả khi sửa file",
    "acceptEdits": "✏️ acceptEdits – tự sửa file, hỏi lệnh shell",
    "plan": "📝 plan – chỉ lập kế hoạch",
    "bypassPermissions": "⚠️ bypassPermissions – không hỏi gì",
}
PROJECT_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
TG_LIMIT = 3500
PAGE_SIZE = 8
TOPIC_HINT = ("Cần bật Threaded Mode cho bot trong @BotFather (chat riêng), "
              "hoặc Supergroup bật Topics + bot là admin có quyền Manage Topics.")

logging.basicConfig(format="%(asctime)s %(levelname)s %(name)s: %(message)s", level=logging.INFO)
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger("claude-telegram")


# ---------- State: chat_id:thread_id -> {project, engine, mode, session_id, agy_conversation_id} ----------

def load_state() -> dict:
    if STATE_FILE.exists():
        return json.loads(STATE_FILE.read_text())
    return {"topics": {}}


STATE = load_state()


def save_state() -> None:
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(STATE, indent=2, ensure_ascii=False))
    tmp.replace(STATE_FILE)


def topic_key(chat_id: int, thread_id: int | None) -> str:
    return f"{chat_id}:{thread_id or 0}"


def thread_of(update: Update) -> int | None:
    msg = update.effective_message
    # Trong General, message_thread_id có thể là id của tin được reply, nên phải kiểm tra is_topic_message
    return msg.message_thread_id if msg and msg.is_topic_message else None


def get_topic(update: Update) -> dict | None:
    return STATE["topics"].get(topic_key(update.effective_chat.id, thread_of(update)))


def engine_of(t: dict) -> str:
    return t.get("engine", "claude")  # topic tạo trước khi có agy là Claude


# ---------- Phiên đang chạy và yêu cầu duyệt quyền đang chờ ----------

class ClaudeRun:
    def __init__(self, client: ClaudeSDKClient):
        self.client = client

    async def stop(self) -> None:
        await self.client.interrupt()


class AgyRun:
    def __init__(self, proc: asyncio.subprocess.Process):
        self.proc = proc

    async def stop(self) -> None:
        self.proc.terminate()


class CmdRun:
    def __init__(self, proc: asyncio.subprocess.Process):
        self.proc = proc

    async def stop(self) -> None:
        try:
            os.killpg(self.proc.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass


RUNNING: dict[str, ClaudeRun | AgyRun | CmdRun] = {}
# token -> {"key", "future", "suggestions", "message"}
PENDING: dict[str, dict] = {}


def authorized(update: Update) -> bool:
    user = update.effective_user
    return bool(user and user.id in ALLOWED_USERS)


# ---------- Markdown -> Telegram HTML ----------

def md_to_html(text: str) -> str:
    out, pos = [], 0
    for m in re.finditer(r"```(\w*)\n?(.*?)```", text, re.S):
        out.append(inline_md(text[pos:m.start()]))
        lang = f' class="language-{m.group(1)}"' if m.group(1) else ""
        out.append(f"<pre><code{lang}>{html.escape(m.group(2).rstrip())}</code></pre>")
        pos = m.end()
    out.append(inline_md(text[pos:]))
    return "".join(out)


def inline_md(text: str) -> str:
    parts = re.split(r"(`[^`\n]+`)", text)
    res = []
    for part in parts:
        if part.startswith("`") and part.endswith("`") and len(part) > 1:
            res.append(f"<code>{html.escape(part[1:-1])}</code>")
        else:
            s = html.escape(part)
            s = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", s)
            s = re.sub(r"^#{1,6} (.+)$", r"<b>\1</b>", s, flags=re.M)
            res.append(s)
    return "".join(res)


def split_markdown(text: str, limit: int = TG_LIMIT) -> list[str]:
    """Chia theo dòng, nếu cắt giữa code block thì đóng/mở lại fence."""
    chunks, cur, fence = [], "", None
    for line in text.splitlines(keepends=True):
        while len(line) > limit:  # dòng siêu dài
            line_head, line = line[:limit], line[limit:]
            chunks.append(cur + line_head)
            cur = ""
        if len(cur) + len(line) > limit:
            if fence is not None:
                cur += "```\n"
            chunks.append(cur)
            cur = f"```{fence}\n" if fence is not None else ""
        cur += line
        stripped = line.strip()
        if stripped.startswith("```"):
            fence = None if fence is not None else stripped[3:]
    if cur.strip():
        chunks.append(cur)
    return chunks or ["(trống)"]


async def send_long(context, chat_id: int, thread_id: int | None, text: str) -> None:
    for chunk in split_markdown(text):
        try:
            await context.bot.send_message(chat_id, md_to_html(chunk), message_thread_id=thread_id,
                                           parse_mode=ParseMode.HTML)
        except BadRequest:
            await context.bot.send_message(chat_id, chunk, message_thread_id=thread_id)


async def send_pre(context, chat_id: int, thread_id: int | None, text: str) -> None:
    """Gửi output thuần dạng <pre><code>, chia đoạn để không vượt giới hạn Telegram."""
    chunks, cur = [], ""
    for line in text.splitlines(keepends=True):
        while len(line) > 3000:
            if cur:
                chunks.append(cur)
                cur = ""
            chunks.append(line[:3000])
            line = line[3000:]
        if len(cur) + len(line) > 3000:
            chunks.append(cur)
            cur = ""
        cur += line
    if cur:
        chunks.append(cur)
    for chunk in chunks or ["(không có output)"]:
        body = f"<pre><code>{html.escape(chunk)}</code></pre>"
        try:
            if len(body) <= 4096:
                await context.bot.send_message(chat_id, body, message_thread_id=thread_id,
                                               parse_mode=ParseMode.HTML)
                continue
        except BadRequest:
            pass
        await context.bot.send_message(chat_id, chunk[:TG_LIMIT], message_thread_id=thread_id)


def strip_backticks(raw: str) -> str:
    """Bỏ cặp backtick bọc ngoài: `cmd` hoặc ```[lang]\\ncmd\\n```."""
    s = raw.strip()
    if s.startswith("```") and s.endswith("```") and len(s) >= 6:
        inner = re.sub(r"^```[^\n`]*\n?", "", s, count=1)
        return inner[:-3].strip()
    if s.startswith("`") and s.endswith("`") and len(s) >= 2 and s.count("`") == 2:
        return s[1:-1].strip()
    return s


# ---------- Danh sách dự án ----------

def is_allowed_path(path: Path) -> bool:
    return any(path.is_relative_to(root) for root in ALLOWED_ROOTS)


def resolve_project_path(raw_path: str) -> Path:
    p = Path(raw_path).expanduser()
    if not p.is_absolute():
        p = PROJECTS_ROOT / p
    return p.resolve()


def parse_path_args(raw: str, cmd: str = "open",
                    require_valid_engine: bool = False) -> tuple[str | None, str | None, str | None]:
    """Tách [-o] <đường-dẫn> [claude|agy]. Trả về (path_str, engine, error)."""
    usage = f"Dùng: <code>/{cmd} [-o] &lt;đường-dẫn&gt; [claude|agy]</code>"
    s = raw.strip()
    if s == "-o":
        return None, None, usage
    if s.startswith(("-o ", "-o\t")):
        s = s[2:].strip()
    if not s:
        return None, None, usage

    # Nếu đường dẫn được bọc trong dấu nháy ("..." hoặc '...'), dùng shlex
    if s[0] in ('"', "'"):
        try:
            parts = shlex.split(s)
        except ValueError as e:
            return None, None, f"Lỗi cú pháp đường dẫn: {html.escape(str(e))}"
        if len(parts) == 1:
            return parts[0], None, None
        if len(parts) == 2 and parts[1].lower() in ENGINES:
            return parts[0], parts[1].lower(), None
        return None, None, f"Dùng: <code>/{cmd} [-o] \"&lt;đường-dẫn&gt;\" [claude|agy]</code>"

    # Không có dấu nháy: tách token cuối nếu là tên engine hợp lệ (trừ khi /open cả chuỗi là thư mục hợp lệ có thật)
    m = re.match(r"^(.*\S)\s+(\S+)$", s)
    if m:
        last = m.group(2).lower()
        if last in ENGINES:
            if not require_valid_engine:
                full = resolve_project_path(s)
                if is_allowed_path(full) and full.is_dir():
                    return s, None, None
            return m.group(1), last, None
        if require_valid_engine:
            return None, None, (
                "Engine chỉ có: claude hoặc agy.\n"
                "Nếu đường dẫn có khoảng trắng, hãy bọc trong dấu nháy: "
                f"<code>/{cmd} [-o] \"&lt;đường-dẫn&gt;\" [claude|agy]</code>"
            )
    return s, None, None


def format_project_label(project: Path) -> str:
    return project.name if project.parent == PROJECTS_ROOT else str(project)


def list_projects() -> list[Path]:
    if not PROJECTS_ROOT.is_dir():
        return []
    return sorted((p for p in PROJECTS_ROOT.iterdir() if p.is_dir() and not p.name.startswith(".")),
                  key=lambda p: p.name.lower())


def projects_keyboard(context: ContextTypes.DEFAULT_TYPE, page: int) -> InlineKeyboardMarkup | None:
    projects = list_projects()
    if not projects:
        return None
    picks = context.bot_data.setdefault("picks", {})
    start = page * PAGE_SIZE
    rows = []
    for p in projects[start:start + PAGE_SIZE]:
        token = secrets.token_hex(4)
        picks[token] = str(p)
        rows.append([InlineKeyboardButton(f"📁 {p.name}", callback_data=f"open:{token}")])
    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton("◀️", callback_data=f"page:{page - 1}"))
    if start + PAGE_SIZE < len(projects):
        nav.append(InlineKeyboardButton("▶️", callback_data=f"page:{page + 1}"))
    if nav:
        rows.append(nav)
    return InlineKeyboardMarkup(rows)


def engine_switch_keyboard(engine: str) -> InlineKeyboardMarkup:
    other = "claude" if engine == "agy" else "agy"
    return InlineKeyboardMarkup([[InlineKeyboardButton(
        f"🔁 Chuyển sang {ENGINES[other]}", callback_data=f"engine:{other}")]])


def engine_keyboard(current: str | None, action: str = "engine", token: str = "") -> InlineKeyboardMarkup:
    """Nút chọn engine; đánh dấu ✅ engine đang dùng hoặc (mặc định)."""
    rows = []
    for e, name in ENGINES.items():
        mark = " ✅" if e == current else (" (mặc định)" if current is None and e == DEFAULT_ENGINE else "")
        data = f"{action}:{token}:{e}" if token else f"{action}:{e}"
        rows.append([InlineKeyboardButton(f"{ENGINE_ICONS[e]} {name}{mark}", callback_data=data)])
    return InlineKeyboardMarkup(rows)


def mode_keyboard(current: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton(
        MODE_LABELS[m] + (" ✅" if m == current else ""), callback_data=f"mode:{m}")] for m in PERMISSION_MODES])


def set_mode(key: str, mode: str) -> str:
    t = STATE["topics"].get(key)
    if not t:
        return "Chưa chọn dự án. Dùng /open."
    t["mode"] = mode
    save_state()
    warn = (f"\n⚠️ {ENGINES[engine_of(t)]} sẽ chạy mọi lệnh không cần hỏi."
            if mode == "bypassPermissions" else "")
    return f"Chế độ quyền: {mode}{warn}"


def welcome_text(t: dict, where: str, chat_mode: bool) -> str:
    engine = engine_of(t)
    other = "claude" if engine == "agy" else "agy"
    resumed = ("\nTiếp tục phiên cũ của dự án này (/reset để bắt đầu mới)."
               if t.get(SESSION_FIELD[engine]) else "")
    return (
        f"✅ {where} dự án <code>{html.escape(t['project'])}</code>\n"
        f"Engine: <b>{ENGINES[engine]}</b> · Chế độ quyền: <code>{t['mode']}</code>{resumed}\n\n"
        f"Cứ nhắn yêu cầu, {ENGINES[engine]} sẽ làm việc trong thư mục này.\n"
        f"🔁 Đổi engine: bấm nút dưới hoặc gõ <code>/engine {other}</code> "
        f"(Claude chạy <code>{ENGINE_DEFAULT_MODE['claude']}</code>, "
        f"Antigravity chạy <code>{ENGINE_DEFAULT_MODE['agy']}</code>)."
        + ("\n📂 Gõ /open để chuyển dự án khác." if chat_mode else "")
    )


async def bind_project(context, chat_id: int, thread_id: int | None, project: Path,
                       engine: str | None = None) -> int | None:
    """Gắn dự án vào topic hiện tại nếu là topic chưa gắn, ngược lại tạo topic mới.
    Chat không hỗ trợ topic thì gắn thẳng vào chat (chuyển dự án). Trả về thread_id."""
    chat_mode = False
    old_here = STATE["topics"].get(topic_key(chat_id, thread_id))
    engine = engine or (engine_of(old_here) if old_here else DEFAULT_ENGINE)
    if thread_id is None or old_here:
        try:
            topic = await context.bot.create_forum_topic(chat_id, f"{ENGINE_ICONS[engine]} {project.name}"[:128])
            thread_id = topic.message_thread_id
        except BadRequest as e:
            if thread_id is not None:
                raise
            log.info("Chat %s không tạo được topic (%s), gắn dự án vào chat", chat_id, e.message)
            chat_mode = True
    key = topic_key(chat_id, thread_id)
    if chat_mode and key in RUNNING:
        await context.bot.send_message(chat_id, "⏳ Đang chạy, đợi xong hoặc /stop rồi mới chuyển dự án.")
        return None
    # Nhớ phiên của từng dự án để chuyển qua lại không mất ngữ cảnh
    sessions = STATE.setdefault("sessions", {})
    old = STATE["topics"].get(key)
    if old:
        sessions[f"{key}|{old['project']}"] = {f: old.get(f) for f in SESSION_FIELD.values()}
    saved = sessions.get(f"{key}|{project}") or {}
    if isinstance(saved, str):  # định dạng cũ: chỉ có session Claude
        saved = {"session_id": saved}
    same_engine = old and engine_of(old) == engine
    STATE["topics"][key] = {
        "project": str(project),
        "engine": engine,
        "mode": old.get("mode", ENGINE_DEFAULT_MODE[engine]) if same_engine else ENGINE_DEFAULT_MODE[engine],
        **{f: saved.get(f) for f in SESSION_FIELD.values()},
    }
    save_state()
    t = STATE["topics"][key]
    where = "Chat này đang làm" if chat_mode else "Topic này gắn với"
    await context.bot.send_message(chat_id, welcome_text(t, where, chat_mode), message_thread_id=thread_id,
                                   parse_mode=ParseMode.HTML, reply_markup=engine_switch_keyboard(engine))
    return thread_id


async def switch_engine(key: str, engine: str) -> str:
    """Đổi engine của topic, chế độ quyền về mặc định của engine mới. Trả về câu thông báo."""
    t = STATE["topics"].get(key)
    if not t:
        return "Chưa chọn dự án. Dùng /open."
    if key in RUNNING:
        return "⏳ Đang chạy, đợi xong hoặc /stop rồi mới đổi engine."
    if engine_of(t) == engine:
        return f"Đang dùng {ENGINES[engine]} rồi."
    t["engine"] = engine
    t["mode"] = ENGINE_DEFAULT_MODE[engine]
    save_state()
    cont = " (tiếp tục phiên cũ)" if t.get(SESSION_FIELD[engine]) else ""
    return f"🔁 Đã chuyển sang {ENGINES[engine]}{cont} · chế độ quyền: {t['mode']}"


# ---------- Commands ----------

HELP = (
    "<b>Claude Code / Antigravity qua Telegram</b>\n\n"
    "<b>Chọn dự án</b> (gõ ở chat chính/General, hoặc trong một topic chưa gắn dự án).\n"
    "Chat có topic: mỗi dự án một topic. Chat không có topic: /open để chuyển dự án.\n"
    "/new (/n) [-o] &lt;tên|đường-dẫn&gt; [claude|agy] – tạo dự án mới (thư mục mới)\n"
    "/open (/o) [[-o] &lt;đường-dẫn&gt; [claude|agy]] – chọn dự án hoặc mở thư mục tùy chỉnh\n\n"
    "<b>Khi đã chọn dự án:</b>\n"
    "nhắn bất kỳ – gửi yêu cầu cho engine đang chọn\n"
    "/engine (/e) [claude|agy] – đổi engine (Claude Code / Antigravity)\n"
    "/call &lt;lệnh&gt; – gửi thẳng lệnh cho engine (vd: /call /usage)\n"
    "/cmd &lt;lệnh&gt; – chạy lệnh shell trực tiếp trên server (vd: /cmd ls -lah)\n"
    "khi Claude xin quyền: bấm nút, hoặc nhắn lời góp ý để từ chối kèm hướng dẫn\n"
    "/stop (/s) – dừng tác vụ đang chạy\n"
    "/reset (/r) – bắt đầu phiên mới (quên ngữ cảnh)\n"
    "/mode (/m) [default|acceptEdits|plan|bypassPermissions] – chế độ quyền\n"
    "/info (/i) – thông tin topic\n"
    "/help (/h) – xem hướng dẫn\n"
)


async def cmd_help(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not authorized(update):
        return
    await update.effective_message.reply_text(HELP, parse_mode=ParseMode.HTML)


async def cmd_new(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not authorized(update):
        return
    msg = update.effective_message
    key = topic_key(update.effective_chat.id, thread_of(update))
    raw = re.sub(r"^/(?:new|n)(?:@\w+)?\s*", "", msg.text or "", count=1).strip()
    if not raw:
        # Hỏi tên: tin nhắn kế tiếp của user này trong topic này là tên hoặc đường dẫn dự án
        context.bot_data.setdefault("await_new", {})[key] = update.effective_user.id
        await msg.reply_text("📝 Nhập tên dự án mới hoặc <code>[-o] &lt;đường-dẫn&gt; [claude|agy]</code>:",
                             parse_mode=ParseMode.HTML,
                             reply_markup=ForceReply(selective=True, input_field_placeholder="ten-du-an"))
        return
    context.bot_data.get("await_new", {}).pop(key, None)
    await handle_new_input(context, msg, update.effective_chat.id, thread_of(update), raw)


async def handle_new_input(context, msg, chat_id: int, thread_id: int | None, raw: str) -> None:
    path_str, engine, err = parse_path_args(raw, cmd="new", require_valid_engine=True)
    if err:
        await msg.reply_text(err, parse_mode=ParseMode.HTML)
        return
    s = raw.strip()
    is_custom = s.startswith(("-o ", "-o\t")) or path_str.startswith(("~", "/")) or "/" in path_str
    if is_custom:
        project = resolve_project_path(path_str)
        if not is_allowed_path(project):
            roots = ", ".join(f"<code>{html.escape(str(r))}</code>" for r in ALLOWED_ROOTS)
            await msg.reply_text(f"⛔ Đường dẫn nằm ngoài thư mục cho phép.\nALLOWED_ROOTS: {roots}",
                                 parse_mode=ParseMode.HTML)
            return
        if project in ALLOWED_ROOTS:
            await msg.reply_text(
                f"Không thể tạo trực tiếp thư mục gốc <code>{html.escape(str(project))}</code>. Hãy thêm tên thư mục con.",
                parse_mode=ParseMode.HTML)
            return
    else:
        if not PROJECT_NAME_RE.match(path_str):
            await msg.reply_text("Tên chỉ gồm chữ, số, . _ - (tối đa 64 ký tự). Gõ /new để thử lại.")
            return
        project = (PROJECTS_ROOT / path_str).resolve()
    await new_project_step(context, msg, chat_id, thread_id, project, engine)


async def new_project_step(context, msg, chat_id: int, thread_id: int | None, project: Path,
                           engine: str | None) -> None:
    """Kiểm tra đường dẫn; chưa có engine thì hiện nút chọn engine, có rồi thì tạo dự án."""
    label = format_project_label(project)
    if project.exists():
        await msg.reply_text(
            f"Dự án <code>{html.escape(label)}</code> đã tồn tại, dùng /open để chọn.",
            parse_mode=ParseMode.HTML)
        return
    if engine is None:
        token = secrets.token_hex(4)
        context.bot_data.setdefault("new_names", {})[token] = str(project)
        await msg.reply_text(f"Chọn engine cho dự án <code>{html.escape(label)}</code>:",
                             parse_mode=ParseMode.HTML, reply_markup=engine_keyboard(None, "newengine", token))
        return
    await create_project(context, msg, chat_id, thread_id, project, engine)


async def create_project(context, msg, chat_id: int, thread_id: int | None, project: Path, engine: str) -> None:
    project = project.resolve()
    label = format_project_label(project)
    if not is_allowed_path(project) or project in ALLOWED_ROOTS:
        roots = ", ".join(f"<code>{html.escape(str(r))}</code>" for r in ALLOWED_ROOTS)
        await msg.reply_text(f"⛔ Đường dẫn không hợp lệ.\nALLOWED_ROOTS: {roots}", parse_mode=ParseMode.HTML)
        return
    if project.exists():
        await msg.reply_text(
            f"Dự án <code>{html.escape(label)}</code> đã tồn tại, dùng /open để chọn.",
            parse_mode=ParseMode.HTML)
        return
    try:
        project.mkdir(parents=True)
    except OSError as e:
        await msg.reply_text(f"❌ Không tạo được thư mục <code>{html.escape(str(project))}</code>: {e}",
                             parse_mode=ParseMode.HTML)
        return
    try:
        await bind_project(context, chat_id, thread_id, project, engine)
    except BadRequest as e:
        await msg.reply_text(f"Không tạo được topic: {e.message}\n" + TOPIC_HINT)


async def cmd_open(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not authorized(update):
        return
    msg = update.effective_message
    raw = re.sub(r"^/(?:open|o)(?:@\w+)?\s*", "", msg.text or "", count=1).strip()
    if not raw:
        kb = projects_keyboard(context, 0)
        if kb is None:
            await msg.reply_text(
                f"Chưa có dự án nào trong {PROJECTS_ROOT}. "
                "Dùng /new <tên> hoặc /open [-o] <đường-dẫn> [claude|agy].")
            return
        await msg.reply_text(
            f"Chọn dự án trong <code>{html.escape(str(PROJECTS_ROOT))}</code>:\n"
            "<i>Hoặc mở tùy chỉnh: <code>/open [-o] &lt;đường-dẫn&gt; [claude|agy]</code></i>",
            reply_markup=kb, parse_mode=ParseMode.HTML)
        return

    path_str, engine, err = parse_path_args(raw, cmd="open")
    if err:
        await msg.reply_text(err, parse_mode=ParseMode.HTML)
        return
    project = resolve_project_path(path_str)
    if not is_allowed_path(project):
        roots = ", ".join(f"<code>{html.escape(str(r))}</code>" for r in ALLOWED_ROOTS)
        await msg.reply_text(f"⛔ Đường dẫn nằm ngoài thư mục cho phép.\nALLOWED_ROOTS: {roots}",
                             parse_mode=ParseMode.HTML)
        return
    if not project.is_dir():
        await msg.reply_text(f"Không tìm thấy thư mục: <code>{html.escape(str(project))}</code>",
                             parse_mode=ParseMode.HTML)
        return
    try:
        thread_id = thread_of(update)
        new_thread = await bind_project(context, update.effective_chat.id, thread_id, project, engine)
        if new_thread is not None and new_thread != thread_id:
            await msg.reply_text(f"Đã mở <code>{html.escape(str(project))}</code> → xem topic mới.",
                                 parse_mode=ParseMode.HTML)
    except BadRequest as e:
        await msg.reply_text(f"Không tạo được topic: {e.message}\n" + TOPIC_HINT)


async def on_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not authorized(update):
        await query.answer("Không có quyền.", show_alert=True)
        return
    action, _, arg = query.data.partition(":")
    if action == "perm":
        await on_permission_answer(query, arg)
        return
    if action == "agyperm":
        await on_agy_permission(query, context, arg)
        return
    if action == "engine":
        if arg not in ENGINES:
            await query.answer()
            return
        thread_id = query.message.message_thread_id if query.message.is_topic_message else None
        text = await switch_engine(topic_key(query.message.chat.id, thread_id), arg)
        await query.answer(text[:190])
        if not text.startswith("🔁"):
            return
        try:  # cập nhật dấu ✅ trên bảng chọn
            await query.edit_message_reply_markup(engine_keyboard(arg))
        except BadRequest:
            pass
        await context.bot.send_message(query.message.chat.id, text, message_thread_id=thread_id)
        return
    if action == "mode":
        thread_id = query.message.message_thread_id if query.message.is_topic_message else None
        key = topic_key(query.message.chat.id, thread_id)
        if arg not in PERMISSION_MODES or key not in STATE["topics"]:
            await query.answer("Chưa chọn dự án.", show_alert=True)
            return
        text = set_mode(key, arg)
        await query.answer(text.split("\n")[0])
        await query.edit_message_text(text, reply_markup=mode_keyboard(arg))
        return
    if action == "newengine":
        token, _, engine = arg.partition(":")
        stored = context.bot_data.get("new_names", {}).pop(token, None)
        if not stored or engine not in ENGINES:
            await query.answer("Lựa chọn đã cũ, gõ /new lại.", show_alert=True)
            return
        project = Path(stored)
        await query.answer()
        await query.edit_message_text(f"Tạo dự án {format_project_label(project)} với {ENGINES[engine]}...")
        thread_id = query.message.message_thread_id if query.message.is_topic_message else None
        await create_project(context, query.message, query.message.chat.id, thread_id, project, engine)
        return
    if action == "page":
        await query.answer()
        await query.edit_message_reply_markup(projects_keyboard(context, int(arg)))
        return
    if action == "open":
        path = context.bot_data.get("picks", {}).get(arg)
        target = Path(path).resolve() if path else None
        if not target or not is_allowed_path(target) or not target.is_dir():
            await query.answer("Danh sách đã cũ, gõ /open lại.", show_alert=True)
            return
        await query.answer()
        try:
            new_thread = await bind_project(context, query.message.chat.id,
                                            query.message.message_thread_id if query.message.is_topic_message else None,
                                            target)
            await query.edit_message_text(f"Đã mở {target.name}" +
                                          ("" if new_thread is None else " → xem topic mới."))
        except BadRequest as e:
            await query.edit_message_text(f"Không tạo được topic: {e.message}\n" +
                                          TOPIC_HINT)


async def cmd_info(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not authorized(update):
        return
    t = get_topic(update)
    if not t:
        await update.effective_message.reply_text("Chưa chọn dự án. Dùng /open hoặc /new <tên>.")
        return
    key = topic_key(update.effective_chat.id, thread_of(update))
    engine = engine_of(t)
    await update.effective_message.reply_text(
        f"{ENGINE_ICONS[engine]} <code>{html.escape(t['project'])}</code>\n"
        f"Engine: <b>{ENGINES[engine]}</b>\n"
        f"Phiên: <code>{t.get(SESSION_FIELD[engine]) or '(mới)'}</code>\n"
        f"Chế độ quyền: <code>{t.get('mode', DEFAULT_MODE)}</code>\n"
        f"Đang chạy: {'có' if key in RUNNING else 'không'}",
        parse_mode=ParseMode.HTML)


async def cmd_reset(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not authorized(update):
        return
    t = get_topic(update)
    if not t:
        return
    t[SESSION_FIELD[engine_of(t)]] = None
    save_state()
    await update.effective_message.reply_text(f"🔄 Đã bắt đầu phiên {ENGINES[engine_of(t)]} mới.")


async def cmd_engine(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not authorized(update):
        return
    t = get_topic(update)
    if not t:
        await update.effective_message.reply_text("Chưa chọn dự án. Dùng /open.")
        return
    engine = context.args[0].lower() if context.args else ""
    if engine not in ENGINES:
        await update.effective_message.reply_text(
            f"Đang dùng: {ENGINES[engine_of(t)]}. Chọn engine:",
            reply_markup=engine_keyboard(engine_of(t)))
        return
    text = await switch_engine(topic_key(update.effective_chat.id, thread_of(update)), engine)
    await update.effective_message.reply_text(text)


async def cmd_mode(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not authorized(update):
        return
    t = get_topic(update)
    if not t:
        await update.effective_message.reply_text("Chưa chọn dự án. Dùng /open.")
        return
    if not context.args or context.args[0] not in PERMISSION_MODES:
        current = t.get("mode", DEFAULT_MODE)
        await update.effective_message.reply_text(
            f"Chế độ quyền hiện tại: {current}. Chọn:", reply_markup=mode_keyboard(current))
        return
    key = topic_key(update.effective_chat.id, thread_of(update))
    await update.effective_message.reply_text(set_mode(key, context.args[0]))


async def cmd_stop(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not authorized(update):
        return
    key = topic_key(update.effective_chat.id, thread_of(update))
    run = RUNNING.get(key)
    if not run:
        await update.effective_message.reply_text("Không có tác vụ nào đang chạy.")
        return
    context.bot_data.setdefault("stopped", set()).add(key)
    for p in [p for p in PENDING.values() if p["key"] == key]:
        if not p["future"].done():
            p["future"].set_result(PermissionResultDeny(message="Người dùng đã dừng tác vụ.", interrupt=True))
    await run.stop()
    await update.effective_message.reply_text("⏹ Đã gửi lệnh dừng.")


# ---------- Duyệt quyền ----------

def describe_tool(name: str, inp: dict) -> str:
    for field in ("command", "CommandLine", "file_path", "TargetFile", "AbsolutePath", "pattern", "Query",
                  "url", "Url", "description", "prompt"):
        if field in inp:
            value = str(inp[field]).replace("\n", " ")
            return f"🔧 {name}: {value[:120]}"
    return f"🔧 {name}"


def permission_details(name: str, inp: dict) -> str:
    """Nội dung (HTML) cho tin nhắn xin quyền, hiển thị phần quan trọng nhất của từng tool."""
    def pre(text: str, limit: int = 1500) -> str:
        text = str(text)
        if len(text) > limit:
            text = text[:limit] + "\n…"
        return f"<pre>{html.escape(text)}</pre>"

    if name == "Bash":
        desc = f"<i>{html.escape(inp['description'])}</i>\n" if inp.get("description") else ""
        return desc + pre(inp.get("command", ""))
    if name == "Edit":
        return (f"<code>{html.escape(inp.get('file_path', ''))}</code>\n"
                f"➖{pre(inp.get('old_string', ''), 700)}➕{pre(inp.get('new_string', ''), 700)}")
    if name == "Write":
        return f"<code>{html.escape(inp.get('file_path', ''))}</code>\n{pre(inp.get('content', ''), 1200)}"
    if name == "ExitPlanMode" and inp.get("plan"):
        return "📋 <b>Kế hoạch:</b>\n" + md_to_html(inp["plan"][:2500])
    return pre(json.dumps(inp, ensure_ascii=False, indent=2))


def make_permission_handler(context, chat_id: int, thread_id: int | None, key: str, on_wait):
    async def can_use_tool(name: str, inp: dict, ctx: ToolPermissionContext):
        if name == "AskUserQuestion":
            return PermissionResultDeny(
                message="Người dùng đang chat qua Telegram, không hiển thị được hộp chọn. "
                        "Hãy hỏi bằng văn bản trong câu trả lời và dừng lại chờ họ trả lời.")
        token = secrets.token_hex(6)
        buttons = [InlineKeyboardButton("✅ Cho phép", callback_data=f"perm:{token}:allow")]
        if ctx.suggestions:
            buttons.append(InlineKeyboardButton("♾ Luôn cho phép", callback_data=f"perm:{token}:always"))
        buttons.append(InlineKeyboardButton("❌ Từ chối", callback_data=f"perm:{token}:deny"))
        text = f"🔐 <b>Claude xin quyền: {html.escape(name)}</b>\n{permission_details(name, inp)}"
        if ctx.blocked_path:
            text += f"\n📂 Ngoài thư mục dự án: <code>{html.escape(ctx.blocked_path)}</code>"
        try:
            message = await context.bot.send_message(chat_id, text[:4000], message_thread_id=thread_id,
                                                     parse_mode=ParseMode.HTML,
                                                     reply_markup=InlineKeyboardMarkup([buttons]))
        except BadRequest:
            message = await context.bot.send_message(chat_id, f"🔐 Claude xin quyền: {name}\n{inp}"[:4000],
                                                     message_thread_id=thread_id,
                                                     reply_markup=InlineKeyboardMarkup([buttons]))
        future = asyncio.get_running_loop().create_future()
        PENDING[token] = {"key": key, "future": future, "suggestions": ctx.suggestions, "message": message}
        await on_wait(f"🔐 Chờ duyệt: {name}")
        try:
            return await asyncio.wait_for(future, APPROVAL_TIMEOUT)
        except asyncio.TimeoutError:
            try:
                await message.edit_text(f"⌛ Hết thời gian chờ duyệt {name}, đã từ chối.")
            except BadRequest:
                pass
            return PermissionResultDeny(message="Người dùng không phản hồi yêu cầu cấp quyền.")
        finally:
            PENDING.pop(token, None)

    return can_use_tool


async def on_permission_answer(query, arg: str) -> None:
    token, _, choice = arg.partition(":")
    pending = PENDING.get(token)
    if not pending or pending["future"].done():
        await query.answer("Yêu cầu này đã hết hạn.", show_alert=True)
        await query.edit_message_reply_markup(None)
        return
    if choice == "allow":
        result, label = PermissionResultAllow(), "✅ Đã cho phép"
    elif choice == "always":
        # Lưu rule vào .claude/settings.local.json của dự án để các lần sau không hỏi lại
        for s in pending["suggestions"]:
            if s.type == "addRules":
                s.destination = "localSettings"
        result = PermissionResultAllow(updated_permissions=pending["suggestions"])
        label = "♾ Đã cho phép luôn (lưu trong dự án)"
    else:
        result, label = PermissionResultDeny(message="Người dùng từ chối."), "❌ Đã từ chối"
    pending["future"].set_result(result)
    await query.answer(label)
    original = query.message.text_html or ""
    try:
        await query.edit_message_text(f"{original}\n\n<b>{label}</b>"[:4096], parse_mode=ParseMode.HTML)
    except BadRequest:
        await query.edit_message_reply_markup(None)


async def deny_with_feedback(key: str, text: str) -> bool:
    """Nhắn chữ khi đang có yêu cầu chờ duyệt = từ chối kèm hướng dẫn cho Claude."""
    for pending in PENDING.values():
        if pending["key"] == key and not pending["future"].done():
            pending["future"].set_result(PermissionResultDeny(message=f"Người dùng từ chối và nhắn: {text}"))
            try:
                await pending["message"].edit_reply_markup(None)
            except BadRequest:
                pass
            return True
    return False


# ---------- Chạy engine ----------

class Progress:
    """Tin nhắn trạng thái được sửa liên tục trong lúc engine làm việc."""

    def __init__(self, status):
        self.status = status
        self.steps: list[str] = []
        self.last_edit = 0.0
        self.started = time.monotonic()

    @property
    def elapsed(self) -> int:
        return int(time.monotonic() - self.started)

    async def add(self, line: str, force: bool = False) -> None:
        self.steps.append(line)
        await self.refresh(force)

    async def refresh(self, force: bool = False) -> None:
        if not force and time.monotonic() - self.last_edit < 2.5:
            return
        self.last_edit = time.monotonic()
        body = "\n".join(self.steps[-12:]) or "..."
        try:
            await self.status.edit_text(f"⏳ Đang làm ({self.elapsed}s)\n{body}"[:TG_LIMIT])
        except BadRequest:
            pass

    async def finish(self, text: str) -> None:
        try:
            await self.status.edit_text(text)
        except BadRequest:
            pass


def was_stopped(context, key: str) -> bool:
    stopped = context.bot_data.get("stopped", set())
    result = key in stopped
    stopped.discard(key)
    return result


def is_empty_project(project_dir: str) -> bool:
    """True nếu thư mục dự án chưa có tệp/thư mục nào (bỏ qua cấu hình ẩn của agent)."""
    p = Path(project_dir)
    try:
        return p.is_dir() and not any(item.name not in {".claude", ".gemini"} for item in p.iterdir())
    except OSError:
        return False


def with_project_dir_hint(t: dict, prompt: str) -> str:
    """Khi dự án mới còn trống, nhắc agent tạo dự án ngay tại thư mục dự án, không tạo ở ngoài."""
    project = t["project"]
    if not is_empty_project(project):
        return prompt
    return (
        f"[Lưu ý dự án mới]\n"
        f"Thư mục dự án đã được tạo tại `{project}`.\n"
        f"Hãy tạo toàn bộ mã nguồn và tệp của dự án ngay tại thư mục `{project}` "
        f"(working directory hiện tại). KHÔNG tạo dự án ở thư mục bên ngoài "
        f"(như `~/.gemini/antigravity-cli/scratch` hay bất kỳ đường dẫn nào khác ngoài `{project}`), "
        f"và không tạo thêm thư mục con cùng tên dự án lồng bên trong nếu không cần thiết.\n\n"
        f"{prompt}"
    )


async def cmd_call(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not authorized(update):
        return
    msg = update.effective_message
    raw = re.sub(r"^/call(?:@\w+)?\s*", "", msg.text or "", count=1).strip()
    if not raw:
        await msg.reply_text(
            "Dùng: <code>/call &lt;lệnh&gt;</code>\nVí dụ: <code>/call /usage</code>",
            parse_mode=ParseMode.HTML)
        return
    chat_id, thread_id = update.effective_chat.id, thread_of(update)
    key = topic_key(chat_id, thread_id)
    if key in RUNNING:
        t_cur = STATE["topics"].get(key)
        eng = ENGINES[engine_of(t_cur)] if t_cur else ENGINES[DEFAULT_ENGINE]
        await msg.reply_text(f"⏳ {eng} đang làm việc. Đợi xong hoặc /stop.")
        return
    t = STATE["topics"].get(key) or {
        "project": str(PROJECTS_ROOT),
        "engine": DEFAULT_ENGINE,
        "mode": ENGINE_DEFAULT_MODE[DEFAULT_ENGINE],
    }
    if engine_of(t) == "agy":
        await run_agy(context, chat_id, thread_id, key, t, raw)
    else:
        await run_claude(context, chat_id, thread_id, key, t, raw)


async def cmd_shell(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not authorized(update):
        return
    msg = update.effective_message
    raw = re.sub(r"^/cmd(?:@\w+)?\s*", "", msg.text or "", count=1).strip()
    command = strip_backticks(raw)
    if not command:
        await msg.reply_text(
            "Dùng: <code>/cmd &lt;lệnh&gt;</code>\nVí dụ: <code>/cmd ls -lah</code>",
            parse_mode=ParseMode.HTML)
        return
    chat_id, thread_id = update.effective_chat.id, thread_of(update)
    key = topic_key(chat_id, thread_id)
    if key in RUNNING:
        await msg.reply_text("⏳ Đang có tác vụ chạy. Đợi xong hoặc /stop.")
        return
    t = STATE["topics"].get(key)
    cwd = t["project"] if t else str(PROJECTS_ROOT)
    if not Path(cwd).is_dir():
        await msg.reply_text(f"Không tìm thấy thư mục làm việc: <code>{html.escape(cwd)}</code>",
                             parse_mode=ParseMode.HTML)
        return

    status = await msg.reply_text(
        f"⏳ <code>{html.escape(command[:300])}</code>\n📂 <code>{html.escape(cwd)}</code>",
        parse_mode=ParseMode.HTML)
    started = time.monotonic()
    try:
        proc = await asyncio.create_subprocess_shell(
            command, cwd=cwd, stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            start_new_session=True)
    except OSError as e:
        await status.edit_text(f"❌ Không chạy được lệnh: {e}")
        return

    RUNNING[key] = CmdRun(proc)
    timed_out = False
    try:
        stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=CMD_TIMEOUT)
    except asyncio.TimeoutError:
        timed_out = True
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        try:
            await asyncio.wait_for(proc.wait(), timeout=2)
        except asyncio.TimeoutError:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            await proc.wait()
        stdout_b, stderr_b = b"", b""
    finally:
        RUNNING.pop(key, None)

    elapsed = time.monotonic() - started
    stopped = was_stopped(context, key)
    if stopped:
        header = f"⏹ Đã dừng sau {elapsed:.1f}s"
    elif timed_out:
        header = f"⌛ Quá thời gian ({CMD_TIMEOUT}s)"
    elif proc.returncode == 0:
        header = f"✅ Xong ({elapsed:.1f}s, exit 0)"
    else:
        header = f"❌ Lỗi ({elapsed:.1f}s, exit {proc.returncode})"
    try:
        await status.edit_text(
            f"{header}\n$ <code>{html.escape(command[:300])}</code>\n📂 <code>{html.escape(cwd)}</code>",
            parse_mode=ParseMode.HTML)
    except BadRequest:
        pass

    if stopped or timed_out:
        return
    stdout = stdout_b.decode(errors="replace")
    stderr = stderr_b.decode(errors="replace")
    parts = []
    if stdout:
        parts.append(stdout.rstrip("\n"))
    if stderr:
        parts.append("[stderr]\n" + stderr.rstrip("\n"))
    output = "\n\n".join(parts)
    if not output:
        await context.bot.send_message(chat_id, "(không có output)", message_thread_id=thread_id)
        return
    if len(output) > CMD_OUTPUT_LIMIT:
        output = f"...(đã cắt {len(output) - CMD_OUTPUT_LIMIT} ký tự đầu)...\n" + output[-CMD_OUTPUT_LIMIT:]
    await send_pre(context, chat_id, thread_id, output)


async def on_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not authorized(update):
        return
    msg = update.effective_message
    chat_id, thread_id = update.effective_chat.id, thread_of(update)
    key = topic_key(chat_id, thread_id)
    awaiting = context.bot_data.get("await_new", {})
    if awaiting.get(key) == update.effective_user.id and key not in RUNNING:
        del awaiting[key]
        await handle_new_input(context, msg, chat_id, thread_id, msg.text.strip())
        return
    t = STATE["topics"].get(key)
    if not t:
        if update.effective_chat.type == "private" or thread_id is not None:
            await msg.reply_text("Chưa chọn dự án. Dùng /open để chọn hoặc /new <tên> để tạo mới.")
        return
    if key in RUNNING:
        if await deny_with_feedback(key, msg.text):
            await msg.reply_text("❌ Đã từ chối và chuyển lời nhắn cho Claude.")
        else:
            await msg.reply_text(f"⏳ {ENGINES[engine_of(t)]} đang làm việc. Đợi xong hoặc /stop.")
        return
    prompt = with_project_dir_hint(t, msg.text)
    if engine_of(t) == "agy":
        await run_agy(context, chat_id, thread_id, key, t, prompt)
    else:
        await run_claude(context, chat_id, thread_id, key, t, prompt)


async def run_claude(context, chat_id: int, thread_id: int | None, key: str, t: dict, prompt: str) -> None:
    status = await context.bot.send_message(chat_id, "⏳ Claude đang xử lý...", message_thread_id=thread_id)
    progress = Progress(status)
    stderr_lines: list[str] = []

    async def on_wait(line: str) -> None:
        await progress.add(line, force=True)

    options = ClaudeAgentOptions(
        cwd=t["project"],
        permission_mode=t.get("mode", DEFAULT_MODE),
        resume=t.get("session_id"),
        allowed_tools=ALLOWED_TOOLS,
        can_use_tool=make_permission_handler(context, chat_id, thread_id, key, on_wait),
        cli_path=CLAUDE_BIN,
        stderr=lambda line: stderr_lines.append(line),
    )
    client = ClaudeSDKClient(options)
    RUNNING[key] = ClaudeRun(client)
    result: ResultMessage | None = None
    error: Exception | None = None
    try:
        await client.connect()
        await client.query(prompt)
        async for m in client.receive_response():
            if isinstance(m, SystemMessage) and m.subtype == "init" and m.data.get("session_id"):
                t["session_id"] = m.data["session_id"]
                save_state()
            elif isinstance(m, AssistantMessage):
                for block in m.content:
                    if isinstance(block, ToolUseBlock):
                        progress.steps.append(describe_tool(block.name, block.input))
                    elif isinstance(block, TextBlock) and block.text.strip():
                        progress.steps.append(f"💬 {block.text.strip().splitlines()[0][:120]}")
                await progress.refresh()
            elif isinstance(m, ResultMessage):
                result = m
    except Exception as e:  # lỗi kết nối/tiến trình CLI
        log.exception("Claude run failed")
        error = e
    finally:
        RUNNING.pop(key, None)
        for p in [p for p in PENDING.values() if p["key"] == key]:
            if not p["future"].done():
                p["future"].cancel()
        try:
            await client.disconnect()
        except Exception:
            pass

    stopped = was_stopped(context, key)
    ok = result is not None and not result.is_error and not stopped
    await progress.finish(f"✅ Xong sau {progress.elapsed}s, {len(progress.steps)} bước" if ok
                          else f"{'⏹' if stopped else '❌'} Kết thúc sau {progress.elapsed}s")

    if stopped:
        await context.bot.send_message(chat_id, "⏹ Đã dừng.", message_thread_id=thread_id)
        return
    if result is None:
        log_tail = "".join(stderr_lines)[-2500:] or "(không có log)"
        await send_long(context, chat_id, thread_id, f"❌ Lỗi khi chạy Claude: {error}\n```\n{log_tail}\n```")
        return

    if result.session_id:
        t["session_id"] = result.session_id
        save_state()

    text = result.result or "(Claude không trả lời văn bản)"
    if result.is_error:
        text = f"❌ Lỗi: {text}\n\nNếu phiên bị hỏng, thử /reset."
    footer = []
    if result.permission_denials:
        footer.append(f"⚠️ {len(result.permission_denials)} thao tác bị từ chối quyền.")
    if result.total_cost_usd is not None:
        footer.append(f"💲 {result.total_cost_usd:.4f} USD · {result.num_turns} lượt")
    if footer:
        text += "\n\n" + "\n".join(footer)
    await send_long(context, chat_id, thread_id, text)


# ---------- Antigravity (agy) ----------

def agy_mode_flags(mode: str, skip: bool) -> list[str]:
    if skip or mode == "bypassPermissions":
        return ["--dangerously-skip-permissions"]
    if mode == "acceptEdits":
        return ["--mode", "accept-edits"]
    if mode == "plan":
        return ["--mode", "plan"]
    return []


async def run_agy(context, chat_id: int, thread_id: int | None, key: str, t: dict, prompt: str,
                  skip_permissions: bool = False) -> None:
    cmd = [AGY_BIN, "-p", prompt, "--output-format", "stream-json", "--add-dir", t["project"]]
    if t.get("agy_conversation_id"):
        cmd += ["--conversation", t["agy_conversation_id"]]
    cmd += agy_mode_flags(t.get("mode", ENGINE_DEFAULT_MODE["agy"]), skip_permissions)

    status = await context.bot.send_message(chat_id, "⏳ Antigravity đang xử lý...", message_thread_id=thread_id)
    progress = Progress(status)
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd, cwd=t["project"], stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, limit=16 * 1024 * 1024)
    except OSError as e:
        await progress.finish(f"❌ Không chạy được {AGY_BIN}: {e}")
        return
    RUNNING[key] = AgyRun(proc)
    stderr_task = asyncio.create_task(proc.stderr.read())  # đọc song song để stderr đầy không làm treo
    texts: dict[int, str] = {}
    seen_tools: set[int] = set()
    denied: list[dict] = []  # {"kind": "command"|"other", "target": ...}
    result: dict | None = None
    try:
        async for raw in proc.stdout:
            try:
                ev = json.loads(raw)
            except json.JSONDecodeError:
                continue
            kind = ev.get("event")
            if kind == "init" and ev.get("conversation_id"):
                t["agy_conversation_id"] = ev["conversation_id"]
                save_state()
            elif kind == "step_update":
                su = ev.get("step_update") or {}
                idx, state, stype = su.get("step_index", 0), su.get("state"), su.get("step_type")
                if stype == "tool":
                    info = su.get("tool_info") or {}
                    name = su.get("tool_name") or info.get("name", "?")
                    params = info.get("parameters") or {}
                    if idx not in seen_tools:
                        seen_tools.add(idx)
                        await progress.add(describe_tool(name, params))
                    if state == "ERROR":
                        err = (info.get("error") or {}).get("message", "")
                        if "permission" in err and "denied" in err:
                            if params.get("CommandLine"):
                                denied.append({"kind": "command", "target": params["CommandLine"]})
                            else:
                                denied.append({"kind": "other", "target": f"{name} {json.dumps(params, ensure_ascii=False)}"})
                            await progress.add(f"⛔ Bị chặn: {denied[-1]['target'][:120]}", force=True)
                        else:
                            await progress.add(f"⚠️ {name} lỗi: {(err.splitlines() or [''])[0][:100]}")
                elif stype == "agent_response" and su.get("text_delta"):
                    texts[idx] = texts.get(idx, "") + su["text_delta"]
                    if state == "DONE" and texts[idx].strip():
                        await progress.add(f"💬 {texts[idx].strip().splitlines()[0][:120]}")
            elif kind == "result":
                result = ev.get("result") or {}
        await proc.wait()
    finally:
        RUNNING.pop(key, None)
    stderr = (await stderr_task).decode(errors="replace")

    stopped = was_stopped(context, key)
    ok = result is not None and result.get("status") == "SUCCESS" and not stopped
    await progress.finish(f"✅ Xong sau {progress.elapsed}s, {len(progress.steps)} bước" if ok
                          else f"{'⏹' if stopped else '❌'} Kết thúc sau {progress.elapsed}s")
    if stopped:
        await context.bot.send_message(chat_id, "⏹ Đã dừng.", message_thread_id=thread_id)
        return
    if result is None:
        await send_long(context, chat_id, thread_id,
                        f"❌ Antigravity thoát với mã {proc.returncode}\n```\n{stderr[-2500:] or '(không có log)'}\n```")
        return

    if result.get("conversation_id"):
        t["agy_conversation_id"] = result["conversation_id"]
        save_state()
    text = (result.get("response")
            or (texts[max(texts)] if texts else "")
            or result.get("error")
            or "")
    if result.get("status") != "SUCCESS":
        detail = text or stderr.strip()[-2500:] or "(Antigravity không trả lời văn bản)"
        text = f"❌ {result.get('status')}: {detail}\n\nNếu phiên bị hỏng, thử /reset."
    elif not text:
        text = "(Antigravity không trả lời văn bản)"
    usage = result.get("usage") or {}
    text += f"\n\n🔢 {usage.get('total_tokens', '?')} tokens · {result.get('num_turns', '?')} lượt"
    await send_long(context, chat_id, thread_id, text)

    if not denied:
        denied = [{"kind": "other", "target": a.get("display_name") or a.get("action", "?")}
                  for a in result.get("denied_actions") or []]
    if denied:
        await ask_agy_permission(context, chat_id, thread_id, key, denied)


async def ask_agy_permission(context, chat_id: int, thread_id: int | None, key: str, denied: list[dict]) -> None:
    token = secrets.token_hex(6)
    context.bot_data.setdefault("agy_denied", {})[token] = {
        "key": key, "chat_id": chat_id, "thread_id": thread_id, "denied": denied}
    buttons = [InlineKeyboardButton("✅ Cho phép & chạy tiếp", callback_data=f"agyperm:{token}:allow")]
    if any(d["kind"] == "command" for d in denied):
        buttons.append(InlineKeyboardButton("♾ Luôn cho phép", callback_data=f"agyperm:{token}:always"))
    buttons.append(InlineKeyboardButton("❌ Bỏ qua", callback_data=f"agyperm:{token}:skip"))
    listing = "\n".join(f"• {d['target'][:300]}" for d in denied[:10])
    text = (f"🔐 <b>Antigravity bị chặn {len(denied)} thao tác:</b>\n<pre>{html.escape(listing)}</pre>\n"
            "<i>✅ chạy lại lượt này với full quyền · ♾ lưu rule vào settings của agy (áp dụng mọi dự án)</i>")
    await context.bot.send_message(chat_id, text[:4000], message_thread_id=thread_id, parse_mode=ParseMode.HTML,
                                   reply_markup=InlineKeyboardMarkup([buttons[:2], buttons[2:]]))


def agy_allow_rules(denied: list[dict]) -> list[str]:
    """Rule dạng command(<2 từ đầu>), ví dụ command(npm run)."""
    rules = []
    for d in denied:
        if d["kind"] == "command":
            words = d["target"].split()
            rule = f"command({' '.join(words[:2])})"
            if words and rule not in rules:
                rules.append(rule)
    return rules


def add_agy_allow_rules(rules: list[str]) -> list[str]:
    """Thêm rule vào permissions.allow của agy, giữ nguyên các khoá khác. Trả về rule mới thêm."""
    data = json.loads(AGY_SETTINGS.read_text()) if AGY_SETTINGS.exists() else {}
    allow = data.setdefault("permissions", {}).setdefault("allow", [])
    added = [r for r in rules if r not in allow]
    if added:
        allow.extend(added)
        tmp = AGY_SETTINGS.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False))
        tmp.chmod(0o600)
        tmp.replace(AGY_SETTINGS)
    return added


async def on_agy_permission(query, context, arg: str) -> None:
    token, _, choice = arg.partition(":")
    req = context.bot_data.get("agy_denied", {}).get(token)
    if not req:
        await query.answer("Yêu cầu này đã hết hạn.", show_alert=True)
        await query.edit_message_reply_markup(None)
        return
    key = req["key"]
    t = STATE["topics"].get(key)
    if choice != "skip" and (not t or engine_of(t) != "agy"):
        await query.answer("Topic không còn dùng Antigravity.", show_alert=True)
        return
    if choice != "skip" and key in RUNNING:
        await query.answer("Đang chạy, đợi xong rồi bấm lại.", show_alert=True)
        return
    context.bot_data["agy_denied"].pop(token, None)

    if choice == "skip":
        label = "❌ Đã bỏ qua"
    elif choice == "always":
        try:
            added = add_agy_allow_rules(agy_allow_rules(req["denied"]))
            label = "♾ Đã lưu rule: " + (", ".join(added) or "(đã có sẵn)")
        except (OSError, ValueError) as e:
            await query.answer(f"Không ghi được settings: {e}"[:190], show_alert=True)
            return
    else:
        label = "✅ Đã cho phép, chạy lại với full quyền"
    await query.answer(label[:190])
    original = query.message.text_html or ""
    try:
        await query.edit_message_text(f"{original}\n\n<b>{html.escape(label)}</b>"[:4096], parse_mode=ParseMode.HTML)
    except BadRequest:
        await query.edit_message_reply_markup(None)
    if choice == "skip":
        return

    listing = "\n".join(f"- {d['target']}" for d in req["denied"])
    prompt = ("Người dùng đã CHO PHÉP các thao tác bị chặn ở lượt trước. "
              f"Hãy thực hiện lại chúng và tiếp tục công việc:\n{listing}")
    await run_agy(context, req["chat_id"], req["thread_id"], key, t, prompt,
                  skip_permissions=(choice == "allow"))


async def set_commands(app: Application) -> None:
    """Đăng ký menu lệnh để gõ "/" là Telegram hiện gợi ý."""
    await app.bot.set_my_commands([
        BotCommand("new", "Tạo dự án hoặc /new [-o] <path> [claude|agy]"),
        BotCommand("open", "Chọn dự án hoặc /open [-o] <path> [claude|agy]"),
        BotCommand("engine", "Chọn engine (Claude / Antigravity)"),
        BotCommand("call", "Gửi lệnh gốc cho engine (vd: /call /usage)"),
        BotCommand("cmd", "Chạy lệnh shell trực tiếp (vd: /cmd ls -lah)"),
        BotCommand("mode", "Chọn chế độ quyền"),
        BotCommand("info", "Thông tin topic"),
        BotCommand("stop", "Dừng tác vụ đang chạy"),
        BotCommand("reset", "Bắt đầu phiên mới"),
        BotCommand("help", "Hướng dẫn"),
    ])


def main() -> None:
    if not ALLOWED_USERS:
        raise SystemExit("ALLOWED_USER_IDS trống: bắt buộc whitelist user ID của bạn.")
    PROJECTS_ROOT.mkdir(parents=True, exist_ok=True)
    app = Application.builder().token(TOKEN).concurrent_updates(True).post_init(set_commands).build()
    app.add_handler(CommandHandler(["start", "help", "h"], cmd_help))
    app.add_handler(CommandHandler(["new", "n"], cmd_new))
    app.add_handler(CommandHandler(["open", "o"], cmd_open))
    app.add_handler(CommandHandler(["info", "i"], cmd_info))
    app.add_handler(CommandHandler(["reset", "r"], cmd_reset))
    app.add_handler(CommandHandler(["mode", "m"], cmd_mode))
    app.add_handler(CommandHandler(["engine", "e"], cmd_engine))
    app.add_handler(CommandHandler("call", cmd_call))
    app.add_handler(CommandHandler("cmd", cmd_shell))
    app.add_handler(CommandHandler(["stop", "s"], cmd_stop))
    app.add_handler(CallbackQueryHandler(on_callback))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_message))
    log.info("Projects root: %s | allowed roots: %s | allowed users: %s",
             PROJECTS_ROOT, [str(r) for r in ALLOWED_ROOTS], ALLOWED_USERS)
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
