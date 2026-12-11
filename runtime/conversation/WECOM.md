# 企业微信渠道

Stephen 接收自建应用的单聊文本。入口校验回调签名并解密消息，核对 CorpID 和 AgentID，再将发送者映射到本地用户。未映射的发送者无法创建 Harness 会话。

## 配置回调

1. 在企业微信中创建自建应用，限定可见成员。将应用身份、回调 Token、EncodingAESKey 和发送者映射设置到监听进程的私有环境。变量名和 JSON 映射格式见[根目录配置模板](../../.env.example)。
2. 将自己的 HTTPS 入口（例如 `https://your-domain.example.com/wecom/callback`）的 GET 和 POST 转发到本机监听地址。GET 用于验证加密回显，POST 用于接收消息。开发监听器默认绑定 `127.0.0.1:8765`。
3. 在已安装业务依赖的环境中，使用已初始化并绑定到本地用户的数据库启动控制渠道。命令中的文件名应替换为部署自己的路径。

```powershell
python -m runtime.conversation.wecom_dev --db "<已有数据库>" --control-only
python -m runtime.conversation.wecom_dev --help
```

## 模型与工具

控制模式使用已授权的控制命令。启用模型或 Calendar、Gmail、研究能力时，按入口帮助指定对应模式、授权和预算。模型设置可通过 `--models-env` 显式加载。企业微信及 Google OAuth 的进程变量应留在私有启动环境中。

## 消息投递与隐私

回调先应答，再由后台任务发送用户可见的回复。SQLite 记录投递状态，重复回调不会再次调用 Agent。已进入发送或结果未知的投递不自动重放。不要记录带签名的回调 URL、密钥、消息内容或未脱敏的账号映射。随源码提供的服务首页与隐私页使用示例联系方式，部署者应按自己的实际服务配置。
