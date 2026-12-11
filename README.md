# Stephen

Stephen 是一个本地优先的个人 AI 助手。用户可以在终端 TUI、控制 CLI、回环 Web 控制台或企业微信中发起操作。运行时将个人记忆与项目记忆分开管理，并把模型费用、操作审批和外部工具的执行结果记入本地状态。

- **会话与控制**　TUI 支持流式回复、恢复会话和切换已授权的回复模型。CLI、Web 和企业微信复用控制命令的分类与预览逻辑。
- **双作用域记忆**　个人偏好随用户保存，项目记忆随项目保存。查看、修正、撤回和审批指纹经各自的 Store 读取对应记录。
- **有界执行**　Harness 按工具白名单、当前作用域和调用预算决定下一步。日历、邮件、任务和研究能力经显式注册后才可调用。

## 快速开始

以下命令从仓库根目录运行，使用 Windows PowerShell、Python 3.12+ 和 Node.js（含 npm）。v1.2 的验收版本是 Python 3.12.14。Python 依赖由 pip 安装，Node.js 用于运行仓库的测试脚本。

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -e ".[business,dev]"
Copy-Item .env.example .env
```

在 macOS 或 Linux 体验 Mock 时，用 `python3.12 -m venv .venv` 创建环境，执行 `source .venv/bin/activate`，再运行同一条 pip 安装命令和 `cp .env.example .env`。

直接体验离线 TUI 或单次命令行问答。两者读取仓库内的合成会话，不需要账户、模型密钥或业务数据库。

```powershell
stephen --mock
stephen --mock -p "你好"
python -m runtime.cli --help
```

TUI 中输入 `/model` 可查看当前会话可选的回复模型。若终端的中日韩字符宽度导致横幅错位，可用 `stephen --mock --banner minimal` 启动。

### 接入已有账户与渠道

- **TUI / CLI**　准备已有的 Harness SQLite 库、与当前 Windows 身份绑定的账户文件，以及获准使用的模型或工具。将下例中的文件名替换为自己的私有路径；第二条命令只读取当前模式。
- **模型配置**　按需在 `.env` 中取消对应模型项的注释并替换占位符。使用 `--models-env .env` 显式加载，或将模型配置存入 `%LOCALAPPDATA%\Stephen\models.env`。进程同名变量优先。需要受信指令的模型路径还要设置 `STEPHEN_ASSISTANT_ROOT`，指向仓库外含部署用 `ASSISTANT.md` 的绝对目录。真实预算路由须先登记凭据引用、有效授权和预算批次。配置项见 [.env.example](.env.example)。
- **Web**　运行 `python -m runtime.web.setup --binding <绑定文件>` 创建私有登录配置，再以 `python -m runtime.web --db <数据库> --config <登录配置>` 启动回环控制台。
- **企业微信与 Google**　将模板中列出的企业微信身份、回调参数和用户映射设置到监听进程环境。Gmail / Calendar 的本机 OAuth 流程读取 Google 客户端配置，访问令牌与刷新令牌由凭据层管理。Windows 部署使用当前账户的 DPAPI 存储。接入流程见 [企业微信渠道说明](runtime/conversation/WECOM.md)。

```powershell
stephen --db "<已有数据库>" --binding "<账户绑定文件>" --models-env .env
python -m runtime.cli --db "<已有数据库>" --binding "<账户绑定文件>" "当前模式"
```

## 架构概览

```text
stephen_tui/                      终端展示与 AgentSession 接口
runtime/
  cli/  web/                      控制入口、身份绑定与展示
  conversation/                   渠道装配、共享控制命令、企业微信
  scope/  memory/                 项目路由、项目与个人记忆 Store
  harness/                        决策循环、工具绑定、模型请求与调用
  core/model_dispatch.py          一次性派发资格与上下文
  credentials/  tool_adapters/    凭据传输、外部调用与副作用分类
  workflows/  database/           定时工作流、恢复与持久化
```

| 开发任务 | 从哪里开始 | 需要保留的边界 |
| --- | --- | --- |
| 新增模型请求 | `harness/model_requests.py`、`harness/llm_client.py` | Prompt、Schema、请求构造与序列化集中在前者。客户端以相同的完整请求字节估算预算，协调调用、截止时间和结算。 |
| 新增控制命令或交互分支 | `conversation/control_commands.py`、`scope/gateway.py` | 所有入口共享分类与预览。`ScopeGateway._interactive` 保留首个匹配的顺序，把业务处理委托给相应的领域模块。 |
| 调整记忆读取 | `memory/store.py`、`scope/store.py` | 预览和审批指纹使用两个 Store 的投影，保留撤回记录、历史版本和原有排序语义。 |
| 接入工具 | `harness/bindings.py`、`harness/service.py` | 绑定声明工具名额、组装参数并转换结果。循环保留授权、预算、在途状态与审批控制。 |
| 装配模型或传输 | `conversation/model_binding.py`、`core/model_dispatch.py` | 入口显式注入受预算约束的模型。客户端与 Broker 共用同一派发资格。 |

表中模块路径相对 `runtime/`。贡献前请阅读 [架构与开发规范](AGENTS.md)。

## 安全与工程护栏

- **预算与传输**　受控调用先持久化预算预留，再领取一次性派发资格；一次资格只允许一次对应的 Broker 传输。迟到回复不会再次结算，已知费用即使输出无效仍入账，未知费用保持未知。
- **授权与副作用**　工具未注册或对应授权已撤销时，上游调用次数为零。外部工具区分拒绝、已观察到的效果和未知写入；未知写入与重启时仍在途的工具均不自动重放。
- **审批与作用域**　控制预览产生零业务写入。确认时重新核对用户、作用域、目标与状态版本；重复确认最多执行一次。

## 测试与验证

在已激活的开发环境中运行。37 项特征测试覆盖请求字节与预算、TUI 直接代理、首个路由分支、交互与定时工具轨迹。64 项定向回归从冻结清单收集，夹具在临时目录生成合成 `ASSISTANT.md` 并阻止外部网络访问。

```powershell
$pytestArgs = '-B','-X','utf8','-m','pytest','-q','-p','no:cacheprovider','--import-mode=importlib','-o','consider_namespace_packages=true'

# 37 项特征测试
python @pytestArgs tests/runtime/test_model_request_baseline.py tests/tui/test_direct_proxy_baseline.py `
    tests/runtime/test_scope_routing_baseline.py tests/runtime/test_agent_boundary_baseline.py

# 64 项定向离线测试
python @pytestArgs -p tests.runtime.baseline_support -o usefixtures=synthetic_assistant `
    '@tests/runtime/fixtures/v1_2_existing64.txt'

# 单元测试示例：SQLite 快照与恢复
python -m unittest tests.runtime.test_database_snapshot

# TUI、Runtime 专项和两组安装版旅程
npm test
```

## 许可

项目代码采用 [MIT License](LICENSE)。第三方依赖各自适用其许可证。
