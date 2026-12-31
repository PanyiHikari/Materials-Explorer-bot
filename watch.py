from typing import Dict

_watch_enabled: Dict[str, bool] = {}

def is_watch_enabled(group_id: str) -> bool:
    """默认关闭"""
    return _watch_enabled.get(group_id, False)

def toggle_watch(group_id: str) -> bool:
    new_state = not is_watch_enabled(group_id)
    _watch_enabled[group_id] = new_state
    return new_state

def set_watch_enabled(group_id: str, enabled: bool) -> bool:
    """显式设置监听状态，返回新状态"""
    _watch_enabled[group_id] = bool(enabled)
    return _watch_enabled[group_id]
