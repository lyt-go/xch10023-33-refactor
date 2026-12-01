"""业务路由汇总：所有模块共用一套资源路由，由领域服务完成分派。

凭证路由含 ``/{module}/scope-credentials`` 等字面量子路径，必须先于
``resource`` 的 ``/{module}/{entry_id}`` 动态路由注册，否则会被当成 entry_id。
"""
from app.routers import resource, scope

ROUTERS = [scope, resource]
