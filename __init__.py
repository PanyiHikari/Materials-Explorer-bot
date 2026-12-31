from nonebot import on_command, on_message, require, get_driver
from nonebot.rule import to_me
from nonebot.adapters.onebot.v11 import (
    Bot, GroupMessageEvent, Message, MessageSegment
)
from nonebot.params import CommandArg, RegexGroup
from nonebot.typing import T_State
from nonebot.log import logger
from nonebot.plugin import PluginMetadata
import base64
import re
import os

from .config import config
from .mp_api import get_cif, search_materials
from .render_vesta import render_crystal_vesta as render_crystal
from .search import (
    set_cache, clear_cache, clear_all_caches, next_page, prev_page,
    get_cache, get_result_by_index
)
from .cooldown import cooldown_mgr
from .admin import is_enabled, set_enabled

from .watch import is_watch_enabled, set_watch_enabled
from .ai_watcher import (
    should_analyze,
    analyze_message,
    _format_structure_for_prompt,
    ask_question,
)

from .ask_context import get_context, set_context
from .ask_swt import is_ask_enabled, set_ask_enabled
from .ai_memory import clear_group as clear_ai_group, clear_all as clear_ai_all, stats as ai_stats

from .alias_dict import (
    add as add_alias,
    lookup as lookup_alias,
    lookup_typical,
    stats as alias_stats,
)
from .mp_api import resolve_search

from .min_conf import (
    get_min_confidence,
    set_min_confidence,
    clear_min_confidence,
    is_group_configured,
    get_default_confidence,
)

import asyncio

# 帮助信息

__plugin_meta__ = PluginMetadata(
    name="Materials Project 工具",
    description="输入 /mp help 获取帮助信息",
    usage="输入 /mp help 获取详细帮助信息",
    type="application",
)

# 工具函数

@get_driver().on_startup
async def _preload_typical_structure_cifs():
    """启动时检查 alias_dict 中的典型结构 CIF，并补齐 Download/。"""
    try:
        from .mp_api import ensure_alias_cifs
    except Exception as e:
        logger.warning(
            "当前 mp_api.py 中不存在 ensure_alias_cifs（{}），"
            "已跳过典型结构 CIF 启动预下载；请同步新版 mp_api.py。", e
        )
        return

    try:
        await ensure_alias_cifs()
    except Exception as e:
        logger.opt(exception=e).warning("典型结构 CIF 启动预下载失败")
    
def _get_group_id(event: GroupMessageEvent) -> str:
    return str(event.group_id)

async def _send_cif(bot: Bot, event: GroupMessageEvent, material_id: str):
    """发送 CIF 文件"""
    cif_text = await get_cif(material_id)
    if cif_text is None:
        await bot.send(event, f"没有找到材料 {material_id} 的 CIF 数据喵")
        return

    # 使用 base64 而不是本地路径：NapCat 运行在 Docker 时看不到 NoneBot 的
    # 临时目录，而 base64:// 由协议端自行解码，原生与容器部署都可用。
    file_b64 = base64.b64encode(cif_text.encode("utf-8")).decode("ascii")

    try:
        set_context(_get_group_id(event), material_id)
        await bot.call_api(
            "upload_group_file",
            group_id=event.group_id,
            file=f"base64://{file_b64}",
            name=f"{material_id}.cif",
        )
    except Exception as e:
        logger.error(f"上传文件失败: {e}")
        # 降级为发送文本
        await bot.send(event, f"CIF 文件上传失败，内容如下：\n```\n{cif_text[:1500]}\n```")

from nonebot.adapters.onebot.v11.exception import ActionFailed

async def _send_vesta_image(
    bot: Bot,
    event: GroupMessageEvent,
    material_id: str,
    view: str = None,
):
    """
    渲染并发送晶体结构图片。
    view: None -> (113); "tri" -> 三视图；其他 -> (hkl)。
    返回是否至少成功发送了一张图片。
    """

    set_context(_get_group_id(event), material_id)

    if view is None:
        views = ["113"]
    elif view.lower() == "tri":
        views = ["100", "010", "001"]
    else:
        views = [view]

    any_success = False
    for v in views:
        png_path = await render_crystal(material_id, v)
        if png_path is None or not os.path.exists(png_path):
            logger.warning(f"渲染 {material_id} ({v}) 失败")
            continue

        try:
            with open(png_path, "rb") as f:
                image_data = f.read()

            # 发送，最多重试 1 次
            sent = False
            for attempt in (1, 2):
                try:
                    await bot.send(event, MessageSegment.image(image_data))
                    sent = True
                    break
                except ActionFailed as e:
                    logger.warning(
                        "发送图片失败（第 {} 次）: material={} view={} retcode={}",
                        attempt, material_id, v,
                        getattr(e, "info", {}).get("retcode") if hasattr(e, "info") else "?",
                    )
                    if attempt == 1:
                        await asyncio.sleep(2)
                except Exception as e:
                    logger.opt(exception=e).error(
                        "发送图片时发生未预期错误: material={} view={}", material_id, v
                    )
                    break

            if sent:
                any_success = True

        finally:
            try:
                os.remove(png_path)
                parent = os.path.dirname(png_path)
                if os.path.exists(parent):
                    import shutil
                    shutil.rmtree(parent, ignore_errors=True)
            except Exception:
                pass

    return any_success

async def _check_enabled_and_cooldown(
    bot: Bot,
    event: GroupMessageEvent,
    check_type: str = "mp",
) -> bool:
    group_id = _get_group_id(event)

    if not is_enabled(group_id):
        await bot.send(event, "mp 指令已禁用")
        return False

    if check_type == "mp":
        ok, remaining = cooldown_mgr.check_mp(group_id)
        if not ok:
            await bot.send(event, f"指令冷却中，还剩 {remaining} s 喵")
            return False
        cooldown_mgr.update_mp(group_id)
    elif check_type == "search":
        ok, remaining = cooldown_mgr.check_search(group_id)
        if not ok:
            await bot.send(event, f"指令冷却中，还剩 {remaining} s 喵")
            return False
        cooldown_mgr.update_search(group_id)

    return True

async def _check_res_cooldown(bot: Bot, event: GroupMessageEvent) -> bool:
    """
    检查 /mp fetch res-* 与 /mp prev res-* 的启用状态与冷却。
    """
    group_id = _get_group_id(event)

    if not is_enabled(group_id):
        await bot.send(event, "mp 指令已禁用")
        return False

    ok, remaining = cooldown_mgr.check_res(group_id)
    if not ok:
        await bot.send(event, f"指令冷却中，还剩 {remaining} s 喵")
        return False

    cooldown_mgr.update_res(group_id)
    return True

# 事件响应器

def _help_text() -> str:
    return (
        "Materials Project 插件指令索引\n"
        "━━━━━━━━━━━━━━━━━━\n"
        "【查询】\n"
        "/mp fetch <mp_id>\n"
        "                    --获取对称化 CIF 文件\n"
        "/mp fetch res-<序号>\n"
        "                    --获取搜索结果 CIF\n"
        "/mp prev [--hkl|--tri] <mp_id>\n"
        "                    --渲染晶体投影图(默认沿 (113), --tri 为三视图)\n"
        "                    可用 --hkl=<方向> 指定投影方向，如 --hkl=001\n"
        "/mp prev [--hkl|--tri] res-<序号>\n"
        "                    --渲染搜索结果投影图\n"
        "\n"
        "【搜索与引用】\n"
        "/mp search <条件>\n"
        "                    --搜索晶体\n"
        "    nextp / lastp   翻页(无需 @)\n"
        "/mp clr res\n"
        "                    --清除本群搜索结果\n"
        "/mp clr [--all] ai\n"
        "                    --清除 AI 对话记忆(加 --all 清除所有群)\n"
        "\n"
        "【搜索条件写法】\n"
        "    Si-O    仅含 Si 和 O (用 - 连接)\n"
        "    Si,O    至少含 Si 和 O (用 , 连接)\n"
        "    Fe2O3   按化学式精确匹配\n"
        "    萤石    若已在别名字典中，直接查询别名\n"
        "    萤石型结构 / #金红石\n"
        "                    --按典型结构查询（自动查别名字典）\n"
        "\n"
        "【问答】\n"
        "/mp ask <问题>\n"
        "                    --询问晶体学或材料学问题\n"
        "  如：/mp ask 这个晶体属于什么晶系\n"
        "  如：/mp ask 详细解释为什么它是四方晶系\n"
        "\n"
        "【别名字典】\n"
        "/mp dict <别名>[,<mp_id>]\n"
        "                    --关联别名与晶体\n"
        "    不填 mp_id 时使用本群最近查询的晶体\n"
        "    别名以 # 开头表示典型结构，调用时优先读本地 CIF 缓存\n"
        "/mp dict stat\n"
        "                    --查看别名字典加载状态\n"
        "\n"
        "【AI 功能与管理】\n"
        "/mp swt [--on|--off|--swt] [ask|watch]\n"
        "                    --插件全局或单功能开关\n"
        "/mp minconf [--set] <0-1>\n"
        "                    --设置 AI 监听最小置信度\n"
        "/mp minconf --reset\n"
        "                    --恢复全局默认阈值\n"
        "/mp cd\n"
        "                    --冷却时间归零\n"
        "/mp help\n"
        "                    --显示本帮助"
    )

# 指令解析工具

def _split_tokens(text: str) -> tuple[list[str], list[str]]:
    """把字段拆成参数（-- 开头）与位置字段。"""
    flags: list[str] = []
    objects: list[str] = []
    for token in text.split():
        if token.startswith("--"):
            flags.append(token)
        else:
            objects.append(token)
    return flags, objects


def _parse_switch_action(flags: list[str]) -> str:
    """--on / --off / --swt 或不填（切换）。"""
    actions: set[str] = set()
    for flag in flags:
        low = flag.lower()
        if low == "--on":
            actions.add("on")
        elif low == "--off":
            actions.add("off")
        elif low == "--swt":
            actions.add("toggle")
        else:
            raise ValueError(f"未知参数 {flag}")
    if len(actions) > 1:
        raise ValueError("--on / --off / --swt 不能同时使用")
    if not actions:
        return "toggle"
    return next(iter(actions))


def _apply_switch(current: bool, action: str) -> bool:
    if action == "on":
        return True
    if action == "off":
        return False
    return not current


def _parse_mp_target(token: str):
    """解析对象字段：mp ID 或 res-<序号>。"""
    if token.lower().startswith("res-"):
        suffix = token[4:]
        if not suffix.isdigit():
            return None
        return "res", int(suffix)
    return "mid", token


def _parse_prev_view(flags: list[str], objects: list[str]):
    """解析 --hkl / --tri，返回 (view, 剩余对象字段)。"""
    has_tri = False
    has_hkl = False
    hkl_value = ""
    for flag in flags:
        low = flag.lower()
        if low == "--tri":
            has_tri = True
        elif low == "--hkl":
            has_hkl = True
        elif low.startswith("--hkl="):
            has_hkl = True
            hkl_value = flag.split("=", 1)[1].strip()
        elif low.startswith("--hkl-"):
            has_hkl = True
            hkl_value = flag[len("--hkl-"):].strip()
        else:
            raise ValueError(f"未知参数 {flag}")

    if has_tri and has_hkl:
        raise ValueError("--hkl / --tri 不能同时使用")
    if has_tri:
        return "tri", objects
    if has_hkl:
        if hkl_value:
            return hkl_value, objects
        if len(objects) >= 2 and re.fullmatch(r"\d{3}", objects[0]):
            return objects[0], objects[1:]
        return "113", objects
    return None, objects


# /mp fetch <mp_id | res-<序号>>

async def _handle_mp_fetch(bot: Bot, event: GroupMessageEvent, rest: str):
    flags, objects = _split_tokens(rest)
    if flags or len(objects) > 1:
        await bot.send(event, "用法：/mp fetch <mp_id> 或 /mp fetch res-<序号>")
        return
    if not objects:
        if not await _check_enabled_and_cooldown(bot, event, "mp"):
            return
        await bot.send(event, "请提供 material_id 喵，例如：/mp fetch mp-162")
        return

    target = _parse_mp_target(objects[0])
    if target is None:
        await bot.send(event, "无效的搜索结果序号喵，例如：/mp fetch res-1")
        return
    kind, value = target

    if kind == "mid":
        if not await _check_enabled_and_cooldown(bot, event, "mp"):
            return
        await _send_cif(bot, event, value)
        return

    group_id = _get_group_id(event)
    if get_cache(group_id) is None:
        await bot.send(event, "还没进行搜索喵")
        return
    if not await _check_res_cooldown(bot, event):
        return
    result = get_result_by_index(group_id, value)
    if result is None:
        await bot.send(event, f"序号 {value} 超出范围喵")
        return
    await _send_cif(bot, event, result["material_id"])


# /mp prev [--hkl|--tri] <mp_id | res-<序号>>

async def _handle_mp_prev(bot: Bot, event: GroupMessageEvent, rest: str):
    flags, objects = _split_tokens(rest)
    try:
        view, objects = _parse_prev_view(flags, objects)
    except ValueError as e:
        await bot.send(event, f"参数无效：{e}")
        return

    if len(objects) != 1:
        await bot.send(event, "用法：/mp prev [--hkl|--tri] <mp_id 或 res-<序号>>")
        return
    if view is not None and view.lower() != "tri" and not re.fullmatch(r"\d{3}", view):
        await bot.send(event, "投影方向应为 3 位数字，例如：/mp prev --hkl=001 <mp_id>")
        return

    target = _parse_mp_target(objects[0])
    if target is None:
        await bot.send(event, "无效的搜索结果序号喵，例如：/mp prev res-1")
        return
    kind, value = target

    if kind == "mid":
        if not await _check_enabled_and_cooldown(bot, event, "mp"):
            return
        await _send_vesta_image(bot, event, value, view)
        return

    group_id = _get_group_id(event)
    if get_cache(group_id) is None:
        await bot.send(event, "还没进行搜索喵")
        return
    if not await _check_res_cooldown(bot, event):
        return
    result = get_result_by_index(group_id, value)
    if result is None:
        await bot.send(event, f"序号 {value} 超出范围喵")
        return
    await _send_vesta_image(bot, event, result["material_id"], view)


# /mp search <query>

async def _handle_mp_search(bot: Bot, event: GroupMessageEvent, rest: str):
    if not await _check_enabled_and_cooldown(bot, event, "search"):
        return
    query = rest.strip()
    if not query:
        await bot.send(event, "请提供搜索条件喵")
        return

    group_id = _get_group_id(event)
    clear_cache(group_id)

    await bot.send(event, f"正在搜索：{query} ...")
    results, hit_alias = await resolve_search(query, num_results=50)
    if not results:
        await bot.send(event, "未找到符合条件的晶体喵")
        return

    cache = set_cache(group_id, results, query)
    if hit_alias:
        await bot.send(event, f"命中别名字典「{query}」，共 {len(results)} 个条目：")
    await bot.send(event, cache.format_page())


# /mp clr [--all] <ai | res>

async def _handle_mp_clr(bot: Bot, event: GroupMessageEvent, rest: str):
    group_id = _get_group_id(event)
    flags, objects = _split_tokens(rest)
    if any(flag.lower() != "--all" for flag in flags) or len(objects) != 1:
        await bot.send(event, "用法：/mp clr [--all] ai  或  /mp clr [--all] res")
        return
    clear_all = any(flag.lower() == "--all" for flag in flags)
    target = objects[0].lower()

    if target == "ai":
        if clear_all:
            n = clear_ai_all()
            await bot.send(event, f"已清除全部 AI 记忆（共 {n} 个群）")
        else:
            n = clear_ai_group(group_id)
            await bot.send(event, f"本群 AI 记忆已清除（共 {n} 轮）")
    elif target == "res":
        if clear_all:
            clear_all_caches()
            await bot.send(event, "全部搜索结果已清除喵")
        else:
            clear_cache(group_id)
            await bot.send(event, "搜索结果已清除喵")
    else:
        await bot.send(event, "用法：/mp clr [--all] ai  或  /mp clr [--all] res")


# /mp ask <question>

async def _handle_mp_ask(bot: Bot, event: GroupMessageEvent, rest: str):
    group_id = _get_group_id(event)
    if not is_enabled(group_id):
        await bot.send(event, "mp 指令已禁用喵")
        return
    if not is_ask_enabled(group_id):
        await bot.send(event, "/mp ask 指令已禁用喵")
        return
    question = rest.strip()
    if not question:
        await bot.send(event, "请提供问题喵, 例如: /mp ask 这个晶体的 4 次旋转轴在哪里?")
        return
    await ask_question(bot, event, question)


# /mp dict <alias>[,<mp_id>] | /mp dict stat

async def _handle_mp_dict(bot: Bot, event: GroupMessageEvent, rest: str):
    group_id = _get_group_id(event)
    raw = rest.strip()
    if not raw:
        await bot.send(event, "用法：/mp dict <别名>[,<mp_id>]\n未填 mp_id 时使用本群最近查询的晶体。")
        return

    if raw.lower() == "stat":
        info = alias_stats()
        files_text = "\n".join(
            f"  - {os.path.basename(p)}"
            for p in info["files"]
        ) or "  （无）"
        await bot.send(
            event,
            "别名字典加载状态\n"
            f"━━━━━━━━━━━━━━━━━━\n"
            f"加载文件（{len(info['files'])} 个）：\n{files_text}\n"
            f"主字典：{os.path.basename(info['primary'])}\n"
            f"别名总数：{info['alias_count']}\n"
            f"涉及 mp ID 数：{info['id_count']}"
        )
        return

    if not is_enabled(group_id):
        await bot.send(event, "mp 指令已禁用")
        return

    if "," in raw:
        alias_part, material_part = raw.split(",", 1)
        alias = alias_part.strip()
        material_id = material_part.strip()
    else:
        alias = raw
        material_id = ""

    if not alias:
        await bot.send(event, "用法：/mp dict <别名>[,<mp_id>]")
        return

    if not material_id:
        ctx = get_context(group_id)
        if ctx is None:
            await bot.send(
                event,
                "未提供 mp ID，且本群无最近查询的晶体。"
                "请明确指定，如：/mp dict 石英,mp-6930",
            )
            return
        material_id = ctx.material_id

    if not re.match(r"^mp-\d+$", material_id):
        await bot.send(event, f"无效的 mp ID：{material_id}")
        return

    if add_alias(alias, material_id):
        aliases = ", ".join(lookup_alias(alias))
        await bot.send(event, f"已将「{alias}」关联到 {material_id}。\n当前「{alias}」对应：{aliases}")
    else:
        await bot.send(event, "写入别名字典失败，请查看后台日志。")


# /mp swt [--on|--off|--swt] [ask | watch]

async def _handle_mp_swt(bot: Bot, event: GroupMessageEvent, rest: str):
    group_id = _get_group_id(event)
    flags, objects = _split_tokens(rest)
    try:
        action = _parse_switch_action(flags)
    except ValueError as e:
        await bot.send(event, f"参数无效：{e}")
        return
    if len(objects) > 1:
        await bot.send(event, "用法：/mp swt [--on|--off|--swt] [ask|watch]")
        return

    target = objects[0].lower() if objects else ""
    if target == "":
        new_state = _apply_switch(is_enabled(group_id), action)
        set_enabled(group_id, new_state)
        state_text = "启用" if new_state else "禁用"
        await bot.send(event, f"mp 指令已{state_text}喵")
    elif target == "ask":
        new_state = _apply_switch(is_ask_enabled(group_id), action)
        set_ask_enabled(group_id, new_state)
        state_text = "启用" if new_state else "禁用"
        await bot.send(event, f"/mp ask 指令已{state_text}喵")
    elif target == "watch":
        new_state = _apply_switch(is_watch_enabled(group_id), action)
        set_watch_enabled(group_id, new_state)
        state_text = "开启" if new_state else "关闭"
        await bot.send(event, f"{state_text} AI 消息监听了喵")
    else:
        await bot.send(event, "用法：/mp swt [--on|--off|--swt] [ask|watch]")


# /mp cd

async def _handle_mp_cd(bot: Bot, event: GroupMessageEvent, rest: str):
    flags, objects = _split_tokens(rest)
    if flags or objects:
        await bot.send(event, "用法：/mp cd")
        return
    group_id = _get_group_id(event)
    cooldown_mgr.reset_all(group_id)
    await bot.send(event, "冷却时间已归零喵")


# /mp minconf [--set] <0-1> | /mp minconf --reset

async def _handle_mp_minconf(bot: Bot, event: GroupMessageEvent, rest: str):
    group_id = _get_group_id(event)
    flags, objects = _split_tokens(rest)
    unknown = [flag for flag in flags if flag.lower() not in ("--set", "--reset")]
    if unknown:
        await bot.send(event, f"未知参数：{unknown[0]}")
        return
    wants_reset = any(flag.lower() == "--reset" for flag in flags)
    wants_set = any(flag.lower() == "--set" for flag in flags)

    if wants_reset and (wants_set or objects):
        await bot.send(event, "--reset 不能与其他参数同时使用")
        return

    if wants_reset:
        removed = clear_min_confidence(group_id)
        if removed:
            await bot.send(
                event,
                f"已恢复本群阈值到全局默认值 {get_default_confidence():.2f}。"
            )
        else:
            await bot.send(
                event,
                f"本群此前未设置阈值，当前使用全局默认值 {get_default_confidence():.2f}。"
            )
        return

    if not objects:
        if wants_set:
            await bot.send(event, "请输入 0 到 1 之间的数字，例如：/mp minconf --set 0.7")
            return
        current = get_min_confidence(group_id)
        source = "本群设置" if is_group_configured(group_id) else "全局默认值"
        await bot.send(
            event,
            f"当前 AI 监听置信度阈值：{current:.2f}（{source}）\n"
            f"全局默认值：{get_default_confidence():.2f}\n"
            f"用法：/mp minconf [--set] <0-1> 设置；/mp minconf --reset 恢复默认"
        )
        return

    if len(objects) != 1:
        await bot.send(event, "请输入 0 到 1 之间的数字，例如：/mp minconf 0.7")
        return

    try:
        value = float(objects[0])
    except ValueError:
        await bot.send(event, "请输入 0 到 1 之间的数字，例如：/mp minconf 0.7")
        return

    if not (0.0 <= value <= 1.0):
        await bot.send(event, "阈值必须在 0 到 1 之间。")
        return

    set_min_confidence(group_id, value)
    await bot.send(event, f"已将本群 AI 监听置信度阈值设为 {value:.2f}。")


# /mp 指令总入口

mp_cmd = on_command(
    "mp",
    rule=to_me(),
    priority=10,
    block=True,
    force_whitespace=True,
)

@mp_cmd.handle()
async def handle_mp_command(bot: Bot, event: GroupMessageEvent, args: Message = CommandArg()):
    text = args.extract_plain_text().strip()
    if not text:
        await bot.send(event, _help_text())
        return

    parts = text.split(maxsplit=1)
    function = parts[0].lower()
    rest = parts[1].strip() if len(parts) > 1 else ""

    if function == "help":
        await bot.send(event, _help_text())
    elif function == "fetch":
        await _handle_mp_fetch(bot, event, rest)
    elif function == "prev":
        await _handle_mp_prev(bot, event, rest)
    elif function == "search":
        await _handle_mp_search(bot, event, rest)
    elif function == "clr":
        await _handle_mp_clr(bot, event, rest)
    elif function == "ask":
        await _handle_mp_ask(bot, event, rest)
    elif function == "dict":
        await _handle_mp_dict(bot, event, rest)
    elif function == "swt":
        await _handle_mp_swt(bot, event, rest)
    elif function == "cd":
        await _handle_mp_cd(bot, event, rest)
    elif function == "minconf":
        await _handle_mp_minconf(bot, event, rest)
    else:
        await bot.send(event, f"未知功能：{function}\n\n{_help_text()}")

# nextp / lastp
nextp_msg = on_message(priority=5, block=False)

@nextp_msg.handle()
async def handle_nextp(bot: Bot, event: GroupMessageEvent):
    # 只处理群聊
    if not isinstance(event, GroupMessageEvent):
        return
    text = event.get_plaintext().strip().lower()
    if text not in ("nextp", "lastp"):
        return

    group_id = _get_group_id(event)
    cache = get_cache(group_id)
    if cache is None:
        return

    if text == "nextp":
        page_text = next_page(group_id)
    else:
        page_text = prev_page(group_id)

    if page_text:
        await bot.send(event, page_text)

# AI 消息监听

ai_watch_msg = on_message(priority=20, block=False)

@ai_watch_msg.handle()
async def handle_ai_watch(bot: Bot, event: GroupMessageEvent):
    group_id = _get_group_id(event)

    if not is_watch_enabled(group_id):
        return
    if not is_enabled(group_id):
        return

    plain = event.get_plaintext()
    is_at_bot = event.is_tome()

    # 判断本群是否已有查询上下文
    from .ask_context import get_context
    has_context = get_context(group_id) is not None

    if not should_analyze(plain, is_at_bot, has_context=has_context):
        return

    calls = await analyze_message(plain, group_id=group_id)
    if not calls:
        return

    for call in calls:
        await _dispatch_ai_call(bot, event, call)

def _format_call_as_command(name: str, args: dict) -> str:
    """把 AI 的工具调用转成可读的 MP 指令文本，用于通知消息"""
    if name == "mp_search":
        query = args.get("query", "").strip()
        return f"/mp search {query}".rstrip()

    if name == "mp_get_cif":
        material_id = args.get("material_id", "").strip()
        return f"/mp fetch {material_id}".rstrip()

    if name == "mp_prev":
        material_id = args.get("material_id", "").strip()
        view = args.get("view")
        if view:
            if view.lower() == "tri":
                return f"/mp prev --tri {material_id}".rstrip()
            return f"/mp prev --hkl={view} {material_id}".rstrip()
        return f"/mp prev {material_id}".rstrip()

    if name == "mp_res_cif":
        idx = args.get("index")
        return f"/mp fetch res-{idx}"

    if name == "mp_res_prev":
        idx = args.get("index")
        view = args.get("view")
        if view:
            if view.lower() == "tri":
                return f"/mp prev --tri res-{idx}"
            return f"/mp prev --hkl={view} res-{idx}"
        return f"/mp prev res-{idx}"

    # 未知工具，原样返回
    return f"{name} {args}"

async def _dispatch_ai_call(
    bot: Bot,
    event: GroupMessageEvent,
    call: dict,
):
    """根据 AI 返回的工具调用，执行对应的现有处理逻辑"""
    name = call["name"]
    args = call["arguments"]
    group_id = _get_group_id(event)

    # 先发一条"正在调用..."的通知
    cmd_text = _format_call_as_command(name, args)
    try:
        await bot.send(event, f"正在调用 {cmd_text}")
    except Exception as e:
        logger.opt(exception=e).warning("发送调用通知失败: {}", name)

    try:
        if name == "mp_search":
            query = args.get("query", "").strip()
            if not query:
                return
            clear_cache(group_id)
            results, hit_alias = await resolve_search(query, num_results=50)
            if not results:
                await bot.send(event, f"未找到匹配 {query} 的晶体。")
                return
            cache = set_cache(group_id, results, query)
            if hit_alias:
                await bot.send(event, f"命中别名字典「{query}」，共 {len(results)} 个条目：")
            await bot.send(event, cache.format_page())

        elif name == "mp_get_cif":
            material_id = args.get("material_id", "").strip()
            if material_id:
                await _send_cif(bot, event, material_id)

        elif name == "mp_prev":
            material_id = args.get("material_id", "").strip()
            if not material_id:
                return
            view = args.get("view")
            await _send_vesta_image(bot, event, material_id, view)

        elif name == "mp_res_cif":
            idx = args.get("index")
            if not isinstance(idx, int):
                return
            result = get_result_by_index(group_id, idx)
            if result is None:
                await bot.send(event, f"序号 {idx} 超出范围或未进行搜索。")
                return
            await _send_cif(bot, event, result["material_id"])

        elif name == "mp_res_prev":
            idx = args.get("index")
            if not isinstance(idx, int):
                return
            result = get_result_by_index(group_id, idx)
            if result is None:
                await bot.send(event, f"序号 {idx} 超出范围或未进行搜索。")
                return
            view = args.get("view")
            await _send_vesta_image(bot, event, result["material_id"], view)

        elif name == "mp_get_structure_info":
            material_id = args.get("material_id", "").strip()
            if not material_id:
                return
            from .mp_api import get_structure_info
            data = await get_structure_info(material_id)
            if data is None:
                await bot.send(event, f"未能获取 {material_id} 的结构数据。")
            else:
                formatted = _format_structure_for_prompt(data)
                # 群消息长度限制，分片发送
                for i in range(0, len(formatted), 1500):
                    await bot.send(event, formatted[i:i + 1500])

        elif name == "ask_question":
            if not is_ask_enabled(group_id):
                await bot.send(event, "/mp ask 指令已禁用")
                return
            question = args.get("question", "").strip()
            if not question:
                return
            await ask_question(bot, event, question)

        elif name == "mp_add_alias":
            alias = args.get("alias", "").strip()
            material_id = args.get("material_id", "").strip()
            if not alias:
                return
            if not material_id:
                ctx = get_context(group_id)
                if ctx is None:
                    await bot.send(event, "未指定 mp ID，且本群无最近查询的晶体。")
                    return
                material_id = ctx.material_id
            if not re.match(r"^mp-\d+$", material_id):
                await bot.send(event, f"无效的 mp ID：{material_id}")
                return
            if add_alias(alias, material_id):
                await bot.send(event, f"已将「{alias}」关联到 {material_id}")
            else:
                await bot.send(event, "写入别名字典失败。")

        elif name == "mp_get_typical_structure_info":
            alias = args.get("alias", "").strip()
            if not alias:
                return

            from .mp_api import get_structure_info

            mids = lookup_typical(alias)
            if not mids:
                await bot.send(event, f"未找到典型结构「{alias}」。")
                return

            if len(mids) > 1:
                await bot.send(
                    event,
                    f"典型结构「{alias}」对应 {len(mids)} 个条目："
                    f"{', '.join(mids)}；展示首个 {mids[0]}。",
                )

            data = await get_structure_info(mids[0])
            if data is None:
                await bot.send(event, f"未能获取典型结构 {mids[0]} 的结构数据。")
                return

            formatted = _format_structure_for_prompt(data)
            for i in range(0, len(formatted), 1500):
                await bot.send(event, formatted[i:i + 1500])

        else:
            logger.warning(f"AI 返回了未知工具: {name}")

    except Exception as e:
        logger.opt(exception=e).error("执行 AI 指令 {} 失败", name)
