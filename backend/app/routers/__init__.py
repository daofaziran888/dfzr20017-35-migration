"""业务路由汇总：所有模块共用一套资源路由，由领域服务完成分派。"""
from app.routers import business, funding_migration, resource

# 含多段路径的金额迁移/年报资金页路由必须先于通用资源路由注册，
# 避免 /api/{module}/{entry_id} 的动态匹配抢先（entry_id 为 int，本就不会误匹配）。
ROUTERS = [business, funding_migration, resource]
