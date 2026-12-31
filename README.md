# QQPilot 接入（astrbot_plugin_qqpilot）

把 **QQPilot**（Windows）或 **QQPilotLinux-Next** 接入 [AstrBot](https://github.com/AstrBotDevs/AstrBot) 的平台适配器插件。

QQPilot 有两种接入方式，本插件都支持：

- **HTTP 模式**（默认）：插件启动一个 OpenAI 兼容的 HTTP 服务，QQPilot 主动把当前聊天窗口发过来。
- **WebSocket 模式**：QQPilot 自己启动 WebSocket 服务，插件作为客户端连上去，由 QQPilot 主动推送消息，插件再把回复发回去。

两种模式都把聊天记录转换成 AstrBot 消息事件，再把 AstrBot 的回复（文本、图片、音频、文件）还原成 QQPilot 能送达的形式。

- 支持 QQPilot 的 `/v1/chat/completions`（`stream` 为 `false` 时返回 JSON，为 `true` 时返回 SSE）
- 支持 QQPilot 的 WebSocket 模式（`NewMessage` 推送与 `SendMessage` 回发）
- 支持 AstrBot 的人格、模型、插件与工具链路
- 按聊天记录指纹去重，QQPilot 每次携带完整上下文也不会重复触发回复
- 可选调用 QQPilot 的两个辅助程序：`get_chat_name` 与 `UploadFiles`
- 辅助程序不存在、未启用或调用失败时自动回退到原有逻辑

> 需要 AstrBot **4.30.0 及以上**。

## 安装

1. 把本目录放到 `AstrBot/data/plugins/astrbot_plugin_qqpilot/`。
或者![alt text](image.png)
选择`astrbot_plugin_qqpilot.zip`
    >需要运行仓库根目录的`astrbot_plugin_qqpilot.exe`生成.
2. 重新加载 AstrBot 或插件。插件加载后，在 AstrBot WebUI 的 **消息平台** 中应能选择 **QQPilot**。
3. **重要**：在 WebUI 的「消息平台」里添加一个 **QQPilot** 平台实例并启用。它不连接外部服务，只负责给插件提供 AstrBot 消息事件队列；HTTP 服务由插件本体启动。
4. 在 AstrBot 的插件设置中打开「QQPilot 接入」，配置 HTTP 监听地址和端口（默认 `127.0.0.1:7749`）。
5. 在 QQPilot 里把服务器地址填为：

   ```text
   http://127.0.0.1:7749/v1
   ```

   QQPilot 的 `api_key` 留空即可；如果插件里填了「访问令牌」，这里必须填相同的值。`model` 可以随便填，插件会原样回显。

也可以直接访问健康检查确认服务状态：

```text
GET http://127.0.0.1:7749/health
```

`platform.available` 应为 `true`；否则说明 QQPilot 平台实例还没有添加或启用。

### WebSocket 模式

QQPilot 1.5.21+ 与 QQPilotLinux-Next 都支持 WebSocket 模式，这时 **QQPilot 是服务端**，插件作为客户端连上去。

1. 在 QQPilot 的「模型与接口」页把「服务器」选为 **WebSocket**（等价于 `config.ini` 里的 `server_url = websocket`），并**启用「无障碍树」**，否则 QQPilot 会报错退出。
2. 在插件设置里把「模式」改为 `websocket`，确认 `websocket.url` 指向 QQPilot 的监听地址（默认 `ws://127.0.0.1:8765`，对应 `config.ini` 的 `websocket_port`）。
3. **QQPilot 设置了 `api_key` 时**，还要把相同的值填进插件的 `websocket.api_key`（也可以用环境变量 `QQPILOT_LLM_API_KEY`）。QQPilot 的 WebSocket API（Malachite API v1.0.1+）会校验每个请求的 `authorization` 字段，密钥不一致时连接能建立、但一条消息也收不到。
4. 重新加载插件。日志出现 `Connected to the QQPilot WebSocket` 即表示连上；`/health` 的 `websocket.connected` 与 `websocket.authorized` 都为 `true`。

WebSocket 模式下的行为：

- QQPilot 会扫描未读会话，读取到消息后主动推送 `NewMessage`；插件把它转换成 AstrBot 消息事件，再把回复通过 `SendMessage` 发回该会话。
- 连接建立后插件会先发一条 `GetChatNames` 完成鉴权；只有鉴权通过的连接才会收到推送，之后的每个请求也都带上 `authorization`。
- 聊天名称由 QQPilot 直接给出，因此 **不再需要 `get_chat_name`** 做 OCR 归类，群聊会话 ID 也更稳定。
- QQPilot 不做去重，同一条消息可能连续推送多次，插件按消息指纹去重，只会触发一次回复。
- QQPilot 也会把它自己发出的消息推回来（`ownByMySelf`），插件会跳过它们，避免自问自答。
- WebSocket 模式下 **不使用 `UploadFiles` 辅助程序**：QQPilot 读完消息后会退出会话，辅助程序会把文件发到错误的会话。文件改为随 `SendMessage` 一起发送。

## QQPilot 程序目录（辅助程序，可选）

插件设置中有一项 **QQPilot 程序目录**。它应指向两个辅助程序所在的位置：

| 平台 | 建议设置的目录 | 目录内应有 |
|---|---|---|
| Windows QQPilot | QQPilot 的 `data` 目录（与 `config.ini` 同级） | `get_chat_name.exe` 或 `get_chat_name2.exe`、`UploadFiles.exe` |
| QQPilotLinux-Next | 仓库根目录 | `scripts/get_chat_name.sh`、`scripts/UploadFiles.sh` |

程序按以下顺序查找：配置目录本身 → 配置目录的 `data` 子目录 → 配置目录的 `scripts` 子目录。留空或目录里没有对应程序时，插件不会报错，而是自动回退。

Windows 的 `get_chat_name2.exe` 可以直接保留原名放在 `data` 目录中，也可以按 QQPilot 文档改名为 `get_chat_name.exe`；`UploadFiles.exe` 与 `config.ini` 一起放在该目录中。

> 1.5.21+ 的发布包不再自带 `UploadFiles.exe`（QQPilot 自己改用内置的 `uploadFile.dll` 上传），它仍然在 DLC 里，需要自己复制到 `data` 目录。命令行用法没有变化：`UploadFiles.exe <文件...>`，现在也支持直接传目录。

### get_chat_name：读取当前聊天名称

启用「用 get_chat_name 读取当前聊天名称」且找到程序时，插件会在处理 QQPilot 请求时调用它：

- **Windows get_chat_name v1**（Windows OCR，支持 `-l` / `-o`）：先执行 `get_chat_name.exe -l zh-Hans-CN -o <临时文件>`，读取输出文件；语言包不可用或没有结果时，再不带参数执行一次（使用系统默认 OCR 语言并从 stdout 读取）
- **Windows get_chat_name v2**（`get_chat_name2`，只支持 `-h`，不支持 `-o`）：结果只打印到 stdout；插件会先调用 `-h`，根据帮助文本区分 v1 / v2，再选择正确调用方式（v2 直接无参数执行并读取 stdout），不需要改名成 v1 或做额外配置
- **QQPilotLinux-Next**：调用 `scripts/get_chat_name.sh --json`，优先读取 JSON 中的 `name`，没有 JSON 时读取最后一行文本

插件会缓存识别出的程序类型以便后续请求直接调用，并拒绝 OCR 程序打印的“不存在配置文件，自动生成”等提示文本，避免把它误当成聊天名称。

得到的名称会作为会话归类依据：

- 末尾带 `(53)` / `（53）` 这类成员数，或有多个不同参与者时视为群聊
- 只有一个参与者且没有成员数时视为私聊
- 群聊的会话 ID 由聊天名称稳定生成，因此同一个群在多次请求中保持同一个 AstrBot 会话
- 名称末尾的成员数会被去掉，且不会因人数变化而新建会话

**回退**：程序未启用、找不到、超时、退出码非 0、没有输出或输出为空时，使用下面的历史归类方式。`get_chat_name` 会截屏并读取 QQ 窗口，需要 QQ 保持在前台并停留在目标聊天窗口上。

### UploadFiles：直接发送文件

启用「用 UploadFiles 直接发送文件附件」且找到程序时，AstrBot 回复中的文件（`File` 消息段，以及 `Video`）会立即交给 `UploadFiles` 发送到当前 QQ 聊天：

- Windows：`UploadFiles.exe <文件...>`
- Linux-Next：`scripts/UploadFiles.sh <文件...>`

**回退**：程序未启用、找不到、超时或退出码非 0 时，文件会放回 ChatCompletion 响应的 `files` 字段，由 QQPilot 自己处理。图片和音频仍走原生 `images` / `audios` 响应字段，不经过 `UploadFiles`。

> `UploadFiles` 会立即向当前聊天发送文件，可能早于文字回复；这是它的正常行为。目录中缺少程序或不想使用该行为时，关闭对应开关即可。

## 配置项

插件配置文件由 AstrBot 保存在 `data/config/astrbot_plugin_qqpilot_config.json`，也可以直接在 WebUI 插件设置中修改。

| 配置项 | 默认值 | 说明 |
|---|---|---|
| `qqpilot.qqpilot_dir` | 空 | QQPilot 程序目录（见上文） |
| `qqpilot.use_get_chat_name` | `true` | 启用 OCR 聊天名称；找不到程序时自动回退 |
| `qqpilot.use_upload_files` | `true` | 启用文件上传程序；找不到或失败时自动回退 |
| `qqpilot.helper_timeout_sec` | `90` | 单个辅助程序调用超时 |
| `connection.mode` | `http` | 接入模式：`http` 或 `websocket` |
| `websocket.url` | `ws://127.0.0.1:8765` | QQPilot 的 WebSocket 地址（仅 websocket 模式） |
| `websocket.api_key` | 空 | QQPilot 的 api_key；留空时也读环境变量 `QQPILOT_LLM_API_KEY` |
| `websocket.reconnect_sec` | `5` | 断线后的重连间隔 |
| `websocket.request_timeout_sec` | `60` | 等待 QQPilot 回复 `ok:true` 的超时 |
| `server.host` | `127.0.0.1` | HTTP 监听地址 |
| `server.port` | `7749` | HTTP 监听端口 |
| `server.auth_token` | 空 | Bearer 访问令牌（可选） |
| `server.max_body_mb` | `32` | 请求体大小上限 |
| `reply.total_timeout_sec` | `120` | 单次请求总等待时间 |
| `reply.idle_timeout_sec` | `15` | 收到回复后的空闲等待时间 |
| `conversation.single_user_as_private` | `true` | 历史归类回退：只有一个用户时视为私聊 |
| `conversation.overlap_threshold` | `0.1` | 历史归类回退：历史消息重合阈值 |
| `conversation.member_overlap_threshold` | `0.8` | 历史归类回退：参与者重合阈值 |
| `conversation.retention_days` | `0` | 会话记录保留天数，`0` 为永久 |
| `debug.log_requests` | `false` | 记录请求概况（不记录完整聊天内容） |

保存插件配置时 AstrBot 会热重载插件，HTTP 服务随之按新配置重启。

## 工作方式

1. QQPilot 发送 `POST /v1/chat/completions`，请求体中的 `messages` 包含可视聊天记录和图片。
2. 插件解析 `[time] [username] [content]` 条目，提取图片并生成消息指纹。
3. 如果启用了 `get_chat_name` 且程序可用，就先读取当前聊天名称；否则用历史消息重合与参与者判断会话。
4. 过滤掉已经处理过的消息；把本次请求中尚未处理的新消息合并成**一个** AstrBot 消息事件，只触发一次回复，避免 QQ 窗口里一次出现很多旧消息时逐条刷屏。
5. AstrBot 的完整消息管线处理该事件（唤醒、人格、LLM、工具、插件等）。
6. 插件收集 AstrBot 通过 `event.send()` 发出的回复，拼成 ChatCompletion 返回。多段文本用 `[[NEXT]]` 连接，QQPilot 会按它分条发送。

WebSocket 模式的流程：

1. 插件作为客户端连接 QQPilot 的 WebSocket 服务（默认 `ws://127.0.0.1:8765`），断开后自动重连。
2. QQPilot 扫描到未读会话后推送 `NewMessage`，其中带聊天名称与消息列表。
3. 插件跳过 `ownByMySelf` 的消息和已经处理过的消息，把剩下的新消息合并成一个 AstrBot 消息事件。
4. AstrBot 的完整消息管线处理该事件，插件收集回复。
5. 回复通过 `SendMessage` 发回该聊天：多段文本各自成为一条消息，图片、音频、文件随第一条消息一起发送。

### 会话归类回退

没有可用的 `get_chat_name` 时：

- 只有一个用户（`single_user_as_private=true`）按私聊处理，私聊 ID 由用户名稳定生成；
- 多个用户时，优先归入历史消息重合度 ≥ `overlap_threshold` 的群聊；
- 没有足够重合时，参与者重合度 ≥ `member_overlap_threshold` 且会话足够新也可归入已有群；
- 已处理消息按指纹全局去重，会话 ID 因 OCR 可用而改变时也不会重放旧消息。

### 附件响应格式

非流式响应里的附件如下，QQPilot 1.5.14+ 可直接读取：

```json
{
  "choices": [
    {
      "message": {
        "role": "assistant",
        "content": "回复文本",
        "images": [{ "type": "image_url", "image_url": { "url": "data:image/png;base64,..." } }],
        "audios": [{ "type": "audio_url", "audio_url": { "url": "data:audio/wav;base64,..." } }],
        "files": [{ "type": "file_url", "file_url": { "url": "data:application/pdf;base64,..." } }]
      }
    }
  ]
}
```

## 排障

| 现象 | 处理 |
|---|---|
| 「消息平台」里看不到 QQPilot | 确认插件已加载且目录中有最新的 `platform_adapter.py`；重载插件后刷新 WebUI。平台选择器依赖适配器的 `default_config_tmpl`，旧版本缺少它时不会显示 |
| 启动日志提示端口占用 | 修改 `server.port`，并同步修改 QQPilot 的服务器地址 |
| 请求返回 503「未找到已启用的 QQPilot 平台适配器」 | 在 AstrBot「消息平台」里添加并启用 **QQPilot** 平台实例 |
| `/health` 中 `helpers.get_chat_name.available` 为 `false` | 检查 `qqpilot_dir` 是否指向正确目录，以及程序文件名是否正确 |
| 一直等到超时后得到空回复 | AstrBot 没有产生回复：检查模型、人格、唤醒或日志；可查阅 `/health` 的 `store` 与 `active_requests` |
| QQPilot 收到 401 | 检查 `server.auth_token` 与 QQPilot 的 `api_key` 是否一致 |
| 群聊被拆成多个会话 | 确认 `get_chat_name` 能稳定返回相同标题；或关闭它后让历史归类回退接管（历史归类只在有足够重合时才能合并群） |
| WebSocket 模式连不上 | 确认 QQPilot 的「服务器」已选为 WebSocket 且启用了无障碍树；检查 `websocket.url` 的端口与 `config.ini` 的 `websocket_port` 是否一致；QQPilot 未启动时插件会按 `websocket.reconnect_sec` 持续重连 |
| WebSocket 连上了却收不到消息 | QQPilot 设置了 `api_key` 时，插件的 `websocket.api_key` 必须一致；日志里的 `QQPilot refused the WebSocket authorization` 就是密钥不匹配，`/health` 的 `websocket.authorized` 会是 `false` |
| WebSocket 模式下没有回复 | 查看日志里是否出现 `No enabled QQPilot platform adapter`；WebSocket 模式不会调用 `get_chat_name`，聊天名称直接来自 QQPilot |

`/health` 示例：

```json
{
  "status": "ok",
  "listen": { "host": "127.0.0.1", "port": 7749 },
  "platform": { "available": true, "id": "qqpilot", "name": "qqpilot" },
  "active_requests": 0,
  "store": { "conversations": 1, "messages": 1 },
  "helpers": {
    "directory": "C:\\...\\QQPilot\\data",
    "get_chat_name": { "available": true, "path": "..." },
    "upload_files": { "available": true, "path": "..." }
  }
}
```

## 限制

- 不支持主动消息：AstrBot 的主动推送需要平台适配器有对应的会话通道，本插件只处理等待中的 ChatCompletion 请求与 WebSocket 推送。
- QQPilot 请求里没有真实 QQ 群号和 QQ 用户号；会话 ID 来自 `get_chat_name` 标题或历史推断，用户 ID 来自昵称的稳定哈希。
- `get_chat_name` 依赖截屏与 OCR；`UploadFiles` 依赖当前 QQ 窗口。二者都需要 QQ 处于可操作状态。
- 纯图片且没有任何聊天文本条目的请求没有用户名，插件会跳过该条目（与参考适配器一致）。
- 聊天名称被 OCR 识别成不同写法时会新建群聊会话；历史归类回退也不会自动迁移旧会话。

## 测试

不依赖 AstrBot 的单元测试：

```powershell
python -m unittest discover -s tests -v
```

测试覆盖聊天记录解析、图片归属、响应附件结构、聊天名称优先归类、历史归类回退、全局去重与辅助程序查找。

## 打包

- `astrbot_plugin_qqpilot.SCX` 是 Self-Compression-Executable（SCX）的打包清单。
- `astrbot_plugin_qqpilot.exe` 是用 SCX 生成的自动压缩程序，保留在仓库根目录；运行它会在当前目录生成 `astrbot_plugin_qqpilot.zip`。
- 更新插件文件后重新运行 `astrbot_plugin_qqpilot.exe` 即可；修改清单后使用 `Self-Compression-Executable/SCX.exe astrbot_plugin_qqpilot.SCX` 重新生成 exe。

## 致谢

协议格式与会话归类的思路参考了 [QQPilotAdapterForMaiBot](https://github.com/QQPilotOrganization/QQPilotAdapterForMaiBot)（CC0）。本插件为 AstrBot 重新实现了平台事件接入、助手程序支持与附件回退。
