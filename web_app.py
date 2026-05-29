"""
万能方案参谋 — Web 聊天界面
"""
import sys
import io
import json
import traceback
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

if sys.platform == "win32":
    try:
        if hasattr(sys.stdout, "buffer") and sys.stdout.encoding != "utf-8":
            sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8")
        if hasattr(sys.stderr, "buffer") and sys.stderr.encoding != "utf-8":
            sys.stderr = io.TextIOWrapper(sys.stderr.buffer, encoding="utf-8")
    except (ValueError, AttributeError):
        pass

import gradio as gr
from workflow_engine import _load_prompt, save_chat_history, load_chat_history, _load_profile
from llm_client import call_llm, check_status
from kb_summary import generate_summary, check_kb_changed, load_summary
from config import NODE_CONFIG, KNOWLEDGE_BASE_DIR, ROOT_DIR, check_config

# ============================================================
# 对话管理（多对话支持）—— 原子写入 + 索引恢复 + 损坏清理
# ============================================================
CONV_DIR = ROOT_DIR / "conversations"
CONV_INDEX_FILE = CONV_DIR / "index.json"
CONV_INDEX_BAK = CONV_DIR / "index.json.bak"

import os


def _ensure_conv_dir():
    CONV_DIR.mkdir(exist_ok=True)


def _atomic_write_json(filepath: Path, data) -> bool:
    """原子写入：先写 .tmp，再 rename（同文件系统保证原子性）。失败返回 False。"""
    _ensure_conv_dir()
    tmp = filepath.with_suffix(filepath.suffix + ".tmp")
    try:
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, filepath)
        return True
    except Exception:
        if tmp.exists():
            try:
                tmp.unlink()
            except Exception:
                pass
        return False


def _is_valid_conv_entry(entry: dict) -> bool:
    """验证 index 中的对话条目是否合法"""
    return (
        isinstance(entry, dict)
        and isinstance(entry.get("id"), str)
        and len(entry["id"]) > 0
        and isinstance(entry.get("title"), str)
    )


def _has_valid_messages(conv_id: str) -> bool:
    """检查对话文件是否有实际消息内容（不是空 []）"""
    f = CONV_DIR / f"{conv_id}.json"
    if not f.exists():
        return False
    try:
        data = json.loads(f.read_text(encoding="utf-8"))
        return isinstance(data, list) and len(data) > 0
    except Exception:
        return False


def _load_index() -> dict:
    """加载索引。若损坏则从磁盘恢复。"""
    _ensure_conv_dir()
    if not CONV_INDEX_FILE.exists():
        return _recover_index_from_disk()

    # 尝试加载
    try:
        raw = CONV_INDEX_FILE.read_text(encoding="utf-8")
        data = json.loads(raw)
    except Exception:
        return _recover_index_from_disk()

    # 验证结构
    if not isinstance(data, dict) or not isinstance(data.get("conversations"), list):
        return _recover_index_from_disk()

    # 过滤无效条目，去重
    seen = set()
    valid = []
    for c in data["conversations"]:
        if not _is_valid_conv_entry(c):
            continue
        cid = c["id"]
        if cid in seen:
            continue
        seen.add(cid)
        valid.append(c)

    data["conversations"] = valid

    # 验证 active_id
    active = data.get("active_id")
    if active and not any(c["id"] == active for c in valid):
        data["active_id"] = valid[0]["id"] if valid else None

    return data


def _recover_index_from_disk() -> dict:
    """从 conversations/ 目录扫描有效 .json 文件重建索引。同时清理空文件。"""
    _ensure_conv_dir()
    recovered = []
    for f in sorted(CONV_DIR.glob("*.json")):
        name = f.name
        if name in ("index.json", "index.json.bak", "index.json.tmp"):
            continue
        conv_id = f.stem
        if not _has_valid_messages(conv_id):
            # 清理空文件（2字节 [] 或 0 字节）
            if f.stat().st_size <= 3:
                try:
                    f.unlink()
                except Exception:
                    pass
            continue
        # 从文件修改时间推断时间戳
        mtime = datetime.fromtimestamp(f.stat().st_mtime).isoformat()
        ctime = datetime.fromtimestamp(f.stat().st_ctime).isoformat()
        title = f"恢复的对话 ({conv_id[:8]}...)"
        recovered.append({
            "id": conv_id,
            "title": title,
            "created_at": ctime,
            "updated_at": mtime,
        })

    recovered.sort(key=lambda x: x["updated_at"], reverse=True)
    active_id = recovered[0]["id"] if recovered else None
    index = {"conversations": recovered, "active_id": active_id}
    _atomic_write_json(CONV_INDEX_FILE, index)
    return index


def _save_index(data: dict):
    """保存索引（原子写入 + 备份）。"""
    _ensure_conv_dir()
    # 备份旧索引
    if CONV_INDEX_FILE.exists():
        try:
            CONV_INDEX_BAK.write_text(CONV_INDEX_FILE.read_text(encoding="utf-8"), encoding="utf-8")
        except Exception:
            pass
    _atomic_write_json(CONV_INDEX_FILE, data)


def _load_conv(conv_id: str) -> list:
    """加载对话消息，返回有效列表（损坏则返回 []）。尝试多种编码以兼容历史数据。"""
    f = CONV_DIR / f"{conv_id}.json"
    if not f.exists():
        return []
    raw = None
    for enc in ("utf-8", "gbk", "latin-1"):
        try:
            raw = f.read_text(encoding=enc)
            break
        except (UnicodeDecodeError, UnicodeError):
            continue
    if raw is None:
        return []
    try:
        data = json.loads(raw)
        if isinstance(data, list):
            return data
    except Exception:
        pass
    return []


def _save_conv(conv_id: str, messages: list):
    """保存对话消息（原子写入），只保留最近 100 条。自动规范化 Gradio 6 格式。"""
    _ensure_conv_dir()
    normalized = _normalize_messages(messages)
    to_save = normalized[-100:] if normalized else []
    f = CONV_DIR / f"{conv_id}.json"
    _atomic_write_json(f, to_save)


def _create_conv(title: str = "新对话") -> str:
    conv_id = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    index = _load_index()
    index["conversations"].insert(0, {
        "id": conv_id,
        "title": title,
        "created_at": datetime.now().isoformat(),
        "updated_at": datetime.now().isoformat(),
    })
    index["active_id"] = conv_id
    _save_index(index)
    _save_conv(conv_id, [])
    return conv_id


def _delete_conv(conv_id: str):
    index = _load_index()
    index["conversations"] = [c for c in index["conversations"] if c["id"] != conv_id]
    if index["active_id"] == conv_id:
        remaining = index["conversations"]
        index["active_id"] = remaining[0]["id"] if remaining else None
    _save_index(index)
    conv_file = CONV_DIR / f"{conv_id}.json"
    if conv_file.exists():
        try:
            conv_file.unlink()
        except Exception:
            pass
    return index


def _auto_title(conv_id: str, messages: list):
    """用第一条用户消息作为对话标题（处理编码损坏的标题）。"""
    index = _load_index()
    for c in index["conversations"]:
        if c["id"] != conv_id:
            continue
        # 需要更新标题：title 为默认值、或包含乱码特征
        title_needs_update = (
            c["title"] == "新对话"
            or "恢复的对话" in c["title"]
            or any(ord(ch) > 127 and ord(ch) < 256 for ch in c["title"])  # latin-1 范围的"中文"字节 = 乱码
        )
        if not title_needs_update:
            continue
        for m in messages:
            if m.get("role") == "user":
                raw = _get_content(m)
                title = raw[:40].replace("\n", " ")
                c["title"] = title if len(title) < 40 else title[:37] + "..."
                break
        c["updated_at"] = datetime.now().isoformat()
        _save_index(index)
        return


def _update_conv_time(conv_id: str):
    index = _load_index()
    for c in index["conversations"]:
        if c["id"] == conv_id:
            c["updated_at"] = datetime.now().isoformat()
            _save_index(index)
            return


def _get_conv_choices() -> list:
    """返回 [(label, value), ...] 用于 Radio 组件"""
    index = _load_index()
    choices = []
    for c in sorted(index["conversations"],
                    key=lambda x: x.get("updated_at", x.get("created_at", "")),
                    reverse=True):
        label = c["title"]
        choices.append((label, c["id"]))
    return choices


def _get_active_id() -> str | None:
    return _load_index().get("active_id")


def _set_active_id(conv_id: str):
    index = _load_index()
    if any(c["id"] == conv_id for c in index["conversations"]):
        index["active_id"] = conv_id
        _save_index(index)

# ============================================================
# 消息格式兼容（Gradio 6 content 可能是 list 或 str）
# ============================================================
def _get_content(msg: dict) -> str:
    """从 Gradio 6 消息中提取文本内容，兼容旧格式。"""
    content = msg.get("content", "") if isinstance(msg, dict) else ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for block in content:
            if isinstance(block, dict) and block.get("type") == "text":
                parts.append(block.get("text", ""))
        return "\n".join(parts)
    return str(content) if content else ""


def _normalize_messages(messages: list) -> list:
    """将 Gradio 6 格式消息转为简单 {role, content} 格式用于存储。"""
    result = []
    for m in (messages or []):
        if not isinstance(m, dict):
            continue
        role = m.get("role", "")
        if role not in ("user", "assistant"):
            continue
        result.append({"role": role, "content": _get_content(m)})
    return result


# ============================================================
# 辅助函数
# ============================================================
def _call_node(node_id: str, user_message: str, images=None) -> str:
    cfg = NODE_CONFIG[node_id]
    sp = _load_prompt(node_id)
    return call_llm(
        provider=cfg["provider"], model=cfg["model"],
        system_prompt=sp, user_message=user_message,
        temperature=cfg["temperature"], max_tokens=cfg["max_tokens"],
        stream=False, images=images,
    )

def _stream_final(user_message: str) -> str:
    cfg = NODE_CONFIG["final_decision"]
    sp = _load_prompt("final_decision")
    return call_llm(
        provider=cfg["provider"], model=cfg["model"],
        system_prompt=sp, user_message=user_message,
        temperature=cfg["temperature"], max_tokens=cfg["max_tokens"],
        stream=False,
    )

def _summary_date() -> str:
    from kb_summary import KB_DEEP_OUTPUT_DIR
    d = KB_DEEP_OUTPUT_DIR
    if d.exists():
        files = [f for f in d.iterdir() if f.is_file() and f.suffix == ".md"]
        if files:
            latest = max(f.stat().st_mtime for f in files)
            return datetime.fromtimestamp(latest).strftime("%Y-%m-%d %H:%M")
    return "尚未生成"

def _add_to_kb(file_obj):
    import shutil
    if file_obj is None:
        return "", ""
    src = Path(file_obj)
    dest = KNOWLEDGE_BASE_DIR / src.name
    shutil.copy2(src, dest)
    return f"✅ {src.name} 已加入知识库", _render_kb_panel()

def _file_icon(ext: str) -> str:
    return {
        ".pdf": "📕", ".xlsx": "📊", ".xls": "📊",
        ".md": "📝", ".txt": "📄", ".csv": "📊",
        ".json": "📋", ".png": "🖼️", ".jpg": "🖼️",
        ".jpeg": "🖼️", ".gif": "🖼️",
        ".docx": "📝", ".doc": "📝",
        ".pptx": "📽️", ".ppt": "📽️",
        ".html": "🌐", ".htm": "🌐",
    }.get(ext.lower(), "📎")

def _format_size(n: int) -> str:
    if n >= 1024 * 1024:
        return f"{n / (1024*1024):.1f} MB"
    if n >= 1024:
        return f"{n / 1024:.0f} KB"
    return f"{n} B"

def _persist(history: list):
    """保存到服务器端 chat_history.json（全局备份）"""
    data = _normalize_messages(history[-50:])
    save_chat_history(data)

# ============================================================
# KB 面板渲染
# ============================================================
def _render_kb_panel() -> str:
    if not KNOWLEDGE_BASE_DIR.exists():
        files_section = "📭 *知识库文件夹不存在*"
    else:
        files = [f for f in sorted(KNOWLEDGE_BASE_DIR.iterdir())
                 if f.is_file() and not f.name.startswith(".")]
        if not files:
            files_section = "📭 *暂无文件*"
        else:
            lines = ["| 文件 | 大小 |", "|------|------|"]
            for f in files:
                icon = _file_icon(f.suffix.lower())
                size = _format_size(f.stat().st_size)
                lines.append(f"| {icon} {f.name} | {size} |")
            files_section = "\n".join(lines)

    summary = load_summary()
    if not summary:
        summary_section = "*尚未生成摘要，发送消息自动生成*"
    else:
        preview = summary[:500].replace("\n", "\n> ")
        more = "\n\n> …" if len(summary) > 500 else ""
        summary_section = (
            f"**{len(summary):,} 字符** · {_summary_date()}\n\n"
            f"> {preview}{more}"
        )

    changed = check_kb_changed()
    if not KNOWLEDGE_BASE_DIR.exists():
        status = "⚪ 未就绪"
    else:
        files = [f for f in KNOWLEDGE_BASE_DIR.iterdir() if f.is_file()]
        fc = len(files)
        if fc == 0:
            status = "🟡 知识库为空"
        elif changed:
            status = f"🟡 待更新 · {fc} 文件"
        else:
            status = f"🟢 就绪 · {fc} 文件 · {len(summary):,} 字符"

    return (
        f"## 📄 文件列表\n\n{files_section}\n\n"
        f"## 📝 摘要预览\n\n{summary_section}\n\n"
        f"---\n{status}"
    )


# ============================================================
# chat_fn —— 核心对话逻辑，逐步 yield history
# ============================================================
def chat_fn(message: str, history: list, use_kb: bool = True):
    """对话回调，逐步 yield history，每步都持久化。
    use_kb=False 时跳过知识库注入，给出通用回答。"""
    msg = message.strip()
    if not msg:
        yield history
        return

    # ---- /update ----
    if msg.lower().startswith("/update") or msg == "更新知识库":
        history.append({"role": "user", "content": message})
        idx = len(history)
        history.append({"role": "assistant",
                        "content": "🔄 正在扫描知识库并生成摘要..."})
        yield history

        steps = []
        def progress(s):
            steps.append(s)
            history[idx] = {"role": "assistant",
                          "content": "🔄 " + "\n".join(f"  {st}" for st in steps)}
        try:
            summary = generate_summary(progress_callback=progress)
            kb_ct = len([f for f in KNOWLEDGE_BASE_DIR.iterdir() if f.is_file()])
            history[idx] = {"role": "assistant",
                          "content": f"✅ 知识库摘要已更新\n\n"
                                     f"📊 {kb_ct} 个文件 → {len(summary)} 字符\n"
                                     f"📅 {_summary_date()}\n\n"
                                     f"现在可以提问了。"}
        except Exception as e:
            history[idx] = {"role": "assistant",
                          "content": f"❌ 摘要生成失败: {e}"}
        yield history
        _persist(history)
        return

    # ---- /status ----
    if msg.lower().startswith("/status"):
        history.append({"role": "user", "content": message})
        history.append({"role": "assistant",
                        "content": f"## 📊 系统状态\n\n{_render_kb_panel()}"})
        yield history
        _persist(history)
        return

    # ---- 正常对话 ----
    auto_updated = False
    if use_kb and check_kb_changed():
        history.append({"role": "user", "content": message})
        prog_idx = len(history)
        history.append({"role": "assistant",
                        "content": "🔄 知识库有变更，正在自动更新摘要..."})
        yield history
        try:
            generate_summary()
        except Exception:
            pass
        history.pop(prog_idx)
        auto_updated = True

    kb_summary = load_summary() if use_kb else ""

    # 防无限追问：统计连续 NEED_INFO 次数，超过阈值强制推进
    MAX_FOLLOWUP = 5
    need_info_count = 0
    for h in reversed(history):
        if h.get("role") == "assistant":
            content_upper = _get_content(h).upper().replace(" ", "")
            if "[STATUS:NEED_INFO]" in content_upper or "追问" in _get_content(h) or "请补充" in _get_content(h):
                need_info_count += 1
            else:
                break
        elif h.get("role") == "user":
            continue
        else:
            break
    force_proceed = need_info_count >= MAX_FOLLOWUP

    parts = []
    if force_proceed:
        parts.append("[系统指令] 你已经连续追问了 5 次，必须立即停止提问。"
                      "请直接基于现有信息输出 [STATUS: READY]，锁定当前边界条件，进入方案生成阶段。"
                      "对于信息不完整的部分做通用适配处理，并在方案文末标注「推测声明」列出基于推测的内容。")
    profile = _load_profile()
    if profile:
        parts.append(f"--- 用户个人画像（始终在线上下文）---\n{profile}")
    if use_kb and kb_summary:
        parts.append(f"--- 知识库摘要（制定方案时必须参考）---\n{kb_summary}")
    elif not use_kb:
        parts.append("[系统指令] 用户已关闭知识库参考，请给出通用回答，不要参考任何特定文件。")
    recent_history = [h for h in history if h.get("role") in ("user", "assistant")]
    if recent_history:
        parts.append("--- 最近对话 ---")
        for h in recent_history[-8:]:
            role = "用户" if h["role"] == "user" else "AI"
            parts.append(f"[{role}]: {_get_content(h)[:800]}")
    parts.append(f"用户的当前诉求：{msg}")
    boundary_msg = "\n\n".join(parts)

    if not auto_updated:
        history.append({"role": "user", "content": message})

    # 节点 1: 边界探索官
    b_idx = len(history)
    history.append({"role": "assistant", "content": "🔍 正在分析需求边界..."})
    yield history
    try:
        boundary_result = _call_node("boundary_explorer", boundary_msg)
    except Exception as e:
        history[b_idx] = {"role": "assistant", "content": f"❌ 分析失败: {e}"}
        yield history
        _persist(history)
        return

    if not check_status(boundary_result):
        history[b_idx] = {"role": "assistant", "content": boundary_result}
        yield history
        _persist(history)
        return

    # 节点 2: 架构师
    history[b_idx] = {"role": "assistant", "content": "🏗️ 正在构建方案框架..."}
    yield history

    arch_msg = f"边界与推演参考：\n{boundary_result}\n\n当前诉求：{msg}"
    if use_kb and kb_summary:
        arch_msg += f"\n\n--- 知识库摘要 ---\n{kb_summary}"

    a_idx = len(history)
    history.append({"role": "assistant", "content": ""})
    try:
        architect = _call_node("system_architect", arch_msg)
    except Exception as e:
        history[a_idx] = {"role": "assistant", "content": f"❌ 方案构建失败: {e}"}
        yield history
        _persist(history)
        return

    history[a_idx] = {"role": "assistant", "content": architect}
    yield history

    # 节点 3: 红队刺客
    c_idx = len(history)
    history.append({"role": "assistant", "content": "🗡️ 正在压力测试方案..."})
    yield history
    try:
        critic = _call_node("red_team_critic", f"方案初稿：\n{architect}")
    except Exception as e:
        history[c_idx] = {"role": "assistant", "content": f"❌ 审查失败: {e}"}
        yield history
        _persist(history)
        return

    history[c_idx] = {"role": "assistant", "content": critic}
    yield history

    # 节点 4: 终审决断
    f_idx = len(history)
    history.append({"role": "assistant", "content": ""})
    try:
        final = _stream_final(
            f"方案初稿：\n{architect}\n\n红队测试：\n{critic}")
    except Exception as e:
        history[f_idx] = {"role": "assistant", "content": f"❌ 终审失败: {e}"}
        yield history
        _persist(history)
        return

    history[f_idx] = {"role": "assistant",
                      "content": final + "\n\n---\n✅ *方案生成完毕*"}
    yield history
    _persist(history)


def _handle_submit(message: str, history: list, use_kb: bool = True):
    """包装 chat_fn，使输出适配 [chatbot, msg_input] 双输出。
    对话保存到 _handle_submit 调用方负责（通过 .then() 回调）。"""
    for updated_history in chat_fn(message, history, use_kb=use_kb):
        yield updated_history, ""


def _save_current_conv(chatbot_val: list, active_id: str | None):
    """将当前 chatbot 内容保存到活跃对话文件"""
    if not active_id or not chatbot_val:
        return
    _save_conv(active_id, chatbot_val)
    _auto_title(active_id, chatbot_val)
    _update_conv_time(active_id)


# ============================================================
# UI 构建
# ============================================================
AVATAR_PATH = str(ROOT_DIR / "assets" / "ai_avatar.svg")

PLACEHOLDER_HTML = (
    "<div style='text-align:center;padding:48px 0'>"
    "<div style='font-size:48px;margin-bottom:16px'>🧠</div>"
    "<div style='font-size:18px;font-weight:600;color:#1e293b;margin-bottom:8px'>"
    "万能方案参谋</div>"
    "<div style='font-size:14px;color:#64748b'>"
    "输入你的方案需求，AI 四节点闭环打磨方案<br>"
    "信息不足时会追问（最多 3 次），绝不瞎编</div>"
    "<div style='margin-top:24px;font-size:12px;color:#94a3b8'>"
    "试试：帮我做职业转型方案 · 设计一个学习计划 · 制定项目执行SOP"
    "</div></div>"
)

CSS = """
/* ---- 全局 ---- */
footer { visibility: hidden; }

/* ---- 侧边栏卡片化 ---- */
#kb-panel {
    background: rgba(255,255,255,0.6);
    border-radius: 12px;
    padding: 12px;
    margin-bottom: 12px;
    border: 1px solid rgba(0,0,0,0.06);
    backdrop-filter: blur(8px);
}

/* ---- 知识库开关 ---- */
#kb-toggle {
    margin-top: 10px !important;
    margin-bottom: 10px !important;
    padding: 10px 14px !important;
    background: rgba(255,255,255,0.5) !important;
    border-radius: 10px !important;
    border: 1px solid rgba(0,0,0,0.06) !important;
}

/* ---- 输入框美化 ---- */
input[type="text"], textarea {
    border-radius: 12px !important;
    border: 1.5px solid #e2e8f0 !important;
    transition: border-color 0.2s !important;
    padding: 10px 14px !important;
}
input[type="text"]:focus, textarea:focus {
    border-color: #818cf8 !important;
    box-shadow: 0 0 0 3px rgba(129,140,248,0.12) !important;
}

/* ---- 上传区域 ---- */
#kb-upload-area {
    border: 2px dashed #e2e8f0 !important;
    border-radius: 10px !important;
    padding: 10px !important;
    transition: border-color 0.2s !important;
}
#kb-upload-area:hover {
    border-color: #818cf8 !important;
}

/* ---- 按钮美化 ---- */
#kb-refresh-btn {
    margin-top: 8px !important;
}
"""


def build_ui():
    with gr.Blocks(title="万能方案参谋", fill_height=True) as demo:

        # ---- 左侧边栏 ----
        with gr.Sidebar(width=340, open=True, label="📚 知识库"):

            # ---- 对话管理 ----
            gr.Markdown("### 💬 对话管理")
            conv_state = gr.State({"active_id": None})

            with gr.Row():
                new_chat_btn = gr.Button("➕ 新建对话", size="sm", variant="primary")
                delete_chat_btn = gr.Button("🗑 删除对话", size="sm", variant="secondary")

            conv_radio = gr.Radio(
                label="对话列表",
                choices=[],
                interactive=True,
                elem_id="conv-radio",
            )

            gr.Markdown("---")

            # ---- 知识库状态 ----
            gr.Markdown("### 📊 知识库状态")
            kb_panel_md = gr.Markdown(
                _render_kb_panel(),
                elem_id="kb-panel",
            )

            with gr.Row():
                kb_refresh_btn = gr.Button(
                    "🔄 刷新摘要", size="sm", variant="secondary",
                    elem_id="kb-refresh-btn",
                )

            kb_toggle = gr.Checkbox(
                label="🧠 参考我的知识库",
                value=True,
                interactive=True,
                info="开启后 AI 会基于你的知识库文件制定方案；关闭后给出通用回答。",
                elem_id="kb-toggle",
            )

            gr.Markdown("### 📎 添加文件")
            with gr.Column(elem_id="kb-upload-area"):
                kb_upload = gr.File(
                    file_types=[".pdf", ".xlsx", ".xls", ".docx", ".pptx", ".ppt",
                                 ".txt", ".md", ".csv", ".json", ".html", ".htm",
                                 ".png", ".jpg", ".jpeg", ".gif"],
                    container=False,
                )
            kb_upload_msg = gr.Markdown("")

            gr.Markdown("### 📋 最后回复 · 下载/复制")

            with gr.Row():
                download_btn = gr.Button(
                    "📥 下载回复", size="sm", variant="primary",
                    elem_id="download-btn",
                )
                download_file = gr.File(
                    label="",
                    container=False,
                    visible=False,
                )

            md_copy_box = gr.Textbox(
                label="原始 Markdown（可全选复制）",
                placeholder="发送消息后，此处显示 AI 回复的原始 Markdown…",
                lines=6,
                max_lines=12,
                interactive=True,
                container=True,
            )

        # ---- 主区域 ----
        chatbot = gr.Chatbot(
            height=620,
            layout="bubble",
            placeholder=PLACEHOLDER_HTML,
            avatar_images=(None, AVATAR_PATH),
        )

        with gr.Row():
            msg_input = gr.Textbox(
                placeholder="输入诉求，例如：帮我做职业转型方案...",
                container=False,
                autofocus=True,
                scale=9,
            )
            submit_btn = gr.Button("🚀 发送", variant="primary", size="sm", scale=1)
            stop_btn = gr.Button("⏹ 停止", variant="secondary", size="sm", scale=1)

        # ============================================================
        # 事件绑定
        # ============================================================

        # ---- 对话管理事件 ----
        def _on_new_chat(current_chatbot, current_state):
            """新建对话：保存当前 → 创建新对话 → 清空界面"""
            active_id = current_state.get("active_id")
            if active_id and current_chatbot:
                _save_current_conv(current_chatbot, active_id)
            new_id = _create_conv()
            choices = _get_conv_choices()
            new_state = {"active_id": new_id}
            return [], new_state, gr.update(choices=choices, value=new_id)

        new_chat_btn.click(
            _on_new_chat,
            [chatbot, conv_state],
            [chatbot, conv_state, conv_radio],
        )

        def _on_select_conv(selected_id, current_chatbot, current_state):
            """切换对话：保存当前 → 加载选中对话"""
            active_id = current_state.get("active_id")
            if active_id and active_id != selected_id and current_chatbot:
                _save_current_conv(current_chatbot, active_id)
            if selected_id:
                _set_active_id(selected_id)
                messages = _load_conv(selected_id)
                return messages, {"active_id": selected_id}
            return current_chatbot, current_state

        conv_radio.select(
            _on_select_conv,
            [conv_radio, chatbot, conv_state],
            [chatbot, conv_state],
        )

        def _on_delete_chat(selected_id, current_chatbot, current_state):
            """删除对话"""
            if not selected_id:
                return current_chatbot, current_state, gr.update(choices=_get_conv_choices())
            # 保存当前对话（可能是要删除的，也可能是别的）
            active_id = current_state.get("active_id")
            if active_id and current_chatbot:
                _save_current_conv(current_chatbot, active_id)
            index = _delete_conv(selected_id)
            new_active = index.get("active_id")
            if new_active:
                messages = _load_conv(new_active)
                new_state = {"active_id": new_active}
                choices = _get_conv_choices()
                return messages, new_state, gr.update(choices=choices, value=new_active)
            else:
                # 没有对话了，创建一个新的
                new_id = _create_conv()
                new_state = {"active_id": new_id}
                choices = _get_conv_choices()
                return [], new_state, gr.update(choices=choices, value=new_id)

        delete_chat_btn.click(
            _on_delete_chat,
            [conv_radio, chatbot, conv_state],
            [chatbot, conv_state, conv_radio],
        )

        # ---- 消息发送事件 ----
        def _on_submit(message, history, conv_state_dict, use_kb):
            """提交消息：确保有活跃对话 → 运行 chat_fn → 结束后保存"""
            active_id = conv_state_dict.get("active_id")
            # 如果还没有活跃对话，自动创建一个
            if not active_id:
                active_id = _create_conv()
                conv_state_dict = {"active_id": active_id}
            # 如果我们有已保存的对话消息，使用它们作为 history
            saved_msgs = _load_conv(active_id)
            if saved_msgs:
                history = saved_msgs

            final_history = list(history) if history else []
            try:
                for updated_history, cleared in _handle_submit(message, history, use_kb=use_kb):
                    final_history = updated_history
                    yield updated_history, cleared, conv_state_dict
            except Exception as e:
                traceback.print_exc()
                error_msg = f"❌ 处理失败: {e}"
                if final_history:
                    final_history.append({"role": "assistant", "content": error_msg})
                else:
                    final_history = [{"role": "assistant", "content": error_msg}]
                yield final_history, "", conv_state_dict
                return
            finally:
                # 无论成功或失败，都尝试保存对话
                try:
                    if final_history:
                        _save_current_conv(final_history, active_id)
                        _persist(final_history)
                except Exception as save_err:
                    traceback.print_exc()
                    print(f"[ERROR] 对话保存失败: {save_err}", flush=True)

        submit_event = submit_btn.click(
            _on_submit, [msg_input, chatbot, conv_state, kb_toggle],
            [chatbot, msg_input, conv_state],
            concurrency_id="chat",
        ).then(
            lambda: gr.update(choices=_get_conv_choices()),
            None, conv_radio,
        )

        enter_event = msg_input.submit(
            _on_submit, [msg_input, chatbot, conv_state, kb_toggle],
            [chatbot, msg_input, conv_state],
            concurrency_id="chat",
        ).then(
            lambda: gr.update(choices=_get_conv_choices()),
            None, conv_radio,
        )

        stop_btn.click(None, None, None, cancels=[submit_event, enter_event])

        # ---- KB 事件 ----
        kb_upload.upload(
            _add_to_kb,
            kb_upload,
            [kb_upload_msg, kb_panel_md],
        ).then(
            lambda: "✅ 文件已添加。点击「🔄 刷新摘要」或发送任意消息以更新摘要。",
            None, kb_upload_msg,
        )

        kb_refresh_btn.click(_refresh_kb, None, [kb_panel_md, kb_upload_msg])

        chatbot.change(_render_kb_panel, None, kb_panel_md)
        chatbot.change(_latest_assistant_md, chatbot, md_copy_box)

        download_btn.click(
            _download_response, chatbot, download_file,
        ).then(
            lambda f: gr.update(visible=True, value=f) if f else gr.update(visible=False),
            download_file, download_file,
        )

        # ---- 页面加载：恢复上次的活跃对话 ----
        def _on_page_load():
            """页面加载时恢复活跃对话"""
            _ensure_conv_dir()
            index = _load_index()
            active_id = index.get("active_id")
            choices = _get_conv_choices()
            if active_id:
                messages = _load_conv(active_id)
                return messages, {"active_id": active_id}, gr.update(choices=choices, value=active_id)
            # 没有任何对话，创建一个
            if not index["conversations"]:
                active_id = _create_conv()
                choices = _get_conv_choices()
                return [], {"active_id": active_id}, gr.update(choices=choices, value=active_id)
            return [], {"active_id": None}, gr.update(choices=choices)

        demo.load(
            _on_page_load, None, [chatbot, conv_state, conv_radio],
        )
        demo.load(_render_kb_panel, None, kb_panel_md)

    return demo


def _refresh_kb() -> tuple:
    """手动刷新知识库摘要"""
    try:
        generate_summary()
        return _render_kb_panel(), "✅ 摘要已刷新！"
    except Exception as e:
        return _render_kb_panel(), f"❌ 刷新失败: {e}"


def _latest_assistant_md(chatbot_state: list) -> str:
    """从 chatbot state 提取最后一条 assistant 消息的原始 markdown"""
    if not chatbot_state:
        return ""
    for msg in reversed(chatbot_state):
        if isinstance(msg, dict) and msg.get("role") == "assistant":
            return _get_content(msg)
    return ""


def _download_response(chatbot_state: list) -> str | None:
    """将最后一条 assistant 回复保存为 .md 文件，返回文件路径供下载"""
    md = _latest_assistant_md(chatbot_state)
    if not md:
        return None
    dl_dir = ROOT_DIR / "downloads"
    dl_dir.mkdir(exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    fpath = dl_dir / f"AI回复_{ts}.md"
    fpath.write_text(md, encoding="utf-8")
    return str(fpath)


if __name__ == "__main__":
    issues = check_config()
    if issues:
        print("❌ 配置不完整，请检查以下项目：")
        for i in issues:
            print(f"  - {i}")
        print("\n请复制 .env.example 为 .env 并填入你的 API Key。")
        sys.exit(1)

    theme = gr.themes.Soft(
        primary_hue="indigo",
        secondary_hue="violet",
        neutral_hue="zinc",
        radius_size="lg",
    )
    demo = build_ui()
    demo.launch(
        server_name="0.0.0.0",
        server_port=7860,
        share=False,
        inbrowser=True,
        css=CSS,
        theme=theme,
    )
