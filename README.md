# AuditQuery

面向具体业务场景的**本地可审计智能问答与问数工作台**：将业务文档（Markdown / TXT / PDF）与结构化数据（CSV / SQLite）放入同一工作区，让业务人员直接提问，获取可核对的数据结果、只读 SQL 与原文依据。

## 核心特点

- **双路线架构（共用一套可复用底座）**
  - **标准口径模式（路线 B，离线即可运行）**：通过 `semantic_model.json` 声明业务指标、维度、关联与默认过滤条件，编译 100% 参数化只读 SQL，杜绝口径漂移与自由 SQL 幻觉，并自动附带制度原文依据。
  - **自由分析模式（路线 A，接入任意 OpenAI 兼容模型）**：基于 Tool-Calling 的有界推理循环，自动组合文档检索、页级阅读、Schema 反射与多表只读 SQL（支持 `JOIN` / `GROUP BY` / `WITH`），支持跨源联合问答与主动澄清。
- **确定性只读安全门**：基于 SQLite C 层 `set_authorizer()`，放行安全多表查询，严格拦截写操作、DDL、`PRAGMA`、`ATTACH`、注释与多语句。
- **零重型框架、开箱即用**：基于 Python 3.12，无需向量数据库或独立数据库服务；支持浏览器内直接导入本地资料并热生效。

---

## 一、直接下载与启动

### 方式 1：Git 克隆（推荐）

```powershell
git clone https://github.com/Eveneve-night/auditquery.git
cd auditquery
python -m pip install -r requirements-product.txt
```

### 方式 2：直接下载 ZIP 压缩包

1. 打开仓库页面 `https://github.com/Eveneve-night/auditquery` → 点击 **Code → Download ZIP** 并解压。
2. 在解压后的文件夹内打开终端，安装依赖：

```powershell
python -m pip install -r requirements-product.txt
```

### 启动工作台（Windows PowerShell）

**方式 A：纯净空白启动（默认，零预置干扰信息，启动后在页面右上角导入你的本地资料）：**

```powershell
$env:PYTHONPATH = "src"
python -m backend.routes.web --port 8080
```

**方式 B：加载随附销售审计示例体验：**

```powershell
$env:PYTHONPATH = "src"
python -m backend.routes.web --scenario examples/sales_audit --port 8080
```

打开浏览器访问 `http://127.0.0.1:8080/` 即可使用。

**接入在线模型（解锁「自由分析」与自然语言语义解析，支持 OpenAI / 通义千问 / DeepSeek / 本地 Ollama 等兼容接口）：**

```powershell
$env:PYTHONPATH = "src"
$env:LLM_BASE_URL = "https://your-provider/v1"
$env:LLM_MODEL = "your-model-name"
$env:LLM_API_KEY = "your-api-key"
python -m backend.routes.web --scenario examples/sales_audit --port 8080 --online
```

> 命令行单次调用：
> ```powershell
> $env:PYTHONPATH = "src"
> python -m backend.routes.cli --scenario examples/sales_audit --route b --question "按地区统计净收入口径"
> ```

---

## 二、提供你自己的本地资料（两种入口）

### 入口 1：在网页中直接导入（推荐）

启动工作台后，点击页面右上角 **`+ 导入本地资料`**，直接选择本机文件即可热加载并立即查询：

- **数据文件**：`.csv`（自动推断整数/浮点/文本类型并建只读表）、`.sqlite` / `.sqlite3` / `.db`
- **文档资料**：`.md`、`.txt`、`.pdf`

> 如需把上传的文件隔离到独立工作目录而不改动仓库内样例，启动时加上 `--workspace D:\my-workspace`。

### 入口 2：按文件夹组织独立业务场景

新建任意目录（例如 `D:\my_scenario`），按以下结构放入资料：

```text
my_scenario/
├── data/                  # 放 1 个 .sqlite/.db 文件，或多个 .csv 文件
├── docs/                  # 放 .md / .txt / .pdf 制度与业务手册
└── semantic_model.json    # 可选：为「标准口径」模式定义指标、维度与表关联
```

然后指定 `--scenario` 启动：

```powershell
$env:PYTHONPATH = "src"
python -m backend.routes.web --scenario D:\my_scenario --port 8080
```

`semantic_model.json` 的完整写法可参考随附样例 [`examples/sales_audit/semantic_model.json`](examples/sales_audit/semantic_model.json)。

---

## 三、目录结构

| 目录 | 说明 |
|---|---|
| [`src/backend/core/`](src/backend/core/) | 场景无关可复用底座：只读 SQL/CSV 数据仓、文档检索与页级阅读、OpenAI 兼容 Tool-Calling 客户端 |
| [`src/backend/routes/`](src/backend/routes/) | 路线 A（`tool_agent.py`）、路线 B（`semantic_route.py`）、场景加载器（`scenario.py`）、CLI 与 Web 服务（`web.py`） |
| [`src/frontend/workbench/`](src/frontend/workbench/) | 面向真实业务场景的简约硬朗风格工作台前端 |
| [`examples/sales_audit/`](examples/sales_audit/) | 开箱即用的销售审计示例场景（CSV + 规则手册 + 语义模型） |
| [`src/backend/product/`](src/backend/product/) | 完整管理后台服务（认证/CSRF、加密凭据存储、文档生命周期） |
| [`tests/`](tests/) · [`tools/`](tools/) | 离线回归套件（`python tools/test_product.py`）与专项测试入口（`python tools/test_specialized.py`） |

---

## 四、运行测试

```powershell
python tools/test_product.py
python tools/test_specialized.py
```

项目自有代码采用 [MIT](LICENSE) 许可，第三方声明见 [`THIRD_PARTY_NOTICES.md`](THIRD_PARTY_NOTICES.md)。
