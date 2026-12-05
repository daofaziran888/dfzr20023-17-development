"""业务路由汇总：所有模块共用一套资源路由，外加跨模块与收购签认路由。"""
from app.routers import resource
from app.routers import cross_module
from app.routers import signoff

# 签认路由包含 /harvest/... 与 /sale_contract/... 的多段专用入口，
# 先于通用资源路由注册，避免动态段在个别路径上抢先匹配。
ROUTERS = [signoff, resource, cross_module]

# Export resource router for backward compatibility
router = resource.router
