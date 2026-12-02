
## 多用户 Web 工作台

多用户入口使用独立账号和 8 小时登录会话。多用户入口沿用现有对话与案件读取服务，只授予 Web 管理员案件查看权限，后台仅继续执行账本中已有授权的委派。旧委派的原身份须显式绑定有效管理员账号。

先在目标 PostgreSQL 应用 Alembic 迁移。部署环境沿用现有的数据库和模型客户端配置，包括 `RISK_DATABASE_URL`、`RISK_ALLOWED_MODEL_IDS` 和 `RISK_KNOWLEDGE_PROFILE`。已有报告下载需要相同的报告目录和来源工具配置，`RISK_REPORT_DIRECTORY` 使用绝对路径。

```powershell
cd backend
python -m pip install -e ".[database,recovery]"
alembic upgrade head
python -m risk_platform.web_accounts create analyst-admin --role admin
$env:RISK_WEB_ORIGIN = "http://localhost:3000"
python ../scripts/serve_local.py
```

另启终端，设置后端地址并运行前端。

```powershell
cd web
$env:RISK_API_URL = "http://127.0.0.1:8000"
npm install
npm run dev
```

用与 `RISK_WEB_ORIGIN` 完全一致的地址打开前端。生产部署使用 HTTPS 的 Web Origin，前端转发至私有后端地址。公开注册只创建普通用户。已有对话迁移时，由部署方核对所有权后，用 `create <username> --bind-actor <原 actor ID>` 建立账号。原对话及其审计身份保留。

账号运维命令使用 `python -m risk_platform.web_accounts <disable|reset-password|demote> <username>`。禁用和重置密码撤销全部会话。降权保留登录会话，后续案件请求按普通用户权限处理。
