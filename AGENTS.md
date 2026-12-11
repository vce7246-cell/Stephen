# AGENTS.md — Stephen 项目开发规则

本文件写给参与开发 Stephen 的 AI 编码 agent（Codex、Antigravity 等）。每次开始任务前都必须先读完。

## 开发参考

- 入口、安装与架构见 [README.md](README.md)。
- UI 视觉参考位于 `docs/references/`。`banner_preview.html` 是视觉原型，`banner_golden.txt` 是去色后的输出基线，`gen_banner_reference.py` 是参考生成器。

## 工作规则

- **保持现有交互约定**。遇到尚未约定的设计决策（新增 UI 元素、颜色、文案、快捷键等），先停下来列出 2～3 个选项，等产品负责人确认后再继续。不要自行发挥。
- **不修改设计数据**。以下内容如果你认为有问题，先提出来，不要直接改：
  - `assets/banner/mark.txt`
  - 主题色值
  - `docs/references/` 下的任何文件
- **一次只做一个阶段**。只实现当前指令要求的阶段，不顺手实现后续阶段的功能。
- **UI 与 agent 核心解耦**。UI 层只能依赖 `AgentSession` 接口，开发和测试统一使用 `MockAgentSession`。

## 风格禁止清单

- 不使用 emoji。
- 消息不加边框；圆角边框只用于输入框和对话框。
- 除语义色和主题强调色之外，不引入新颜色。
- 不使用 alternate screen（全屏模式）。
- 字符画只允许使用 `█ ▀ ▄`、figlet 字体自带的制表符和 ASCII。

## 核心目录与模块边界

| 边界 | 编码规则 |
| --- | --- |
| 模型请求 | `runtime/harness/model_requests.py` 定义业务 Prompt 和 Schema，负责纯请求构造与序列化。`runtime/harness/llm_client.py` 负责模型调用、截止时间、响应解析及结算。禁止在客户端硬编码业务 Prompt，或另行拼装负载估算预算。 |
| 记忆读取 | 个人记忆预览和审批指纹分别使用 `runtime/memory/store.py` 的 `MemoryStore.preview_row`、`control_revision_rows`。项目记忆使用 `runtime/scope/store.py` 的 `ScopeStore.memory_preview_row`、`memory_control_revision_rows`。CLI、Web 和审批层禁止直查记忆表。修改投影时保留列、筛选、排序、条数及事务语义，覆盖撤回记录和历史版本。 |
| 控制命令 | `runtime/conversation/control_commands.py` 统一提供 `command_kind` 和 `preview_control`。CLI 主模块保留兼容导出。`ScopeGateway`、`ControlApproval` 及各渠道的命令消费者直接使用共享模块，禁止从 `runtime.cli.__main__` 反向导入控制逻辑。 |
| 交互路由 | `runtime/scope/gateway.py` 的 `ScopeGateway._interactive` 显式保留匹配顺序，在原分支位置委托并短路返回。归档查询、项目记忆、模型授权、委派分别归同目录的 `archive_queries.py`、`project_memory.py`、`model_authorization.py`、`delegation.py`。新增业务处理放入相应领域模块或同级新模块。 |
| 工具循环 | `runtime/harness/bindings.py` 负责受信工具注册、名额声明、调用参数与结果展开。`runtime/harness/service.py` 的循环保留白名单、作用域复核、调用预算、在途状态和审批控制。禁止在循环中按工具名或具体 Python 类型分支。外部工具的授权与副作用分类由 `ExternalToolExecutor` 执行。 |
| 模型装配 | CLI、企业微信等入口在装配时通过 `runtime/conversation/model_binding.py` 的 `ConversationModelBinding` 显式注入受会话预算约束的模型。同一装配内共用源客户端的角色复用同一绑定。禁止跨模块用 `setattr` 改写传入的共享规划器或 `delegate`。 |
| 派发资格 | `runtime/core/model_dispatch.py` 持有 `ConversationDispatch` 和唯一的 `conversation_dispatch` ContextVar。模型客户端与 Broker 传输从此模块导入。禁止 `runtime/credentials/model_transport.py` 反向导入 `runtime.harness.llm_client`。 |

## 高频扩展的标准修改路径

1. **新增工具或能力时**，在领域模块实现 Capability，外部工具接入 `runtime/tool_adapters/`。在 `bindings.register_tools` 注册受信实现，再由入口装配传入 Harness。按 `ToolBinding.tool_ids` 顺序声明全部名额，用 `call_arguments`、`invoke` 适配调用，用 `outcomes`、`observation` 转换结果。需确认的动作走 `approval_actions`。用交互与定时用例核对 `call_id`、trace 次序和实际调用次数。
2. **新增模型请求或 Prompt 时**，在 `model_requests.py` 定义 Schema 和模板并接入 `build_request_body`。`LLMClient.complete_*` 传入同一 Schema 对象。发送与 `input_token_bound` 均复用 `serialize_request_body` 的完整请求字节，有 tokenizer 时用 `count(wire)`，否则用 `len(wire)`。在请求基线中断言消息顺序、响应格式、推理参数、发送字节与预算上界。
3. **新增控制命令或路由时**，控制命令在 `control_commands.py` 补分类和只读预览。新增交互分支在 `_interactive` 明确优先级，保留既有分支相对顺序并调用领域处理函数。用有待确认操作时收到新指令、项目模式下请求个人记忆等歧义输入，断言首个命中、作用域、回复、调用次数和状态变化。

## 关键不变量与红线

- 受控模型调用先持久化预算预留，再领取派发资格。一次资格只允许一次 Provider 派发和一次对应的 Broker 传输。超时后的迟到回复不得二次结算。输出无效但费用已知仍入账，未知费用保持未知。
- 未注册的工具不得调用 Provider。撤销工具或模型授权后，对应的上游调用次数必须为零。相同授权下 CLI 与企业微信的账本变化必须一致。研究能力在调用前占用搜索、读取两个工具名额。
- 写入效果未知时禁止重放。重启恢复发现工具仍在途时，同样禁止重放。
- 控制预览产生零业务写入。同一确认最多执行一次，目标或审批指纹变化后旧确认失效。

## 改动后的标准验证命令

从仓库根目录激活项目开发环境，用 PowerShell 运行以下命令。v1.2 基线使用 Python 3.12.14 和 pytest 8.4.2。`npm test` 复用当前 `PATH` 上的 `python`。

```powershell
$pytestArgs = '-B','-X','utf8','-m','pytest','-q','-p','no:cacheprovider','--import-mode=importlib','-o','consider_namespace_packages=true'

# 37 项离线特征测试
python @pytestArgs tests/runtime/test_model_request_baseline.py tests/tui/test_direct_proxy_baseline.py `
    tests/runtime/test_scope_routing_baseline.py tests/runtime/test_agent_boundary_baseline.py

# 64 项定向离线测试，按冻结清单逐项运行
python @pytestArgs -p tests.runtime.baseline_support -o usefixtures=synthetic_assistant `
    '@tests/runtime/fixtures/v1_2_existing64.txt'

# TUI、运行时专项和两条安装版旅程
npm test
```

`synthetic_assistant` 在临时目录创建仓库自带的合成 `ASSISTANT.md` 并阻止网络连接。保留 64 项命令中的夹具参数和清单路径的引号。

## 每个阶段完成时必须交付

1. 测试通过（`npm test`）。
2. 用 `scripts/snap.sh` 生成终端快照，验证 100 列和 40 列下的纯文本画面。公开快照前将工作目录和账户显示替换为合成值。
3. 检查相关 UI 测试与公开视觉参考，记录覆盖范围和观察到的差异。
4. 写一条 commit message 草稿。
