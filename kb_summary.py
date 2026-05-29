"""
知识库深度摘要引擎。
调用 kb_ingestor 三阶段深度解析 Pipeline → 读取 knowledge_base/output/ 下的摘要 → 拼接为上下文。
每次对话自动注入全部深度摘要，省去逐次检索。
"""
import json
import hashlib
import logging
from pathlib import Path
from datetime import datetime

from config import KNOWLEDGE_BASE_DIR, ROOT_DIR

logger = logging.getLogger("kb_summary")

KB_DEEP_OUTPUT_DIR = KNOWLEDGE_BASE_DIR / "output"  # kb_ingestor 输出目录
KB_META_FILE = ROOT_DIR / ".kb_meta.json"

KB_SUMMARY_VERSION = 4     # 摘要格式版本：升级后触发自动重生成
PER_FILE_MAX_CHARS = 8000  # 单文件最大提取字符


def _file_hash(filepath: Path) -> str:
    """流式 MD5 哈希，避免大文件撑爆内存。"""
    md5 = hashlib.md5()
    with open(filepath, "rb") as f:
        while chunk := f.read(8192):
            md5.update(chunk)
    return md5.hexdigest()


def _current_state() -> dict[str, str]:
    """扫描 KB 目录，返回 {文件名: MD5}"""
    state = {}
    if KNOWLEDGE_BASE_DIR.exists():
        for f in sorted(KNOWLEDGE_BASE_DIR.iterdir()):
            if f.is_file() and not f.name.startswith("."):
                try:
                    state[f.name] = _file_hash(f)
                except Exception:
                    logger.debug(f"无法哈希: {f}")
    return state


def _saved_state() -> dict[str, str]:
    if KB_META_FILE.exists():
        for enc in ("utf-8", "gbk"):
            try:
                return json.loads(KB_META_FILE.read_text(encoding=enc))
            except (UnicodeDecodeError, UnicodeError):
                continue
            except Exception:
                return {}
    return {}


def _save_state(state: dict[str, str]):
    state["__version__"] = KB_SUMMARY_VERSION
    try:
        KB_META_FILE.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception as e:
        logger.warning(f"保存 KB 元数据失败: {e}")


def check_kb_changed() -> bool:
    """检查知识库自上次摘要后是否有变化（含代码版本检测）"""
    current = _current_state()
    saved = _saved_state()
    if saved.pop("__version__", 0) < KB_SUMMARY_VERSION:
        return True
    if not saved and not current:
        return False
    if set(current.keys()) != set(saved.keys()):
        return True
    return any(current[k] != saved.get(k) for k in current)


def load_summary() -> str:
    """
    加载 kb_ingestor 深度解析生成的摘要文件，拼接为一个上下文字符串。
    """
    if not KB_DEEP_OUTPUT_DIR.exists():
        return ""

    parts = []
    for fpath in sorted(KB_DEEP_OUTPUT_DIR.iterdir()):
        if fpath.is_file() and fpath.suffix == ".md" and not fpath.name.startswith("."):
            try:
                content = fpath.read_text(encoding="utf-8")
                parts.append(content)
            except Exception:
                logger.debug(f"加载深度摘要失败: {fpath}")

    if not parts:
        return ""

    return "\n\n---\n\n".join(parts)


def generate_summary(progress_callback=None) -> str:
    """
    调用 kb_ingestor 三阶段深度解析 Pipeline，生成每个文件的专属深度摘要。
    返回拼接后的全部摘要文本。
    """
    # 懒加载避免循环导入 (kb_summary → kb_ingestor → workflow_engine → kb_summary)
    from kb_ingestor import ingest_all, OUTPUT_DIR as INGEST_OUTPUT_DIR

    # 清理旧的 kb_summaries 目录（已迁移到深度解析）
    old_summaries_dir = ROOT_DIR / "kb_summaries"
    if old_summaries_dir.exists():
        import shutil
        try:
            shutil.rmtree(old_summaries_dir)
        except Exception:
            pass

    # 清理旧版合并摘要文件
    old_summary = ROOT_DIR / "kb_summary.md"
    if old_summary.exists():
        try:
            old_summary.unlink()
        except Exception:
            pass

    # 调用 kb_ingestor 深度解析（内部处理所有文件）
    ingest_all(progress_callback=progress_callback)

    # 读取深度解析输出
    if not INGEST_OUTPUT_DIR.exists():
        return "知识库深度解析完成但输出目录为空。请将文件放入 knowledge_base/ 目录后执行更新。"

    all_summaries = []
    for fpath in sorted(INGEST_OUTPUT_DIR.iterdir()):
        if fpath.is_file() and fpath.suffix == ".md" and not fpath.name.startswith("."):
            try:
                content = fpath.read_text(encoding="utf-8")
                all_summaries.append(content)
            except Exception as e:
                logger.warning(f"读取深度摘要失败 ({fpath.name}): {e}")

    if not all_summaries:
        summary = "知识库为空。请将文件放入 knowledge_base/ 目录后执行更新。"
        return summary

    # 保存元数据
    _save_state(_current_state())

    final = "\n\n---\n\n".join(all_summaries)
    return final


def get_kb_context() -> str:
    """
    工作流调用入口：加载全部深度解析摘要。
    如果从未生成过，或知识库文件有变更，自动触发重新生成。
    """
    summary = load_summary()
    if not summary or check_kb_changed():
        summary = generate_summary()
    return summary
