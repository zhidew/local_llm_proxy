# local_llm_proxy

一个零依赖的 Python 代理，用来把 Codex 期待的 `/v1/responses` 接口转换成上游只支持 `/v1/chat/completions` 的 OpenAI 兼容接口。

## 适用场景

- Codex 配置里必须使用 `wire_api = "responses"`
- 你的本地或自建 LLM 网关只支持 `/v1/chat/completions`
- 你希望尽量少改上游服务，只在中间加一层协议适配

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

## 已知限制

- 只做内存存储，服务重启后 `previous_response_id` 会失效
- 重点兼容文本与 function calling；图片、音频、文件类输入目前只会降级成占位文本
- 对 Responses API 的高级字段只做了常见子集适配
- 如果上游 chat 接口对 OpenAI 兼容性较差，可能还要按你的提供商再补字段映射

## 启动

```powershell
$env:UPSTREAM_BASE_URL = "http://127.0.0.1:11434/v1"
$env:DEFAULT_MODEL = "qwen2.5-coder:32b"
python server.py
```

可选环境变量：

- `PROXY_HOST`，默认 `127.0.0.1`
- `PROXY_PORT`，默认 `8765`
- `UPSTREAM_BASE_URL`，默认 `http://127.0.0.1:11434/v1`
- `UPSTREAM_CHAT_PATH`，默认 `/chat/completions`
- `UPSTREAM_MODELS_PATH`，默认 `/models`
- `UPSTREAM_API_KEY`，默认空；为空时会透传来访请求的 `Authorization`
- `DEFAULT_MODEL`，默认空；如果 Codex 请求里不带 `model`，会用这个值
- `REQUEST_TIMEOUT`，默认 `600`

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
