"""
核心工作流引擎：实现「边界探索 → 架构师 → 红队刺客 → 终审决断」四节点闭环。
支持多模态输入、知识库检索、对话历史持久化。
"""
import json
import math
import os
import logging
from datetime import datetime
from pathlib import Path
from typing import Optional

from config import (
    NODE_CONFIG, OUTPUT_DIR, SAVE_OUTPUT,
    IMAGE_EXTENSIONS, CHAT_HISTORY_FILE,
    KB_CHUNK_SIZE, KB_MIN_MATCH_SCORE, KB_MAX_CHUNKS,
    KNOWLEDGE_BASE_DIR, PROFILE_DIR, PROFILE_MAX_CHARS,
)
from llm_client import call_llm, check_status
from kb_summary import get_kb_context

logger = logging.getLogger("workflow")


def _msg_content(msg: dict) -> str:
    """安全提取消息文本内容，兼容 Gradio 6 格式和纯文本。"""
    content = msg.get("content", "") if isinstance(msg, dict) else ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return " ".join(b.get("text", "") for b in content if isinstance(b, dict))
    return str(content) if content else ""


def _load_prompt(node_id: str) -> str:
    """加载节点的系统提示词文件（多编码容错）"""
    prompt_file = NODE_CONFIG[node_id]["system_prompt_file"]
    for enc in ("utf-8", "gbk"):
        try:
            with open(prompt_file, "r", encoding=enc) as f:
                return f.read()
        except (UnicodeDecodeError, UnicodeError):
            continue
    # 最后的兜底
    with open(prompt_file, "r", encoding="utf-8", errors="replace") as f:
        return f.read()


def _color_print(text: str, color: str = ""):
    """带颜色的终端打印"""
    colors = {
        "cyan": "\033[96m",
        "yellow": "\033[93m",
        "red": "\033[91m",
        "green": "\033[92m",
        "blue": "\033[94m",
        "magenta": "\033[95m",
        "reset": "\033[0m",
        "bold": "\033[1m",
    }
    prefix = colors.get(color, "")
    suffix = colors["reset"] if color else ""
    print(f"{prefix}{text}{suffix}")


# ============================================================
# 个人画像（始终在线上下文）
# ============================================================
def _load_profile() -> str:
    """加载 profile/ 目录下所有文件，拼接为始终在线的上下文字符串"""
    if not PROFILE_DIR.exists():
        return ""
    parts = []
    total = 0
    for fpath in sorted(PROFILE_DIR.iterdir()):
        if not fpath.is_file():
            continue
        if fpath.suffix.lower() not in {".md", ".txt"}:
            continue
        if fpath.stat().st_size > 1024 * 1024:  # 跳过 > 1MB
            logger.warning(f"画像文件过大 ({fpath.stat().st_size} bytes)，跳过: {fpath.name}")
            continue
        try:
            content = fpath.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            try:
                content = fpath.read_text(encoding="gbk")
            except Exception:
                logger.debug(f"画像文件编码错误: {fpath}")
                continue
        except Exception:
            logger.debug(f"跳过画像文件: {fpath}")
            continue
        parts.append(f"--- {fpath.name} ---\n{content}")
        total += len(content)
        if total >= PROFILE_MAX_CHARS:
            break
    return "\n\n".join(parts) if parts else ""


# ============================================================
# 知识库检索
# ============================================================
_kb_index_cache = None       # 内存缓存
_kb_index_cache_mtime = 0.0  # 缓存时的目录 mtime，用于自动失效


def _split_chunks(text: str, size: int = KB_CHUNK_SIZE) -> list[str]:
    """将文本按段落/固定大小拆分为块"""
    chunks = []
    paragraphs = text.split("\n")
    current = ""
    for para in paragraphs:
        if len(current) + len(para) < size:
            current += para + "\n"
        else:
            if current.strip():
                chunks.append(current.strip())
            current = para + "\n"
            # 超长段落进一步切割
            while len(current) >= size:
                chunks.append(current[:size].strip())
                current = current[size:]
    if current.strip():
        chunks.append(current.strip())
    return chunks


def _index_knowledge_base() -> list[dict]:
    """索引知识库目录下所有可读文件，返回 [{path, chunk}] 列表。目录有变更时自动重建。"""
    global _kb_index_cache, _kb_index_cache_mtime

    # 检查目录是否变更（基于 mtime）
    if _kb_index_cache is not None and KNOWLEDGE_BASE_DIR.exists():
        dir_mtime = KNOWLEDGE_BASE_DIR.stat().st_mtime
        if dir_mtime <= _kb_index_cache_mtime:
            return _kb_index_cache

    index = []
    if not KNOWLEDGE_BASE_DIR.exists():
        _kb_index_cache = index
        _kb_index_cache_mtime = 0.0
        return index

    for fpath in KNOWLEDGE_BASE_DIR.iterdir():
        if fpath.is_file() and fpath.suffix.lower() in {
            ".txt", ".md", ".pdf", ".csv", ".json", ".xlsx", ".xls", ".docx",
            ".py", ".yaml", ".yml", ".xml", ".html", ".htm", ".pptx", ".ppt",
            ".log", ".cfg", ".ini",
        }:
            try:
                result = extract_attachment(str(fpath))
                if result["text"]:
                    text = result["text"][:200_000]  # 单文件 200K 字符上限，防 OOM
                    for chunk in _split_chunks(text):
                        index.append({"path": str(fpath.name), "chunk": chunk})
                else:
                    logger.debug(f"知识库文件无文本内容，跳过: {fpath.name}")
            except Exception as e:
                logger.debug(f"跳过知识库文件 ({fpath.name}): {e}")

    _kb_index_cache = index
    _kb_index_cache_mtime = KNOWLEDGE_BASE_DIR.stat().st_mtime if KNOWLEDGE_BASE_DIR.exists() else 0.0
    return index


def _search_knowledge_base(query: str) -> str:
    """TF-IDF 语义检索知识库，返回拼接后的上下文字符串"""
    index = _index_knowledge_base()
    if not index:
        return ""

    # 提取查询词（英文单词 + 中文2-4字滑动窗口）
    query_terms = [t.lower() for t in query.split() if len(t) > 1]
    clean = "".join(ch for ch in query if ch.isalpha())
    for size in [2, 3, 4]:
        for i in range(len(clean) - size + 1):
            query_terms.append(clean[i:i + size].lower())
    if not query_terms:
        return ""

    # TF-IDF 计算
    total_docs = len(index)
    doc_texts = [entry["chunk"].lower() for entry in index]

    # 预计算每个 term 的 DF（出现在多少个文档中）
    df = {}
    for term in set(query_terms):
        df[term] = sum(1 for doc in doc_texts if term in doc)

    # 计算每个文档的 TF-IDF 总分
    scores = []
    for i, doc in enumerate(doc_texts):
        score = 0.0
        doc_len = max(len(doc.split()), 1)
        for term in set(query_terms):
            if term in doc:
                tf = doc.count(term) / doc_len
                idf = math.log((total_docs + 1) / (df.get(term, 0) + 1)) + 1
                score += tf * idf
        if score > 0.05:  # 最小分数阈值
            scores.append((score, index[i]))

    scores.sort(key=lambda x: x[0], reverse=True)

    if not scores:
        return ""

    top = scores[:KB_MAX_CHUNKS]
    lines = [f"[{entry['path']}]:\n{entry['chunk']}" for _, entry in top]
    return "\n\n---\n".join(lines)


def clear_kb_cache():
    """清除知识库索引缓存（添加/删除文件后调用）"""
    global _kb_index_cache
    _kb_index_cache = None


# ============================================================
# 对话历史持久化
# ============================================================
def save_chat_history(history: list[dict]):
    """保存对话历史到文件（原子写入）。"""
    try:
        to_save = history[-50:]
        tmp = CHAT_HISTORY_FILE.with_suffix(".json.tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(to_save, f, ensure_ascii=False, indent=2)
        os.replace(tmp, CHAT_HISTORY_FILE)
    except Exception as e:
        logger.warning(f"保存对话历史失败: {e}")


def load_chat_history() -> list[dict]:
    """从文件加载对话历史"""
    if not CHAT_HISTORY_FILE.exists():
        return []
    try:
        with open(CHAT_HISTORY_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, list):
            return data
    except Exception as e:
        logger.warning(f"加载对话历史失败: {e}")
    return []


def run_workflow(
    user_input: str,
    chat_history: list[dict],
    attachment_text: Optional[str] = None,
    attachment_images: Optional[list[str]] = None,
    stream: bool = True,
) -> dict:
    """
    执行完整工作流。

    Args:
        user_input: 用户当前输入
        chat_history: 对话历史（旧到新）
        attachment_text: 附件提取的文本内容（如有）
        attachment_images: 附件图片路径列表（多模态，如有）
        stream: 是否流式输出（终审节点）

    Returns:
        {
            "status": "need_info" | "complete",
            "output": str,
            "boundary_result": str,
            "chat_history": list[dict],
        }
    """
    # 加载知识库摘要（始终在线上下文）
    kb_summary = get_kb_context()

    # 构建上下文消息
    boundary_msg = _build_boundary_message(user_input, attachment_text, kb_summary, chat_history)

    # ============================================================
    # 节点 1: 自适应边界探索官
    # ============================================================
    _color_print("\n🔍 [边界探索官] 正在分析你的需求...", "cyan")
    cfg = NODE_CONFIG["boundary_explorer"]
    system_prompt = _load_prompt("boundary_explorer")

    try:
        boundary_result = call_llm(
            provider=cfg["provider"],
            model=cfg["model"],
            system_prompt=system_prompt,
            user_message=boundary_msg,
            temperature=cfg["temperature"],
            max_tokens=cfg["max_tokens"],
            stream=False,
            images=attachment_images,
        )
    except Exception as e:
        logger.error(f"边界探索官调用失败: {e}")
        _color_print(f"\n❌ 边界探索官调用失败: {e}", "red")
        raise

    print()
    print(boundary_result)

    # 检查是否需要追问
    if not check_status(boundary_result):
        _color_print("\n🟡 信息不足，请补充后继续对话。", "yellow")
        return {
            "status": "need_info",
            "output": boundary_result,
            "boundary_result": boundary_result,
            "chat_history": chat_history,
        }

    # ============================================================
    # 节点 2: 第一性原理架构师
    # ============================================================
    _color_print("\n🏗️  [架构师] 正在构建方案框架...", "blue")
    cfg2 = NODE_CONFIG["system_architect"]
    system_prompt2 = _load_prompt("system_architect")
    architect_msg = _build_architect_message(user_input, boundary_result, attachment_text, kb_summary, chat_history)

    try:
        architect_result = call_llm(
            provider=cfg2["provider"],
            model=cfg2["model"],
            system_prompt=system_prompt2,
            user_message=architect_msg,
            temperature=cfg2["temperature"],
            max_tokens=cfg2["max_tokens"],
            stream=False,
        )
    except Exception as e:
        logger.error(f"架构师调用失败: {e}")
        _color_print(f"\n❌ 架构师调用失败: {e}", "red")
        raise

    print()
    print(architect_result)

    # ============================================================
    # 节点 3: 红队压力测试刺客
    # ============================================================
    _color_print("\n🗡️  [红队刺客] 正在无情审查...", "red")
    cfg3 = NODE_CONFIG["red_team_critic"]
    system_prompt3 = _load_prompt("red_team_critic")
    critic_msg = f"方案初稿：\n{architect_result}"

    try:
        critic_result = call_llm(
            provider=cfg3["provider"],
            model=cfg3["model"],
            system_prompt=system_prompt3,
            user_message=critic_msg,
            temperature=cfg3["temperature"],
            max_tokens=cfg3["max_tokens"],
            stream=False,
        )
    except Exception as e:
        logger.error(f"红队刺客调用失败: {e}")
        _color_print(f"\n❌ 红队刺客调用失败: {e}", "red")
        raise

    print()
    print(critic_result)

    # ============================================================
    # 节点 4: 终审决断综合体
    # ============================================================
    _color_print("\n🏆 [终审决断] DeepSeek V4 正在一锤定音...\n", "magenta")
    cfg4 = NODE_CONFIG["final_decision"]
    system_prompt4 = _load_prompt("final_decision")
    judge_msg = f"方案初稿：\n{architect_result}\n\n红队测试：\n{critic_result}"

    try:
        final_result = call_llm(
            provider=cfg4["provider"],
            model=cfg4["model"],
            system_prompt=system_prompt4,
            user_message=judge_msg,
            temperature=cfg4["temperature"],
            max_tokens=cfg4["max_tokens"],
            stream=stream,
        )
    except Exception as e:
        logger.error(f"终审决断调用失败: {e}")
        _color_print(f"\n❌ 终审决断调用失败: {e}", "red")
        raise

    print()

    # 保存输出
    if SAVE_OUTPUT:
        _save_output(user_input, final_result)

    _color_print("✅ 方案生成完毕！", "green")

    # 更新对话历史
    new_history = chat_history.copy()
    new_history.append({"role": "user", "content": user_input})
    new_history.append({"role": "assistant", "content": final_result})

    return {
        "status": "complete",
        "output": final_result,
        "boundary_result": boundary_result,
        "architect_result": architect_result,
        "critic_result": critic_result,
        "chat_history": new_history,
    }


def _build_boundary_message(user_input: str, attachment_text: Optional[str], kb_summary: str = "",
                            chat_history: Optional[list[dict]] = None) -> str:
    """构建边界探索官的用户消息，注入知识库摘要、个人画像和对话历史"""
    msg = ""
    profile = _load_profile()
    if profile:
        msg += f"--- 用户个人画像（始终在线上下文）---\n{profile}\n\n"
    if kb_summary:
        msg += f"--- 知识库摘要（AI 预总结，制定方案时必须参考）---\n{kb_summary}\n\n"
    if chat_history:
        msg += "--- 最近对话 ---\n"
        for h in chat_history[-8:]:
            role = "用户" if h.get("role") == "user" else "AI"
            msg += f"[{role}]: {_msg_content(h)[:800]}\n"
        msg += "\n"
    msg += f"用户的当前诉求：{user_input}"
    if attachment_text:
        msg += f"\n\n--- 附件内容 ---\n{attachment_text[:8000]}"
    return msg


def _build_architect_message(user_input: str, boundary_result: str, attachment_text: Optional[str],
                              kb_summary: str = "", chat_history: Optional[list[dict]] = None) -> str:
    """构建架构师的用户消息，注入对话历史"""
    msg = f"边界与推演参考：\n{boundary_result}\n\n当前诉求：{user_input}"
    if kb_summary:
        msg += f"\n\n--- 知识库摘要 ---\n{kb_summary}"
    if chat_history:
        msg += "\n--- 最近对话 ---\n"
        for h in chat_history[-8:]:
            role = "用户" if h.get("role") == "user" else "AI"
            msg += f"[{role}]: {_msg_content(h)[:800]}\n"
    if attachment_text:
        msg += f"\n\n--- 附件内容 ---\n{attachment_text[:8000]}"
    return msg


def _save_output(user_input: str, output: str):
    """保存输出到文件（原子写入）。"""
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    filename = OUTPUT_DIR / f"result_{timestamp}.md"
    tmp = OUTPUT_DIR / f"result_{timestamp}.md.tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(f"# 方案生成结果\n\n")
            f.write(f"**生成时间**: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n\n")
            f.write(f"**用户诉求**: {user_input[:200]}\n\n")
            f.write("---\n\n")
            f.write(output)
        os.replace(tmp, filename)
        _color_print(f"\n📄 结果已保存: {filename}", "cyan")
    except Exception as e:
        logger.warning(f"保存输出失败: {e}")
        try:
            if tmp.exists():
                tmp.unlink()
        except Exception:
            pass


def extract_attachment(file_path: str) -> dict:
    """
    提取附件内容。支持 PDF、TXT、CSV、XLSX、图片。

    Returns:
        {"text": str|None, "images": list[str]}
    """
    path = Path(file_path)
    if not path.exists():
        return {"text": None, "images": []}

    ext = path.suffix.lower()

    # 图片文件 → 返回路径用于多模态
    if ext in IMAGE_EXTENSIONS:
        return {"text": None, "images": [str(path)]}

    # 文本文件
    try:
        if ext == ".pdf":
            text = _extract_pdf(path)
            return {"text": text, "images": []}
        elif ext in (".txt", ".md", ".py", ".json", ".yaml", ".yml", ".xml", ".csv", ".log", ".cfg", ".ini"):
            with open(path, "r", encoding="utf-8", errors="replace") as f:
                return {"text": f.read(), "images": []}
        elif ext in (".xlsx", ".xls"):
            return {"text": _extract_xlsx(path), "images": []}
        elif ext == ".docx":
            return {"text": _extract_docx(path), "images": []}
        elif ext in (".pptx", ".ppt"):
            return {"text": _extract_pptx(path), "images": []}
        elif ext in (".html", ".htm"):
            with open(path, "r", encoding="utf-8", errors="replace") as f:
                return {"text": f.read(), "images": []}
        else:
            return {"text": None, "images": []}
    except Exception as e:
        logger.warning(f"附件提取失败 ({path}): {e}")
        return {"text": None, "images": []}


def _extract_pdf(path: Path) -> Optional[str]:
    """提取 PDF 文本"""
    try:
        import pdfplumber
        texts = []
        with pdfplumber.open(path) as pdf:
            for page in pdf.pages:
                t = page.extract_text()
                if t:
                    texts.append(t)
        return "\n".join(texts)
    except ImportError:
        logger.warning("pdfplumber 未安装，无法提取 PDF")
        return None


def _extract_xlsx(path: Path) -> Optional[str]:
    """提取 Excel 文本"""
    try:
        import openpyxl
        wb = openpyxl.load_workbook(path, data_only=True)
        texts = []
        for name in wb.sheetnames:
            ws = wb[name]
            texts.append(f"--- Sheet: {name} ---")
            for row in ws.iter_rows(values_only=True):
                row_text = " | ".join(str(c) if c is not None else "" for c in row)
                texts.append(row_text)
        return "\n".join(texts)
    except ImportError:
        logger.warning("openpyxl 未安装，无法提取 Excel")
        return None


def _extract_docx(path: Path) -> Optional[str]:
    """提取 Word (.docx) 文本"""
    try:
        import docx
        doc = docx.Document(str(path))
        paragraphs = [p.text for p in doc.paragraphs if p.text.strip()]
        return "\n".join(paragraphs)
    except ImportError:
        logger.warning("python-docx 未安装，无法提取 Word 文档")
        return None


def _extract_pptx(path: Path) -> Optional[str]:
    """提取 PowerPoint (.pptx) 文本"""
    try:
        import pptx
        prs = pptx.Presentation(str(path))
        texts = []
        for i, slide in enumerate(prs.slides, 1):
            slide_texts = []
            for shape in slide.shapes:
                if shape.has_text_frame:
                    for para in shape.text_frame.paragraphs:
                        t = para.text.strip()
                        if t:
                            slide_texts.append(t)
            if slide_texts:
                texts.append(f"--- Slide {i} ---\n" + "\n".join(slide_texts))
        return "\n\n".join(texts)
    except ImportError:
        logger.warning("python-pptx 未安装，无法提取 PowerPoint")
        return None
