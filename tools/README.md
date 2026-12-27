# 开发与运维工具

- `test_product.py`：默认离线产品回归；从仓库根目录执行。
- `test_specialized.py`：已声明的专项套件入口（`visitor-rag`、`frontend-console`）；用 `--list` 查看分组与依赖，用 `--suite` 选择分组。缺前置条件时如实报 skipped 并返回非零退出码。

默认验证见[测试策略](../docs/product/TESTING.md)，实例备份工具见[部署指南](../infra/README.md)。
