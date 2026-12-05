import asyncio
import glob
import json
import os
import threading
from typing import Optional, List, Dict, Any, Tuple

from mp_api.client import MPRester
from pymatgen.core import Structure
from pymatgen.io.cif import CifWriter
from nonebot.log import logger

from .config import config


_PLUGIN_DIR = os.path.dirname(__file__)
_DOWNLOAD_DIR = os.path.join(_PLUGIN_DIR, "Download")
os.makedirs(_DOWNLOAD_DIR, exist_ok=True)

# 防止同一典型结构并发重复下载/写盘
_CIF_WRITE_LOCK = asyncio.Lock()


# ---------------- 本地 CIF 缓存 ----------------

def _local_cif_path(material_id: str) -> str:
    """本地典型结构 CIF 路径：插件目录/Download/<material_id>.cif"""
    return os.path.join(_DOWNLOAD_DIR, f"{material_id}.cif")


def _read_local_cif(material_id: str) -> Optional[str]:
    """读取本地 CIF；文件不存在或为空时返回 None"""
    path = _local_cif_path(material_id)
    try:
        if not os.path.exists(path) or os.path.getsize(path) <= 0:
            return None
        with open(path, "r", encoding="utf-8") as f:
            text = f.read()
        return text if text.strip() else None
    except Exception as e:
        logger.opt(exception=e).warning("读取本地 CIF 失败: {}", path)
        return None


def _write_local_cif(material_id: str, cif_text: str) -> bool:
    """原子写入本地 CIF，避免写入中断留下半个文件"""
    path = _local_cif_path(material_id)
    tmp = path + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(cif_text)
        os.replace(tmp, path)
        logger.info("已缓存典型结构 CIF: {}", path)
        return True
    except Exception as e:
        logger.opt(exception=e).error("写入本地 CIF 失败: {}", path)
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except Exception:
            pass
        return False


# ---------------- alias_dict*.json 读取 ----------------
# 注意：这里不导入 alias_dict.py，避免旧版 alias_dict.py 缺少新函数导致启动失败。

_ALIAS_DICT_GLOB = "alias_dict*.json"
_alias_ids_cache: Optional[List[str]] = None
_alias_ids_fingerprint: Optional[tuple] = None
_alias_ids_lock = threading.Lock()


def _alias_dict_files() -> List[str]:
    """返回所有 alias_dict*.json 文件"""
    pattern = os.path.join(_PLUGIN_DIR, _ALIAS_DICT_GLOB)
    return sorted(glob.glob(pattern))


def _alias_dict_fingerprint(files: List[str]) -> tuple:
    """用文件路径 + mtime 检测 alias_dict*.json 是否变化"""
    items = []
    for path in files:
        try:
            items.append((path, os.path.getmtime(path)))
        except OSError:
            items.append((path, 0.0))
    return tuple(items)


def _all_alias_material_ids() -> List[str]:
    """
    从所有 alias_dict*.json 中提取去重后的 mp ID。

    支持：
      {
        "萤石": ["mp-2741"],
        "#CaF2": "mp-2741",
        "#ReO3": ["mp-190"]
      }
    """
    global _alias_ids_cache, _alias_ids_fingerprint

    with _alias_ids_lock:
        files = _alias_dict_files()
        fingerprint = _alias_dict_fingerprint(files)

        if _alias_ids_cache is None or fingerprint != _alias_ids_fingerprint:
            ids: List[str] = []
            seen = set()

            for path in files:
                try:
                    with open(path, "r", encoding="utf-8") as f:
                        data = json.load(f)
                except Exception as e:
                    logger.opt(exception=e).warning("读取别名字典失败: {}", path)
                    continue

                if not isinstance(data, dict):
                    logger.warning("别名字典顶层应为 JSON 对象: {}", path)
                    continue

                for value in data.values():
                    if isinstance(value, str):
                        candidates = [value]
                    elif isinstance(value, list):
                        candidates = [str(x) for x in value]
                    else:
                        continue

                    for material_id in candidates:
                        material_id = material_id.strip()
                        if material_id and material_id not in seen:
                            seen.add(material_id)
                            ids.append(material_id)

            _alias_ids_cache = ids
            _alias_ids_fingerprint = fingerprint
            logger.info(
                "本地 CIF 缓存目标加载完成：{} 个字典文件，{} 个 mp ID",
                len(files), len(ids),
            )

        return list(_alias_ids_cache)


def _is_alias_material_id(material_id: str) -> bool:
    """判断 material_id 是否出现在 alias_dict*.json 中"""
    if not material_id:
        return False
    return material_id in set(_all_alias_material_ids())


def _structure_from_local_cif(material_id: str) -> Optional[Structure]:
    """如果本地已有该典型结构 CIF，则直接解析结构，避免访问 MP API"""
    cif_text = _read_local_cif(material_id)
    if not cif_text:
        return None
    try:
        return Structure.from_str(cif_text, fmt="cif")
    except Exception as e:
        logger.opt(exception=e).warning("本地 CIF 解析失败: {}", material_id)
        return None


def _local_symmetry_info(structure: Structure) -> Dict[str, Any]:
    """
    用本地结构（spglib）推导空间群/点群/晶系，避免典型结构依赖 MP API。
    失败时返回空字典。
    """
    try:
        from pymatgen.symmetry.analyzer import SpacegroupAnalyzer

        sga = SpacegroupAnalyzer(structure, symprec=0.1)
        return {
            "spacegroup_symbol": sga.get_space_group_symbol(),
            "spacegroup_number": sga.get_space_group_number(),
            "point_group": sga.get_point_group_symbol(),
            "crystal_system": sga.get_crystal_system(),
        }
    except Exception as e:
        logger.opt(exception=e).warning("本地结构对称性分析失败")
        return {}


def _local_material_summary(material_id: str) -> Optional[Dict[str, Any]]:
    """
    用本地 CIF 构造搜索结果摘要（MP API 不可用时的兜底）。
    """
    structure = _structure_from_local_cif(material_id)
    if structure is None:
        return None

    symmetry = _local_symmetry_info(structure)
    return {
        "material_id": material_id,
        "formula": structure.composition.reduced_formula,
        "spacegroup": symmetry.get("spacegroup_symbol", "N/A"),
        "nsites": len(structure),
        "is_experimental": False,
    }


# ---------------- Materials Project API ----------------

def _sync_get_structure(material_id: str) -> Optional[Structure]:
    """同步获取晶体结构；典型结构优先读本地 Download/*.cif"""
    if _is_alias_material_id(material_id):
        structure = _structure_from_local_cif(material_id)
        if structure is not None:
            logger.info("从本地缓存读取结构: {}", material_id)
            return structure

    try:
        with MPRester(config.mp_api_key) as mpr:
            structure = mpr.get_structure_by_material_id(material_id)
            return structure
    except Exception as e:
        logger.error(f"获取结构失败 {material_id}: {e}")
        return None


def _sync_get_cif(material_id: str, symprec: float = 0.1) -> Optional[str]:
    """通过 MP API 获取对称化 CIF 文本（不直接读写本地缓存）"""
    structure = _sync_get_structure(material_id)
    if structure is None:
        return None
    try:
        writer = CifWriter(structure, symprec=symprec)
        return str(writer)
    except Exception as e:
        logger.error(f"CIF 生成失败 {material_id}: {e}")
        return None


def _parse_search_query(query: str) -> dict:
    """自动解析搜索条件"""
    query = query.strip()

    if "-" in query:
        elements = [e.strip() for e in query.split("-") if e.strip()]
        return {"chemsys": "-".join(elements)}
    elif "," in query:
        elements = [e.strip() for e in query.split(",") if e.strip()]
        return {"elements": elements}
    else:
        return {"formula": query}


def _sync_search(query: str, num_results: int = 50) -> List[Dict[str, Any]]:
    """在 Materials Project 中搜索，自动识别搜索模式"""
    results: List[Dict[str, Any]] = []
    try:
        kwargs = _parse_search_query(query)
        logger.info(f"搜索参数: {kwargs}")

        with MPRester(config.mp_api_key) as mpr:
            docs = mpr.materials.summary.search(
                **kwargs,
                fields=[
                    "material_id",
                    "formula_pretty",
                    "symmetry",
                    "nsites",
                    "theoretical",
                ],
                num_chunks=1,
                chunk_size=num_results,
            )
            logger.info(f"API 返回 {len(docs)} 条结果")

            for doc in docs:
                results.append({
                    "material_id": str(doc.material_id),
                    "formula": doc.formula_pretty,
                    "spacegroup": doc.symmetry.symbol if doc.symmetry else "N/A",
                    "nsites": doc.nsites,
                    "is_experimental": not doc.theoretical,
                })

    except Exception as e:
        logger.opt(exception=e).error("搜索失败")
    return results


# ---------------- 对外异步接口 ----------------

async def get_structure(material_id: str) -> Optional[Structure]:
    return await asyncio.to_thread(_sync_get_structure, material_id)


async def get_cif(material_id: str, symprec: float = 0.1) -> Optional[str]:
    """
    获取 CIF：
      1. 若 material_id 在 alias_dict*.json 中，优先读取 Download/<material_id>.cif；
      2. 本地缺失时才访问 MP API，并把成功获取的 CIF 写入 Download。
    """
    if not _is_alias_material_id(material_id):
        return await asyncio.to_thread(_sync_get_cif, material_id, symprec)

    local_text = await asyncio.to_thread(_read_local_cif, material_id)
    if local_text is not None:
        logger.info("命中本地 CIF 缓存: {}", material_id)
        return local_text

    async with _CIF_WRITE_LOCK:
        # 进入锁后再检查一次，避免启动预下载与首次查询重复请求
        local_text = await asyncio.to_thread(_read_local_cif, material_id)
        if local_text is not None:
            return local_text

        cif_text = await asyncio.to_thread(_sync_get_cif, material_id, symprec)
        if cif_text is None:
            return None

        await asyncio.to_thread(_write_local_cif, material_id, cif_text)
        return cif_text


async def ensure_alias_cifs() -> Dict[str, Any]:
    """
    启动时检查 alias_dict*.json 中出现、但 Download/ 中不存在的 CIF，
    并通过 MP API 补齐。

    返回：
        {
            "total_ids": 别名字典中的 mp ID 总数,
            "already_cached": 启动前已存在本地 CIF 的数量,
            "downloaded": 本次新下载数量,
            "failed": 下载失败的 mp ID 列表,
        }
    """
    material_ids = _all_alias_material_ids()

    missing = [
        mid for mid in material_ids
        if _read_local_cif(mid) is None
    ]

    result: Dict[str, Any] = {
        "total_ids": len(material_ids),
        "already_cached": len(material_ids) - len(missing),
        "downloaded": 0,
        "failed": [],
    }

    if not missing:
        logger.info(
            "典型结构 CIF 缓存完整：{}/{}",
            result["already_cached"], result["total_ids"],
        )
        return result

    logger.info(
        "开始补齐典型结构 CIF 缓存：缺失 {}/{}，目录 {}",
        len(missing), result["total_ids"], _DOWNLOAD_DIR,
    )

    async with _CIF_WRITE_LOCK:
        for mid in missing:
            # 其他协程可能刚写入，跳过已存在文件
            if _read_local_cif(mid) is not None:
                result["already_cached"] += 1
                continue

            cif_text = await asyncio.to_thread(_sync_get_cif, mid)
            if cif_text is None:
                result["failed"].append(mid)
                continue

            if await asyncio.to_thread(_write_local_cif, mid, cif_text):
                result["downloaded"] += 1
            else:
                result["failed"].append(mid)

    logger.info(
        "典型结构 CIF 缓存同步完成：已有 {}, 新下载 {}, 失败 {}",
        result["already_cached"], result["downloaded"], result["failed"],
    )
    return result


async def search_materials(query: str, num_results: int = 50) -> List[Dict[str, Any]]:
    return await asyncio.to_thread(_sync_search, query, num_results)


# ---------------- 结构信息 ----------------

def _sync_get_structure_info(material_id: str) -> Optional[Dict[str, Any]]:
    """
    获取指定晶体的完整结构信息。

    对 alias_dict 中的典型结构：
      - 几何结构、空间群、点群、密度全部从本地 Download/*.cif 解析/推导，
        不再访问 Materials Project（满足“调用时从本地查找”的要求）；
      - 本地 CIF 缺失时才回退到 MP API。
    非典型结构仍走 MP API。
    """
    try:
        structure: Optional[Structure] = None
        info = None
        local_used = False

        if _is_alias_material_id(material_id):
            structure = _structure_from_local_cif(material_id)
            if structure is not None:
                local_used = True
                logger.info("从本地 CIF 缓存构建结构信息: {}", material_id)

        if structure is None:
            with MPRester(config.mp_api_key) as mpr:
                structure = mpr.get_structure_by_material_id(material_id)
                if structure is None:
                    return None

                try:
                    summary = mpr.materials.summary.search(
                        material_ids=[material_id],
                        fields=[
                            "material_id",
                            "symmetry",
                            "formula_pretty",
                            "nsites",
                            "is_stable",
                            "band_gap",
                            "density",
                            "volume",
                        ],
                    )
                    info = summary[0] if summary else None
                except Exception as e:
                    logger.opt(exception=e).warning(
                        "获取 MP 摘要失败，仅返回几何结构: {}", material_id
                    )
                    info = None

        lat = structure.lattice
        sites = []

        for site in structure:
            species_dict = {
                str(el): round(float(occ), 4)
                for el, occ in site.species.items()
                if occ > 1e-6
            }

            if species_dict:
                main_el, main_occ = max(
                    species_dict.items(),
                    key=lambda kv: kv[1],
                )
            else:
                main_el, main_occ = str(site.specie), 1.0

            sites.append({
                "element": main_el,
                "species": species_dict,
                "fractional_coords": [
                    round(float(x), 6) for x in site.frac_coords
                ],
                "cartesian_coords": [
                    round(float(x), 6) for x in site.coords
                ],
                "occupancy": main_occ,
            })

        result: Dict[str, Any] = {
            "material_id": material_id,
            "formula": structure.composition.reduced_formula,
            "full_formula": structure.composition.formula,
            "nsites": len(structure),
            "lattice": {
                "a": round(float(lat.a), 6),
                "b": round(float(lat.b), 6),
                "c": round(float(lat.c), 6),
                "alpha": round(float(lat.alpha), 4),
                "beta": round(float(lat.beta), 4),
                "gamma": round(float(lat.gamma), 4),
                "volume": round(float(lat.volume), 4),
            },
            "sites": sites,
        }

        if local_used:
            # 典型结构完全使用本地数据推导对称性/密度
            for key, value in _local_symmetry_info(structure).items():
                result[key] = value
            try:
                result["density"] = round(float(structure.density), 4)
            except Exception:
                pass
            result["volume"] = round(float(structure.volume), 4)
            result["data_source"] = "local_cif"

        elif info is not None:
            if getattr(info, "symmetry", None):
                sym = info.symmetry
                result["spacegroup_symbol"] = sym.symbol
                result["spacegroup_number"] = sym.number
                result["point_group"] = sym.point_group

                crystal_system = getattr(sym, "crystal_system", None)
                result["crystal_system"] = (
                    crystal_system.value
                    if hasattr(crystal_system, "value")
                    else str(crystal_system)
                )

            for attr in ("density", "band_gap", "is_stable", "volume"):
                if hasattr(info, attr):
                    value = getattr(info, attr)
                    if isinstance(value, (int, float)):
                        result[attr] = round(float(value), 4)

        return result

    except Exception as e:
        logger.opt(exception=e).error("获取结构信息失败 {}", material_id)
        return None


async def get_structure_info(material_id: str) -> Optional[Dict[str, Any]]:
    return await asyncio.to_thread(_sync_get_structure_info, material_id)


# ---------------- 批量摘要与统一搜索 ----------------

def _sync_get_materials_summary(
    material_ids: List[str],
) -> List[Dict[str, Any]]:
    """根据一组 mp ID 批量获取搜索摘要，保持输入顺序。

    MP API 可用时优先用远端摘要；请求失败或个别 ID 缺失时，
    对本地有 CIF 的典型结构用本地数据兜底。
    """
    if not material_ids:
        return []

    results: List[Dict[str, Any]] = []
    doc_map: Dict[str, Any] = {}

    try:
        with MPRester(config.mp_api_key) as mpr:
            docs = mpr.materials.summary.search(
                material_ids=list(material_ids),
                fields=[
                    "material_id",
                    "formula_pretty",
                    "symmetry",
                    "nsites",
                    "theoretical",
                ],
                num_chunks=1,
                chunk_size=max(len(material_ids), 10),
            )
            doc_map = {str(d.material_id): d for d in docs}

    except Exception as e:
        logger.opt(exception=e).error("批量获取材料摘要失败，尝试本地兜底")

    for mid in material_ids:
        doc = doc_map.get(mid)
        if doc is not None:
            results.append({
                "material_id": str(doc.material_id),
                "formula": doc.formula_pretty,
                "spacegroup": doc.symmetry.symbol if doc.symmetry else "N/A",
                "nsites": doc.nsites,
                "is_experimental": not doc.theoretical,
            })
            continue

        local = _local_material_summary(mid)
        if local is not None:
            results.append(local)

    return results


async def get_materials_summary(
    material_ids: List[str],
) -> List[Dict[str, Any]]:
    return await asyncio.to_thread(
        _sync_get_materials_summary,
        material_ids,
    )


async def resolve_search(
    query: str,
    num_results: int = 50,
) -> Tuple[List[Dict[str, Any]], bool]:
    """
    统一搜索入口：
      1. 先按别名精确查字典（'萤石'、'#金红石'）；
      2. 若查询在请求“典型结构”（'萤石型结构'、'#CaF2'、'金红石结构'），
         再用典型结构解析（支持去掉“型结构”“结构”等后缀）；
      3. 都未命中才调用 MP API 搜索。

    返回：
        (results, hit_alias)
    """
    from .alias_dict import (
        looks_like_typical_query,
        lookup,
        lookup_typical,
    )

    alias_mids = lookup(query)

    if not alias_mids and looks_like_typical_query(query):
        alias_mids = lookup_typical(query)

    if alias_mids:
        results = await get_materials_summary(alias_mids)
        return results, True

    results = await search_materials(query, num_results)
    return results, False