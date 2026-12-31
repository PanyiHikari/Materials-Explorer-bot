import glob
import json
import os
import re
import threading
from typing import Dict, List, Optional, Tuple

from nonebot.log import logger

_PLUGIN_DIR = os.path.dirname(__file__)
_PRIMARY_FILENAME = "alias_dict.json"
_GLOB_PATTERN = "alias_dict*.json"

_LOCK = threading.RLock()
_cache: Optional[Dict[str, List[str]]] = None
_cache_fingerprint: Optional[tuple] = None


# ---------------- 文件发现与加载 ----------------

def _dict_files() -> List[str]:
    """返回所有别名 JSON 文件的绝对路径，按文件名排序"""
    pattern = os.path.join(_PLUGIN_DIR, _GLOB_PATTERN)
    return sorted(glob.glob(pattern))


def _primary_path() -> str:
    """主字典路径（/mp dict 写入目标）"""
    return os.path.join(_PLUGIN_DIR, _PRIMARY_FILENAME)


def _load_one(path: str) -> Dict[str, List[str]]:
    """读取单个字典文件，格式非法时返回空字典"""
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception as e:
        logger.opt(exception=e).warning("读取别名字典失败: {}", path)
        return {}

    if not isinstance(data, dict):
        logger.warning("别名字典格式异常（顶层应为对象）: {}", path)
        return {}

    result: Dict[str, List[str]] = {}
    for k, v in data.items():
        if not isinstance(k, str):
            logger.warning("别名字典键非字符串，已跳过: {} -> {}", k, path)
            continue
        if isinstance(v, str):
            ids = [v]
        elif isinstance(v, list):
            ids = [str(x) for x in v]
        else:
            logger.warning("别名字典项 {} 值类型异常，已跳过: {}", k, path)
            continue
        result[k] = ids
    return result


def _merge_all(files: List[str]) -> Dict[str, List[str]]:
    """
    合并所有文件。同名别名取 ID 的并集（去重，保留首次出现顺序）。
    若想改为"后加载覆盖前加载"，把 union 逻辑改为 merged[alias] = list(ids) 即可。
    """
    merged: Dict[str, List[str]] = {}
    for path in files:
        data = _load_one(path)
        for alias, ids in data.items():
            if alias in merged:
                existing = merged[alias]
                for mid in ids:
                    if mid not in existing:
                        existing.append(mid)
            else:
                merged[alias] = list(ids)
    return merged


def _fingerprint(files: List[str]) -> tuple:
    """生成文件集合 + mtime 的指纹，用于检测变更"""
    items = []
    for p in files:
        try:
            items.append((p, os.path.getmtime(p)))
        except OSError:
            items.append((p, 0.0))
    return tuple(items)


def _get_cache() -> Dict[str, List[str]]:
    """获取合并后的缓存；文件集合或任一文件 mtime 变化时重新加载"""
    global _cache, _cache_fingerprint
    with _LOCK:
        files = _dict_files()
        fp = _fingerprint(files)
        if _cache is None or fp != _cache_fingerprint:
            _cache = _merge_all(files)
            _cache_fingerprint = fp
            logger.info(
                "别名字典已加载：{} 个文件，{} 个别名",
                len(files), len(_cache),
            )
        return _cache


def _force_reload():
    global _cache, _cache_fingerprint
    with _LOCK:
        _cache = None
        _cache_fingerprint = None


# ---------------- 典型结构（"#" 前缀） ----------------
# 约定：典型结构的别名以 "#" 开头，例如 "#金红石"、"#ReO3"。
# 用户可能写 "#金红石"、"金红石型结构"、"金红石结构"、"金红石"，
# 这些写法都应解析到同一批 mp ID。

_TYPICAL_PREFIX_CHARS = "#＃"
_TYPICAL_SUFFIXES = ("型结构", "型晶体", "结构", "型")


def _strip_typical_prefix(name: str) -> str:
    """去掉名称开头的一个或多个 '#' / '＃'。"""
    s = (name or "").strip()
    while s and s[0] in _TYPICAL_PREFIX_CHARS:
        s = s[1:].strip()
    return s


def normalize_structure_name(name: str) -> str:
    """
    把典型结构的各种写法归一化为可比较的名称（小写）。

    例：
        '#金红石'、'金红石型结构'、'金红石结构' -> '金红石'
        '#CaF2'、'CaF2型结构'                  -> 'caf2'
    """
    s = _strip_typical_prefix(name)
    for suffix in _TYPICAL_SUFFIXES:
        if s.endswith(suffix) and len(s) > len(suffix):
            s = s[: -len(suffix)].strip()
            break
    return s.lower()


def is_typical_alias(alias: str) -> bool:
    """判断一个别名字典键是否以 '#' 开头（典型结构）。"""
    return (alias or "").strip().startswith(("#", "＃"))


def all_typical_aliases() -> List[str]:
    """返回所有典型结构别名（'#' 前缀键），按字典加载顺序。"""
    with _LOCK:
        return [k for k in _get_cache().keys() if is_typical_alias(k)]


def lookup_typical(name: str) -> List[str]:
    """
    查询典型结构别名对应的 mp ID。

    支持：
      - '#金红石' / '金红石型结构' / '金红石结构' / '金红石'
      - '#CaF2' / 'CaF2型结构'
      - '#ReO3' / 'ReO3型结构'

    匹配顺序：先匹配 '#' 前缀的典型结构键，再回退到普通别名
    （这样 "萤石型结构" 也能命中旧字典里的 "萤石"）。
    """
    key = normalize_structure_name(name)
    if not key:
        return []

    with _LOCK:
        data = _get_cache()

        # 1) 典型结构键优先
        for alias, ids in data.items():
            if is_typical_alias(alias) and normalize_structure_name(alias) == key:
                return list(ids)

        # 2) 普通别名回退
        for alias, ids in data.items():
            if not is_typical_alias(alias) and normalize_structure_name(alias) == key:
                return list(ids)

    return []


def looks_like_typical_query(query: str) -> bool:
    """
    判断搜索词是否在请求“典型结构”。

    满足任一条件即视为典型结构查询：
      - 以 '#' / '＃' 开头；
      - 以“型结构”“型晶体”“结构”“型”结尾。
    """
    s = (query or "").strip()
    if not s:
        return False
    if s.startswith(("#", "＃")):
        return True

    # 去掉 '#' 后再判断后缀（防止 '#' 前缀 + '型结构' 同时出现时漏判）
    base = _strip_typical_prefix(s)
    return any(
        base.endswith(suffix) and len(base) > len(suffix)
        for suffix in _TYPICAL_SUFFIXES
    )


def find_typical_mentions(text: str) -> List[Tuple[str, List[str]]]:
    """
    从一段文本中找出提到的典型结构，返回 [(别名, [mp ID...]) ...]。

    用于给 AI 注入“本条消息涉及哪些典型结构”的提示。支持：
      - '#金刚石'、'#CaF2'
      - '萤石型结构'、'金刚石结构'
      - 文本中直接出现的已知典型结构名（如“类似石墨”）
    """
    if not text:
        return []

    text_lower = text.lower()
    found: List[Tuple[str, List[str]]] = []
    seen_id_sets = set()

    def _add(alias: str, mids: List[str]) -> None:
        if not mids:
            return
        key = tuple(mids)
        if key in seen_id_sets:
            return
        seen_id_sets.add(key)
        found.append((alias, list(mids)))

    def _contains(haystack: str, needle: str) -> bool:
        """中文直接子串匹配；英文/数字按词边界匹配，避免 'ice' 命中 'notice'。"""
        if not needle:
            return False
        if needle.isascii():
            pattern = r"(?<![a-z0-9])" + re.escape(needle) + r"(?![a-z0-9])"
            return re.search(pattern, haystack) is not None
        return needle in haystack

    # 1) 显式写 '#' 的形式
    for match in re.finditer(r"[#＃]\s*([A-Za-z0-9\u4e00-\u9fff_\-\.]+)", text):
        candidate = match.group(1)
        _add("#" + candidate, lookup_typical(candidate))

    # 2) "XX型结构" / "XX结构" 形式
    for match in re.finditer(
        r"([A-Za-z0-9\u4e00-\u9fff_\-\.]{1,20}?)(?:型结构|型晶体|结构)",
        text,
    ):
        candidate = match.group(1)
        _add(candidate, lookup_typical(candidate))

    # 3) 文本中直接出现的已知典型结构名称（如“和石墨相比”）
    with _LOCK:
        aliases = list(_get_cache().items())
    for alias, ids in aliases:
        base = normalize_structure_name(alias)
        # 单字别名（如“冰”）只在显式写法中匹配，避免误报
        if len(base) < 2:
            continue
        if _contains(text_lower, base):
            _add(alias, ids)

    return found


def typical_structure_catalog() -> List[str]:
    """返回用于 AI 提示的典型结构目录，如 ['#金红石 -> mp-2657', ...]。"""
    items: List[str] = []
    for alias in all_typical_aliases():
        mids = lookup_typical(alias)
        if mids:
            items.append(f"{alias} -> {', '.join(mids)}")
    return items


# ---------------- 对外接口 ----------------

def lookup(alias: str) -> List[str]:
    """查询别名对应的所有 mp ID（大小写不敏感）"""
    if not alias:
        return []
    with _LOCK:
        data = _get_cache()
        if alias in data:
            return list(data[alias])
        alias_lower = alias.lower()
        for k, v in data.items():
            if k.lower() == alias_lower:
                return list(v)
    return []


def add(alias: str, material_id: str) -> bool:
    """添加别名 -> mp ID，写入主文件 alias_dict.json（不存在时创建）"""
    alias = alias.strip()
    material_id = material_id.strip()
    if not alias or not material_id:
        return False

    with _LOCK:
        path = _primary_path()

        # 读取主文件现有内容
        current: Dict[str, List[str]] = {}
        if os.path.exists(path):
            try:
                with open(path, "r", encoding="utf-8") as f:
                    raw = json.load(f)
                if isinstance(raw, dict):
                    for k, v in raw.items():
                        if isinstance(v, str):
                            current[k] = [v]
                        elif isinstance(v, list):
                            current[k] = [str(x) for x in v]
            except Exception as e:
                logger.opt(exception=e).warning("读取主别名字典失败: {}", path)

        # 追加
        ids = current.setdefault(alias, [])
        if material_id in ids:
            # 已存在，无需写盘，但视为成功
            _force_reload()
            return True

        ids.append(material_id)

        try:
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(current, f, ensure_ascii=False, indent=2, sort_keys=True)
            os.replace(tmp, path)
        except Exception as e:
            logger.opt(exception=e).error("写入主别名字典失败: {}", path)
            return False

        _force_reload()
        return True


def get_aliases_for_id(material_id: str) -> List[str]:
    """反向查询：返回所有映射到该 mp ID 的别名"""
    with _LOCK:
        data = _get_cache()
        return [alias for alias, mids in data.items() if material_id in mids]


def all_aliases() -> List[str]:
    """返回合并后的所有别名（供 AI 提示注入使用）"""
    with _LOCK:
        return list(_get_cache().keys())


def stats() -> dict:
    """返回字典的加载统计信息（用于 /mp dict stat）"""
    with _LOCK:
        files = _dict_files()
        data = _get_cache()
        return {
            "files": files,
            "primary": _primary_path(),
            "alias_count": len(data),
            "id_count": len({mid for ids in data.values() for mid in ids}),
        }


def reload():
    """强制重新加载（通常无需手动调用）"""
    _force_reload()
