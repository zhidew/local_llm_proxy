# local_llm_proxy

一个零依赖的 Python 代理，用来把 Codex 期待的 `/v1/responses` 接口转换成上游只支持 `/v1/chat/completions` 的 OpenAI 兼容接口。

现在项目提供两种入口：

- `server.py`
  适合命令行直接启动
- `app.py`
  适合桌面 GUI 可视化管理和后续打包成 Windows `.exe`

## 适用场景

- Codex 配置里必须使用 `wire_api = "responses"`
- 你的本地或自建 LLM 网关只支持 `/v1/chat/completions`
- 你希望尽量少改上游服务，只在中间加一层协议适配
- 你希望可视化查看当前路由到了哪个 LLM，并能直接排查问题

## 当前能力

- `POST /v1/responses`
- `GET /v1/responses/{id}`
- `GET /v1/responses/{id}/input_items`
- `GET /v1/models`
- 文本非流式返回
- 文本流式 SSE 返回
- function tool 定义透传
- function call / function_call_output 对话轮次衔接
- `previous_response_id` 的内存态会话拼接
- 基于 JSON 的多 LLM 桌面配置
- 路由命中记录与 debug 控制台

## 桌面版

启动桌面 GUI：

```powershell
python app.py
```

桌面版支持：

- 可视化查看服务状态、当前路由和当前模型
- 可视化编辑 `baseUrl`、`apiKey`、`modelId`
- 可视化编辑 `headers` JSON 和 `limits` JSON
- 开关 debug 模式
- 将全部配置保存为 JSON 文件

配置样例见 [proxy_config.example.json](/D:/DevProjects/local_llm_proxy/proxy_config.example.json)。

## 已知限制

- 只做内存存储，服务重启后 `previous_response_id` 会失效
- 重点兼容文本与 function calling；图片、音频、文件类输入目前只会降级成占位文本
- 对 Responses API 的高级字段只做了常见子集适配
- 如果上游 chat 接口对 OpenAI 兼容性较差，可能还要按你的提供商再补字段映射
- GUI 目前基于 `tkinter`，重点是稳定、轻依赖和易打包

## 启动

服务会先读取当前目录的 `.env`，再读取系统环境变量；如果同名变量同时存在，系统环境变量优先。

```powershell
python server.py
```

最简单的做法是先复制 `.env.example` 为 `.env`，然后改成你的实际上游地址。

可选环境变量：

- `PROXY_HOST`，默认 `127.0.0.1`
- `PROXY_PORT`，默认 `8765`
- `UPSTREAM_BASE_URL`，默认 `http://127.0.0.1:11434/v1`
- `UPSTREAM_CHAT_PATH`，默认 `/chat/completions`
- `UPSTREAM_MODELS_PATH`，默认 `/models`
- `UPSTREAM_API_KEY`，默认空；为空时会透传来访请求的 `Authorization`
- `DEFAULT_MODEL`，默认空；如果 Codex 请求里不带 `model`，会用这个值
- `REQUEST_TIMEOUT`，默认 `600`

## 多模型路由

代理现在支持按模型名路由到不同上游。规则是：

- 请求里带了 `model` 时，优先按 `ROUTE__<route_id>__MODELS` 里的模型名匹配
- 没匹配到时，回退到 `DEFAULT_ROUTE`
- 请求里没带 `model` 时，使用 `DEFAULT_MODEL`
- `GET /v1/models` 会返回当前 `.env` 里显式配置过的模型列表

`.env` 示例：

```dotenv
PROXY_HOST=127.0.0.1
PROXY_PORT=8765
REQUEST_TIMEOUT=600
DEFAULT_ROUTE=glm
DEFAULT_MODEL=GLM-4.7
DEBUG=true

ROUTE__glm__MODELS=GLM-4.7,glm-4.7
ROUTE__glm__BASE_URL=http://127.0.0.1:8001/v1
ROUTE__glm__CHAT_PATH=/chat/completions
ROUTE__glm__MODELS_PATH=/models
ROUTE__glm__API_KEY=
ROUTE__glm__HEADERS_JSON={"X-Proxy-Source":"codex"}
ROUTE__glm__LIMITS_JSON={"maxOutputTokens":8192,"requestTimeout":120}

ROUTE__qwen__MODELS=qwen2.5-coder:32b,qwen-coder
ROUTE__qwen__BASE_URL=http://127.0.0.1:11434/v1
ROUTE__qwen__CHAT_PATH=/chat/completions
ROUTE__qwen__MODELS_PATH=/models
ROUTE__qwen__API_KEY=
```

## Codex 配置示例

如果你让 Codex 连接这个代理，关键是 `base_url` 指向代理，但 `wire_api` 仍然保持 `responses`：

```toml
model = "qwen2.5-coder:32b"
model_provider = "local-proxy"

[model_providers.local-proxy]
name = "local-proxy"
base_url = "http://127.0.0.1:8765/v1"
wire_api = "responses"

[model_providers.local-proxy.env]
OPENAI_API_KEY = "dummy"
```

如果你的上游不校验 API Key，`OPENAI_API_KEY` 这里填任意字符串即可。

## 关于 Codex 切换模型

代理层已经支持“同一个 `/v1` 入口下按 `model` 路由到多个上游”，但 Codex 对自定义模型的切换能力本身是有限的。

更稳的做法是：

- 为不同模型准备不同的 Codex profile，分别指定 `model`
- 或者在启动 Codex 时显式传入目标模型

不建议指望 Codex 在当前会话里像通用 OpenAI 客户端那样“自动发现任意自定义模型并热切换”，这一点不是这个代理单方面就能完全补出来的。

## 关于 `Model metadata for 'GLM-4.7' not found`

这条 warning 一般不是代理转发失败，而是 Codex 本地没有内置这个模型的元数据。常见影响是：

- Codex 不能准确知道这个模型的 context window
- 自动压缩上下文时会更保守，或者只能走默认值

如果请求还能正常返回，这通常只是 warning，不是致命错误。

更稳的做法是在 Codex 配置里显式补上这个模型的上下文信息，例如：

```toml
model = "GLM-4.7"
model_provider = "local-proxy"
model_context_window = 128000
model_max_output_tokens = 8192
```

具体数值要按你实际接入的 GLM 服务能力来填。这个 warning 能否完全消失，还取决于 Codex 版本对自定义模型目录的支持情况；但即使不消失，只要对话可用，通常也不影响基本使用。

## 快速验证

非流式：

```powershell
$body = @{
  model = "qwen2.5-coder:32b"
  input = "用一句话介绍你自己"
} | ConvertTo-Json

Invoke-RestMethod `
  -Method Post `
  -Uri "http://127.0.0.1:8765/v1/responses" `
  -ContentType "application/json" `
  -Body $body
```

流式：

```powershell
$body = @{
  model = "qwen2.5-coder:32b"
  input = "写一句 hello"
  stream = $true
} | ConvertTo-Json

Invoke-WebRequest `
  -Method Post `
  -Uri "http://127.0.0.1:8765/v1/responses" `
  -ContentType "application/json" `
  -Body $body
```

## 打包成 EXE

桌面主入口是 `app.py`。如果本机已经安装 `PyInstaller`，可以直接执行：

```powershell
pyinstaller --noconfirm --onefile --windowed --name CodexLocalLLMProxy app.py
```

仓库里也放了一个 [build_exe.bat](/D:/DevProjects/local_llm_proxy/build_exe.bat) 便于 Windows 下直接打包。
