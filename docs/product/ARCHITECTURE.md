# 架构与真实依赖

部署采用模块化单体，入口 `backend.product.server`，静态 UI 为 `src/frontend/d5-console`。离线演示由 D4DemoApplication 延迟装配；在线访客由 visitor_rag/build_rag_first_agent 串接文档检索和 visitor_sql/build_approved_sql_adapter。

SQL 链：api/online_sql_service → proposal、领域语义/Schema → SafetyGate → ReadonlyExecutor。固定 Chinook 领域仍是当前限制。模型没有数据库、文件或凭据直接权限。

product/auth、secret_store、document_store、visitor 负责身份、CSRF、加密凭据和生命周期。此前未接通的数据源空壳（data_sources Registry/Connector 占位）、评测框架（evaluation/semantics/schema_linking/document_processing）及历史竞赛脚本已按奥卡姆剃刀原则移除，后续将按场景需求以最小可行适配器方式重新接入。

公共接口和配置使用版本化契约。修改字段或行为时须明确兼容范围并补充回归。

外部凭据文件工具要求显式指定路径；产品的模型配置使用加密存储。

模型服务：ModelSettings 把配置与不透明 Key 作为独立用途的加密事务文档；ConfiguredProvider 在调用边界读取配置，OpenAICompatibleProvider 复用已有单次响应解析/账本，通过校验并固定 DNS 地址的传输连接配置主机。管理设置与连通测试后端强制 Auth/CSRF；不允许问答请求覆盖 endpoint。未知单价阻止发送。旧百炼密文首次配置时原子迁移并撤销旧槽。详见 [模型服务契约](MODEL-SERVICES.md)。SQL 安全门、只读执行、循环/预算未放宽；RAG 保持确定性摘录。

后续顺序：真实受控 Adapter → 授权快照与 Registry → HTTP/UI → 跨层验收。避免全仓换框架或过早拆服务。
