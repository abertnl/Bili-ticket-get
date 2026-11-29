"""票档解析与库存判断：对项目详情的纯计算，不触碰运行状态。"""

from __future__ import annotations

from .bili import ticket
from .config import AppConfig, MonitorTargetConfig
from .grab_models import TicketTarget

# 售罄类文案出现即判定不可售，优先级高于库存数字。
_UNAVAILABLE_WORDS = ("售罄", "缺货", "不可售", "未开售", "暂停售票", "停售", "无票")
# 库存不足以覆盖购买数量时，再看文案里有没有明确的可售信号。
_AVAILABLE_WORDS = ("购买", "选座", "预订", "可售", "销售中", "立即")


def target_from_sku(config: AppConfig, sku: ticket.TicketSku, order: int) -> TicketTarget:
    return TicketTarget(
        screen_id=config.screen_id,
        sku_id=sku.sku_id,
        desc=sku.desc,
        price=sku.price,
        sale_flag=sku.sale_flag,
        num=sku.num,
        order=order,
        project_id=config.project_id,
    )


def monitor_sku_ids(config: AppConfig) -> list[int]:
    """回流监控的候选 sku 列表，去重后保证首发票档在内。"""

    ids = list(dict.fromkeys(config.return_monitor_sku_ids or []))
    if config.sku_id > 0 and config.sku_id not in ids:
        ids.append(config.sku_id)
    return ids or [config.sku_id]


def monitor_target_refs(config: AppConfig) -> list[MonitorTargetConfig]:
    """合并旧同场次候选、主票档和显式目标，按完整身份去重。"""

    refs: dict[tuple[int, int, int], MonitorTargetConfig] = {}
    if config.project_id > 0 and config.screen_id > 0:
        for sku_id in monitor_sku_ids(config):
            if sku_id > 0:
                ref = MonitorTargetConfig(project_id=config.project_id, screen_id=config.screen_id, sku_id=sku_id)
                refs[ref.key] = ref
    for ref in config.return_monitor_targets:
        if ref.key not in refs:
            refs[ref.key] = ref
        else:
            # 重复项不改变优先顺序，但保留浏览器提供的展示名称。
            current = refs[ref.key]
            refs[ref.key] = current.model_copy(update={
                name: getattr(current, name) or getattr(ref, name)
                for name in ("project_name", "screen_name", "sku_name")
            })
    return list(refs.values())


def target_from_ref(ref: MonitorTargetConfig, project: ticket.Project, order: int = 0) -> TicketTarget:
    """用一次项目查询结果解析目标，票价和库存以响应为准。"""

    for screen in project.screens:
        if screen.screen_id != ref.screen_id:
            continue
        for sku in screen.skus:
            if sku.sku_id == ref.sku_id:
                return TicketTarget(
                    screen_id=screen.screen_id, sku_id=sku.sku_id, desc=sku.desc,
                    price=sku.price, sale_flag=sku.sale_flag, num=sku.num, order=order,
                    project_id=ref.project_id, project_name=project.name or ref.project_name,
                    screen_name=screen.name or ref.screen_name,
                )
    raise RuntimeError("未匹配到指定场次/票档，请重新加载演出并选择票档")


def find_target(
    config: AppConfig,
    project: ticket.Project,
    sku_id: int,
    order: int = 0,
) -> TicketTarget:
    ref = MonitorTargetConfig(project_id=config.project_id, screen_id=config.screen_id, sku_id=sku_id)
    return target_from_ref(ref, project, order)


def monitor_targets_from_project(config: AppConfig, project: ticket.Project) -> list[TicketTarget]:
    """只解析当前项目的候选；单个目标缺失不丢弃其他场次的结果。"""

    found: list[TicketTarget] = []
    for order, ref in enumerate(monitor_target_refs(config)):
        if ref.project_id != project.project_id:
            continue
        try:
            found.append(target_from_ref(ref, project, order))
        except RuntimeError:
            continue
    return found


def available_targets(config: AppConfig, targets: list[TicketTarget]) -> list[TicketTarget]:
    """筛出疑似可售的票档，库存多的优先，同库存按配置顺序。"""

    available = [target for target in targets if looks_available(config, target)]
    return sorted(available, key=lambda target: (-target.num, target.order))


def looks_available(config: AppConfig, target: TicketTarget) -> bool:
    text = target.sale_flag.strip()
    if any(word in text for word in _UNAVAILABLE_WORDS):
        return False
    if target.num >= config.count:
        return True
    if not text:
        return False
    return any(word in text for word in _AVAILABLE_WORDS)


def sku_looks_available(config: AppConfig, sku: ticket.TicketSku) -> bool:
    return looks_available(config, target_from_sku(config, sku, 0))


def format_stock_status(target: TicketTarget) -> str:
    sale_flag = target.sale_flag or "状态未知"
    label = " / ".join(part for part in (target.project_name, target.screen_name, target.desc) if part)
    return f"{label} {sale_flag} 库存提示 {target.num}"


def format_monitor_candidates(targets: list[TicketTarget]) -> str:
    if not targets:
        return "未找到回流候选票档"
    return "；".join(format_stock_status(target) for target in targets)
