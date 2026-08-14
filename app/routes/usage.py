"""API 路由：用量聚合 / 趋势 / 项目列表 / 项目预算。"""
from __future__ import annotations

from fastapi import APIRouter, Body
from fastapi.responses import JSONResponse

router = APIRouter()


@router.get("/api/usage/aggregate")
def api_usage_aggregate():
    """全池聚合容量：剩余总积分、已用总积分、可用 key 数。"""
    from dashboard import pool

    return {"ok": True, "aggregate": pool.get_aggregate()}


@router.get("/api/usage/trend")
def api_usage_trend(days: int = 7, source: str = "", project: str = ""):
    """按天聚合用量趋势（本地时区），days 1-90；source/project 非空时按来源/项目筛选。"""
    from dashboard import pool

    days = max(1, min(int(days), 90))
    return {"ok": True, "trend": pool.get_usage_trend(days, source.strip(), project.strip())}


@router.get("/api/projects")
def api_projects():
    """请求日志中出现过的项目 ID 列表（供面板项目筛选下拉）。"""
    from dashboard import pool

    return {"ok": True, "projects": pool.list_projects()}


@router.get("/api/projects/budgets")
def api_projects_budgets():
    """项目预算配置与当前用量状态（各项目是否超限）。

    配置源为 settings.project_budgets（project_id → {rpm, daily_credits}）；
    未配置预算的项目不返回（不受限）。
    """
    from dashboard import pool

    return {"ok": True, "budgets": pool.project_budgets_status()}


@router.post("/api/projects/budgets")
def api_projects_budgets_set(payload: dict = Body(...)):
    """保存项目预算配置（覆盖写入 settings.project_budgets）。

    body：{budgets: {project_id: {rpm: int, daily_credits: int}}}；
    传空对象 {} 表示清除全部项目预算（不限制）。
    """
    from dashboard import _api_cache
    from settings import save as save_settings
    from settings import validate_patch

    budgets = payload.get("budgets")
    if budgets is None:
        budgets = payload  # 兼容直接传 dict
    if not isinstance(budgets, dict):
        return JSONResponse(status_code=400, content={"ok": False, "error": "budgets must be a JSON object"})
    try:
        allowed = validate_patch({"project_budgets": budgets})
    except ValueError as e:
        return JSONResponse(status_code=400, content={"ok": False, "error": str(e)})
    s = save_settings(allowed)
    if "project_budgets" not in s:
        # settings 未声明该字段时 validate_patch 会白名单过滤 → 静默不保存；
        # 显式报错避免「保存成功但未生效」的假象（声明由 settings.py DEFAULTS 提供）
        return JSONResponse(status_code=400, content={
            "ok": False,
            "error": "project_budgets 配置项未启用（settings 未声明，保存被忽略）",
        })
    _api_cache.clear()
    return {"ok": True, "project_budgets": s.get("project_budgets") or {}}
