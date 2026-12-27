# 源码导航

| 路径 | 职责 |
|---|---|
| `backend/core/` | 场景无关的可复用底座：只读 SQL/CSV 数据仓、文档检索与页级阅读、Tool-Calling 模型客户端 |
| `backend/routes/` | 基于底座搭建的路线 A（Tool-Calling 单智能体）、路线 B（语义层确定性指标问数）与场景加载器/CLI |
| `backend/product/` | 服务入口、管理员认证、会话、加密存储和文档生命周期 |
| `backend/api/` | API 与在线问答服务接线 |
| `backend/agent/` | 路由、澄清和循环预算 |
| `backend/nl2sql/` | SQL 候选校验与只读执行 |
| `backend/rag/` | PDF 解析、页级检索、证据对齐与摘录组织 |
| `backend/llm/` | 模型适配、网关、错误与用量账本 |
| `frontend/` | 产品管理界面、访客页面和离线演示 |

从 [产品服务入口](backend/product/server.py) 追踪调用关系，边界详见[架构](../docs/product/ARCHITECTURE.md)。修改 SQL 链前阅读[模块约定](backend/nl2sql/AGENTS.md)。
