"""业务路由汇总：所有模块共用一套资源路由，由领域服务完成分派。"""
from __future__ import annotations

from app.routers import case_conflict, resource

# 固定前缀的专用路由必须排在通用 /api/{module} 资源路由之前，
# 否则 /api/feature/... 会被动态模块路径抢先匹配。
ROUTERS = [case_conflict, resource]
