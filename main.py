#!/usr/bin/env python3
"""
第一性原理·万能方案参谋 —— 交互式命令行版本

用法:
    python main.py                    # 交互模式
    python main.py --file resume.pdf  # 带附件启动
    python main.py --quick "帮我..."  # 单次快速模式

启动后：
  1. 输入你的诉求（可附带文件）
  2. 系统自动判断信息是否充足
     - 不足 → 追问，等待你补充
     - 充足 → 自动运行完整工作流，输出方案
  3. 输入 /quit 退出，/file <路径> 上传附件，/clear 清空历史
"""
import sys
import io
import logging
from pathlib import Path

# 确保项目根目录在 sys.path 中
sys.path.insert(0, str(Path(__file__).parent))

# Windows 下强制 UTF-8 输出（幂等：已包装则跳过）
if sys.platform == "win32":
    try:
        if hasattr(sys.stdout, "buffer") and sys.stdout.encoding != "utf-8":
            sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8")
        if hasattr(sys.stderr, "buffer") and sys.stderr.encoding != "utf-8":
            sys.stderr = io.TextIOWrapper(sys.stderr.buffer, encoding="utf-8")
    except (ValueError, AttributeError):
        pass

from config import check_config, OUTPUT_DIR, KNOWLEDGE_BASE_DIR, MAX_CONSECUTIVE_ERRORS
from workflow_engine import (
    run_workflow, extract_attachment,
    save_chat_history, load_chat_history,
    clear_kb_cache, _search_knowledge_base,
)
from workflow_engine import _color_print


# 日志配置
LOG_DIR = Path(__file__).parent / "logs"
LOG_DIR.mkdir(exist_ok=True)
logging.basicConfig(
    level=logging.WARNING,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    handlers=[
        logging.StreamHandler(sys.stdout),
        logging.FileHandler(LOG_DIR / "main.log", encoding="utf-8"),
    ],
)
logger = logging.getLogger("main")

WELCOME = """
╔══════════════════════════════════════════════════════════════╗
║        🧠 第一性原理·万能方案参谋 v2.0                        ║
║                                                              ║
║  基于第一性原理的自适应方案引擎。                               ║
║  系统会先分析你的需求边界，信息不足时向你追问，                  ║
║  信息充足后自动经过「架构→挑刺→终审」闭环，                    ║
║  输出包含 MVP 清单的完整 SOP。                                 ║
║                                                              ║
║  命令:                                                        ║
║    /file <路径>   上传附件 (PDF/Excel/图片等)                  ║
║    /kb list       列出知识库文件                              ║
║    /kb add <路径> 添加文件到知识库                            ║
║    /kb remove <名>从知识库移除文件                            ║
║    /kb search <词>搜索知识库                                  ║
║    /history       查看对话历史                                ║
║    /clear         清空对话历史                                ║
║    /quit          退出                                       ║
║    /help          帮助                                       ║
╚══════════════════════════════════════════════════════════════╝
"""


def main():
    # 检查配置
    issues = check_config()
    if issues:
        _color_print("❌ 配置不完整，请检查以下项目：", "red")
        for i in issues:
            print(f"  - {i}")
        print("\n请复制 .env.example 为 .env 并填入你的 API Key。")
        sys.exit(1)

    print(WELCOME)

    # 解析命令行参数
    initial_file = None
    quick_mode = None
    args = sys.argv[1:]
    i = 0
    while i < len(args):
        if args[i] == "--file" and i + 1 < len(args):
            initial_file = args[i + 1]
            i += 2
        elif args[i] == "--quick" and i + 1 < len(args):
            quick_mode = args[i + 1]
            i += 2
        else:
            i += 1

    # 加载历史对话
    chat_history: list[dict] = load_chat_history()
    if chat_history:
        _color_print(f"📂 已加载 {len(chat_history)} 轮历史对话", "cyan")

    attachment_text: str | None = None
    attachment_images: list[str] = []
    current_file: str | None = initial_file

    # 快速模式
    if quick_mode:
        if initial_file:
            _color_print(f"\n📎 正在读取附件: {initial_file}", "cyan")
            attach = extract_attachment(initial_file)
            attachment_text = attach["text"]
            attachment_images = attach["images"]
            if attachment_text:
                _color_print(f"✅ 附件文本已加载 ({len(attachment_text)} 字符)", "green")
            if attachment_images:
                _color_print(f"🖼️  附件图片 {len(attachment_images)} 张", "green")
            if not attachment_text and not attachment_images:
                _color_print("⚠️  无法提取附件内容，将仅使用文件名作为上下文", "yellow")
                attachment_text = f"[附件: {Path(initial_file).name}]"

        try:
            result = run_workflow(
                user_input=quick_mode,
                chat_history=chat_history,
                attachment_text=attachment_text,
                attachment_images=attachment_images,
                stream=True,
            )
            save_chat_history(result["chat_history"])
        except Exception as e:
            _color_print(f"\n❌ 执行失败: {e}", "red")
        return

    # 交互模式
    consecutive_errors = 0
    while True:
        try:
            user_input = input("\n> ").strip()
        except (EOFError, KeyboardInterrupt):
            print("\n👋 再见！")
            break

        if not user_input:
            continue

        # 处理命令
        if user_input.startswith("/"):
            cmd_parts = user_input.split(maxsplit=1)
            cmd = cmd_parts[0].lower()

            if cmd == "/quit" or cmd == "/exit":
                save_chat_history(chat_history)
                print("👋 再见！")
                break
            elif cmd == "/clear":
                chat_history.clear()
                attachment_text = None
                attachment_images = []
                current_file = None
                save_chat_history(chat_history)
                _color_print("✅ 对话历史已清空", "green")
                continue
            elif cmd == "/history":
                if not chat_history:
                    _color_print("暂无对话历史", "yellow")
                else:
                    print(f"\n📜 对话历史 ({len(chat_history)} 轮):")
                    for i, msg in enumerate(chat_history):
                        role = "🧑 你" if msg["role"] == "user" else "🤖 AI"
                        content = msg.get("content", "")
                        if isinstance(content, list):
                            content = " ".join(b.get("text", "") for b in content if isinstance(b, dict))
                        preview = str(content)[:120].replace("\n", " ")
                        print(f"  {i + 1}. {role}: {preview}...")
                continue
            elif cmd == "/help":
                print("""
命令:
  /file <路径>      上传附件 (PDF/Excel/图片等)
  /kb list          列出知识库文件
  /kb add <路径>    添加文件到知识库
  /kb remove <文件名> 从知识库移除文件
  /kb search <关键词> 搜索知识库
  /history          查看对话历史
  /clear            清空对话历史
  /quit             退出程序
  /help             显示此帮助

使用:
  直接在 > 后输入你的诉求，系统会自动分析。
  如果信息不足，AI 会追问你，直接在后续对话中补充即可。
  信息充足后，系统会自动运行完整工作流输出方案。

多模态:
  支持通过 /file 上传图片 (jpg/png/gif 等)，AI 可以直接理解图片内容。
                """)
                continue
            elif cmd == "/file":
                if len(cmd_parts) < 2:
                    _color_print("用法: /file <文件路径>", "yellow")
                    continue
                current_file = cmd_parts[1]
                _color_print(f"\n📎 正在读取附件: {current_file}", "cyan")
                attach = extract_attachment(current_file)
                attachment_text = attach["text"]
                attachment_images = attach["images"]
                if attachment_text:
                    _color_print(f"✅ 文本已加载 ({len(attachment_text)} 字符)", "green")
                if attachment_images:
                    _color_print(f"🖼️  图片已加载 ({len(attachment_images)} 张)", "green")
                if not attachment_text and not attachment_images:
                    _color_print("⚠️  无法提取附件内容（格式不支持或文件不存在）", "yellow")
                    current_file = None
                continue
            elif cmd == "/kb":
                _handle_kb_command(cmd_parts)
                continue
            else:
                _color_print(f"未知命令: {cmd}，输入 /help 查看帮助", "yellow")
                continue

        # 如果有附件但未提取
        if current_file and not attachment_text and not attachment_images:
            attach = extract_attachment(current_file)
            attachment_text = attach["text"]
            attachment_images = attach["images"]
            if not attachment_text and not attachment_images:
                _color_print("⚠️  附件读取失败，请检查文件路径", "yellow")
                current_file = None

        # 运行工作流
        try:
            result = run_workflow(
                user_input=user_input,
                chat_history=chat_history,
                attachment_text=attachment_text,
                attachment_images=attachment_images if attachment_images else None,
                stream=True,
            )

            if result["status"] == "need_info":
                chat_history.append({"role": "user", "content": user_input})
                chat_history.append({"role": "assistant", "content": result["output"]})
            else:
                chat_history = result["chat_history"]

            consecutive_errors = 0

            # 持久化
            save_chat_history(chat_history)

            # 附件只用一次
            attachment_text = None
            attachment_images = []
            current_file = None

        except Exception as e:
            consecutive_errors += 1
            _color_print(f"\n❌ 执行失败: {e}", "red")
            _color_print("请检查网络连接和 API Key 配置。", "yellow")
            if consecutive_errors >= MAX_CONSECUTIVE_ERRORS:
                _color_print(f"⛔ 连续 {consecutive_errors} 次错误，触发熔断保护，程序退出。", "red")
                save_chat_history(chat_history)
                break

# ============================================================
# 知识库命令处理
# ============================================================
def _handle_kb_command(cmd_parts: list[str]):
    """处理 /kb 子命令"""
    if len(cmd_parts) < 2:
        _color_print("用法: /kb list|add|remove|search [...]", "yellow")
        _color_print("  /kb list          列出知识库所有文件", "cyan")
        _color_print("  /kb add <路径>     添加文件到知识库", "cyan")
        _color_print("  /kb remove <文件名> 从知识库移除文件", "cyan")
        _color_print("  /kb search <关键词> 搜索知识库内容", "cyan")
        return

    sub_parts = cmd_parts[1].split(maxsplit=1)
    sub_cmd = sub_parts[0].lower()

    if sub_cmd == "list":
        if not KNOWLEDGE_BASE_DIR.exists():
            _color_print("知识库为空，使用 /kb add <路径> 添加文件", "yellow")
            return
        files = [f for f in sorted(KNOWLEDGE_BASE_DIR.iterdir()) if f.is_file()]
        if not files:
            _color_print("知识库为空，使用 /kb add <路径> 添加文件", "yellow")
            return
        _color_print(f"\n📚 知识库 ({KNOWLEDGE_BASE_DIR}):", "cyan")
        for f in files:
            size_kb = f.stat().st_size / 1024
            print(f"  📄 {f.name} ({size_kb:.1f} KB)")
        print(f"  共 {len(files)} 个文件")

    elif sub_cmd == "add":
        if len(sub_parts) < 2:
            _color_print("用法: /kb add <文件路径>", "yellow")
            return
        src_path = Path(sub_parts[1])
        if not src_path.exists():
            _color_print(f"文件不存在: {src_path}", "red")
            return
        import shutil
        dest = KNOWLEDGE_BASE_DIR / src_path.name
        shutil.copy2(src_path, dest)
        clear_kb_cache()
        _color_print(f"✅ 已添加到知识库: {src_path.name}", "green")

    elif sub_cmd == "remove":
        if len(sub_parts) < 2:
            _color_print("用法: /kb remove <文件名>", "yellow")
            return
        target = (KNOWLEDGE_BASE_DIR / sub_parts[1]).resolve()
        if not str(target).startswith(str(KNOWLEDGE_BASE_DIR.resolve())):
            _color_print("❌ 不允许访问知识库以外的文件", "red")
            return
        if not target.exists():
            _color_print(f"知识库中不存在: {sub_parts[1]}", "red")
            return
        target.unlink()
        clear_kb_cache()
        _color_print(f"✅ 已从知识库移除: {sub_parts[1]}", "green")

    elif sub_cmd == "search":
        if len(sub_parts) < 2:
            _color_print("用法: /kb search <关键词>", "yellow")
            return
        result = _search_knowledge_base(sub_parts[1])
        if result:
            _color_print(f"\n🔍 匹配结果:", "cyan")
            print(result[:3000])
        else:
            _color_print("未找到匹配内容", "yellow")

    else:
        _color_print(f"未知子命令: {sub_cmd}，可用: list / add / remove / search", "yellow")


if __name__ == "__main__":
    main()
