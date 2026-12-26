# API 参考

[返回项目首页](../README.md) · [套件接入指南](integration.md) · [环境地址](environments.md)

本文以当前 FastAPI 路由和 Pydantic schema 为准。只支持列出的 Chat Completions 子集，不是完整 OpenAI API 实现；未提供 Responses、Embeddings、语音、视频、图像生成、文件上传或 Batch 接口。

## 地址与身份

下表中的路径是后端逻辑路径。韩国演示环境的管理 API 需添加 `/pp-router/api` 前缀，登录为 `POST /pp-router/api/admin/v1/auth/login`。上海环境添加 `/api` 前缀。本地直连 4000 端口无需前缀。各环境的模型和内部开户 API 均使用表中路径。

| 接口族 | 身份 | 用途 |
|---|---|---|
| `/v1/*` | 应用 Bearer 密钥，通常 `ppk_` 前缀 | 当前密钥绑定的公司应用调用 |
| `/internal/v1/*` | 内部开户 Bearer 凭证，通常 `ppi_` 前缀 | 可信后台开户、授权、签发及撤销应用密钥 |
| `/admin/v1/*` | 管理员会话 Cookie；写操作还需 CSRF | 全平台管理 |
| `/health` | 无 | 数据库连通与供应商配置状态 |

前缀不是鉴权依据，服务器校验密钥哈希、类型、启停及有效期。内部开户凭证目前是跨公司的平台级能力，未细分公司 / 应用权限。管理员会话同样没有只读销售或运营角色。

管理员 `pp_admin` 与公司 `pp_admin` 分属 `admin_users`、`companies`，不存在“同名公司自动获得管理权限”的规则。创建公司、开通应用或发放应用密钥都不会创建管理员账号。当前没有客户后台登录或管理员账号管理 API；停用公司影响它的应用调用，不会停用独立的管理员账号。

Suite 生产使用 `pp_chat`、`pp_code`、`pp_sheets`。`pp_cad` 属于独立接入的 CAD。通用开户接口的 `application_id` 为管理员提供的数据库 ID。模型请求的归属由凭据确定。[应用目录](applications.md)

## 模型调用

### `GET /v1/models`

返回该应用密钥可访问、模型已启用且对应供应商凭证已配置的模型；有可用于自动选路的原始模型时加入 `auto`。返回的是 OpenAI 风格 `{ "object": "list", "data": [...] }`，不是供应商实时可用性探测，也不包含针对某一请求的全部能力过滤结果。

各条目除 `id/object/created/owned_by` 外，还提供扩展字段 `context_tokens`（总上下文上限）与 `max_output_tokens`（模型、当前授权和服务共同允许的输出上限）。当前默认分别为 256000 / 32000；`auto` 取当前目录中最保守的上限，便于客户端配置会话窗口。查询不会调用供应商模型。

### 公开别名（如 `pp-model`）

别名是一个对外模型名，背后按顺序列出若干已登记模型（部署）。授权的 `allowed_aliases` 列出它可调用的别名。

- `GET /v1/models` 把可用别名排在最前，`owned_by` 为 `pp`；至少有一个部署已启用且凭证已配置才列出。
- 调用别名时按部署顺序选第一个兼容的；可重试的上游失败换下一个部署重试一次。别名不走分类器。
- 返回体和每个 SSE 片段的 `model` 都是别名本身。逐层只保留标准字段：顶层 `id/object/created/model/choices/usage`，`choices` 内 `index/message/delta/finish_reason`，消息内 `role/content/tool_calls`，`usage` 内 `prompt_tokens/completion_tokens/total_tokens`；供应商附加字段（如 `system_fingerprint`、`logprobs`、`reasoning_content`、缓存计数）一律去掉。
- `GET /v1/models` 只列出该公司驻留设置允许、至少一个部署可用的别名。
- 别名设置了 `identity_prompt` 时，网关把它作为第一条 system 消息加在调用方消息之前。
- 授权 `expose_raw_models=false` 时，该授权只能看到和调用别名；原始模型 ID 与 `auto` 一律返回 `model_unavailable`。默认 true，即现有授权行为不变。
- 请求记录中 `requested_model` 为别名、`actual_model` 为实际部署，`routing.alias` 记录别名。

### 内容安全（`PP_SAFETY=required` 时）

- **输入**：在任何模型（包括路由分类器）看到文本之前检查调用方提供的全部文本：所有角色（system / developer / user / assistant / tool）的内容、assistant 的 `reasoning_content` 与工具调用参数、工具定义的说明与参数。先查关键词（全半角、大小写、空格与符号归一，并解开 `\uXXXX` 转义后匹配），再调用内容安全服务；已通过的历史消息只记哈希，不在后续轮次重复送检。拦截返回 400 `content_blocked`，`message` 为按用户语言给出的固定拒答语，不说明命中哪条规则。
- **图片**：文本审核无法检查图片，默认拒绝（400 `images_not_screened`）；`PP_SAFETY_IMAGES=allow` 才放行。
- **流式输出**：正文、推理内容与工具调用参数一起按句（句末标点，或约 80 个汉字 / 160 个字符）缓存，连同前两段检查通过后才发出；命中时停止上游，发出一段拒答语、`finish_reason: "content_filter"`，再发 `[DONE]`。代码块与正文同样检查。
- **非流式输出**：整段（正文、推理内容、工具调用参数）检查；命中时 `choices` 替换为拒答语，`finish_reason` 为 `content_filter`，HTTP 仍为 200。
- **内容安全服务故障**：默认（`PP_SAFETY_ON_OUTAGE=block`）返回 503 `safety_unavailable` 与 `Retry-After: 5`，流中途故障则发出同一错误；不计入暂停次数。
- **记录**：每次拦截、服务故障或故障放行写一条 `safety_events`（action 为 blocked / unavailable / degraded）：方向、来源（keyword / classifier / outage）、类别、分数、关键词库版本，不保存提示词或回答原文。被拦截的请求状态为 `blocked`。
- **暂停**：默认按 API 密钥计数；授权 `trust_end_user=true`（调用方传入经核实的用户 ID，如 Suite）时按 `user` 计数，因此随意更换 `user` 不能绕过。连续 3 次或 24 小时内 10 次拦截后暂停 24 小时，期间返回 403 `account_suspended` 与 `Retry-After`；暂停期间的拒绝不会打断计数。

### Gemini Neon

网关通过 [Gemini Developer API 的 OpenAI 兼容接口](https://ai.google.dev/gemini-api/docs/openai) 调用 [Gemini 4 Neon](https://ai.google.dev/gemini-api/docs/models/gemini-4-neon)。客户端沿用 Router 的应用密钥、`/v1/chat/completions` 和流式协议。供应商 Key 仅部署在后端。

- 首次配置后登记为停用的 C 类模型，允许地区为空。管理员须配置允许地区、启用模型并明确授权。公司必须允许境外处理，且用户所在国家或地区在允许列表内。详见[部署步骤](../deploy/README.md#gemini-neon)。
- 显式指定 `"model":"gemini-4-neon"`，或使用明确包含此部署且已获授权的别名。自动路由、默认授权、分类器和自动降级均不含 Neon。
- `/health` 中的 `providers.gemini` 只表示已配置凭证。上游余额不足时网关返回 HTTP 502 和 `upstream_payment_required`，不重试，不估算用量。
- Neon 的兼容接口有时只在 `total_tokens` 中包含推理用量。工具由客户端执行。按 [Google 对总量的定义](https://ai.google.dev/api/generate-content#UsageMetadata)，月报输出量为总量减输入量，包含推理。响应中的 `usage` 和调用记录中的 `raw_usage` 保留上游计数。没有单独返回推理明细时，`reasoning_tokens` 留空。

#### 韩国演示模式

韩国演示环境设置 `PP_SAFETY=off`，Router 不调用腾讯云内容审核或本地关键词检查，使用 Google 接口的默认行为。Neon 仅供公司资料为 `KR`、允许境外处理且有明确地区和模型授权的韩国测试用户使用。网关根据公司资料判断，无法核实请求方的实际位置。支持文本、图片、JSON、流式响应和工具调用。

### 新加坡部署（provider `sg`）

- 经 CCN 专线以 mTLS 访问 sg-gateway；未配置 `PP_SG_API_BASE` 时 `sg` 视为未配置，相关部署被跳过。
- 每隔 `PP_SG_HEALTH_SECONDS` 读取 `/health`（`{"pools":{"<模型>":{"healthy":true,"queue":0,...}}}`）；未在报告中、`healthy=false` 或排队超过 `PP_SG_MAX_QUEUE` 的池在选路时直接跳过，不先等待超时。
- sg-gateway 返回 502/503/504 视为可重试，换同一别名的下一个部署。
- `sg` 模型不接受 thinking / reasoning_effort（开源权重无此开关）；带这些参数的请求不会路由到 `sg`。
- `GET /health` 的 `providers` 增加 `sg` 项（仅表示已配置）。

### 数据驻留与模型类别

每个模型有一个类别，每家公司有驻留设置与国家；网关在选模型之前按下表排除不允许的模型，分类器也受同样约束（它会看到用户文本）。

| 模型类别 | 含义 | 可服务的公司 |
|---|---|---|
| `D` | 已在境内备案的国内模型（默认） | 所有公司 |
| `A` | 自部署的开源权重（如新加坡推理） | 驻留为 `allow_sg` 的公司 |
| `B` | 已书面许可服务所列国家的境外供应商 API | `allow_sg`，且公司国家在 `permitted_countries` 中 |
| `C` | 条款不允许服务中国的境外供应商 API | `allow_sg`，公司国家在列表中，且永远不服务国家为 `CN` 的公司 |

公司驻留 `cn_only`（默认）只用 `D` 类模型。显式请求被排除的原始模型返回 `model_unavailable`；别名会跳过被排除的部署，全部排除时返回 `no_eligible_model`。`routing` 记录中写入 `residency` 与实际所选模型的 `access_class`。现有公司与模型的默认值（`cn_only` / `CN` / `D`）不改变任何现有行为。

### `POST /v1/chat/completions`

请求 JSON，未知顶层字段被拒绝。可选参数省略时由网关或供应商使用默认值。

| 字段 | 当前约束 |
|---|---|
| `model` | 必填；`auto` 或已登记的模型 ID |
| `messages` | 必填；1–200 条消息 |
| `stream` | 默认 `false` |
| `stream_options.include_usage` | 默认 `false`；只允许与 `stream=true` 一起使用 |
| `n` | 仅 `1` |
| `max_tokens` / `max_completion_tokens` | 二选一，整数 1–32000；还须满足授权和模型上限，超限拒绝；均省略则使用授权上限 |
| `temperature` | 0–2；最终适用性取决于模型 / 模式 |
| `top_p` | 大于 0 且不超过 1 |
| `stop` | 字符串或 1–16 个字符串组成的数组 |
| `tools` | 1–64 个 function 工具；名称唯一，参数需为合法 JSON Schema |
| `tool_choice` | `auto`、`none`、`required` 或指定 function；除 `none` 外需提供 tools |
| `response_format` | `text`、`json_object` 或带 `json_schema` 的 `json_schema` |
| `reasoning_effort` | `none/minimal/low/medium/high/xhigh/max`；受下面的模型规则限制 |
| `thinking` | DeepSeek 扩展：`{"type":"enabled"}` / `{"type":"disabled"}`；SDK 可通过 `extra_body` 传递 |
| `user` | 可选匿名化用户标识，最多 128 字符；用于公司范围内哈希归因，不作为鉴权或会话 ID |

请求头 `X-Trace-ID` 可选，1–128 个字符，允许字母、数字、`_`、`.`、`:`、`-`。它不提供幂等或去重功能。不要把姓名、邮箱或完整业务内容塞进 trace。

消息 `role` 支持 `system/developer/user/assistant/tool`，`developer` 转发上游时映射为 `system`。`content` 可为文本；`user` / `tool` 可使用文本与图片的 content 数组。`tool` 必须带 `tool_call_id`。assistant 工具调用消息可使用 `content=null`，并保留 `tool_calls` 和 `reasoning_content`。

文本与图片混合示例：

```json
{
  "model": "auto",
  "messages": [{
    "role": "user",
    "content": [
      {"type": "text", "text": "请描述这张图片。"},
      {"type": "image_url", "image_url": {"url": "https://images.example.com/sample.png", "detail": "auto"}}
    ]
  }],
  "max_tokens": 256
}
```

示例图片地址是占位地址，运行时替换为供应商可访问的图片。也可使用 `data:image/png;base64,...`；省略号不是有效图片。内联 MIME 支持 PNG / JPEG / WebP / GIF，单张解码后最多 5 MiB，总图片数最多 8，总请求体最多 20 MiB。HTTPS URL 不允许用户名密码、localhost、`.local` 主机或显式私有 IP。网关不下载 URL、不附带图片访问认证；还需满足供应商实际图像限制。

### 输出与总上下文上限

所有产品当前统一默认输出 **32000**、总上下文 **256000**。总上下文包含输入和预留输出，并不是输入 256000 后还能再输出 32000。客户端可以请求更低输出；超过 32000 的值返回 HTTP 400 `invalid_request`，不会调用上游。授权或模型上限更低时，超出该上限的模型会被过滤；无合格候选则拒绝，不自动缩小请求值。标准响应 `usage` 仍是实际用量，不是预留额度。

网关在选路和调用前进行保守检查：输入文本 / 推理续接按 UTF-8 字节数计，计入工具定义、工具调用、格式、消息开销，并为每张图片预留 80000，再加上有效输出上限。这不是供应商精确 token 数；实际可接受内容可能小于名义窗口，多张图片也可能先触发上下文限制。该估计只用于保护调用，不记入确认用量。输入过长时拒绝，不裁剪消息或丢弃图片；客户端需缩短内容或压缩历史。

### 模型与模式约束

以下为本项目当前登记与适配行为，不代表供应商未来目录或对所有模型的承诺：

| 模型 | 图片 | 工具 | JSON Object | 严格 JSON Schema | 默认模式 |
|---|---|---|---|---|---|
| `deepseek-flash` | 支持 | 支持 | 支持 | 不支持 | 关闭思考 |
| `deepseek-v4-pro` | 不支持 | 支持 | 支持 | 不支持 | 开启思考；强制工具选择时另受模式规则约束 |
| `kimi-k3.1-pro` | 支持 | 支持 | 支持 | 支持 | 始终推理，默认 `reasoning_effort=low` |
| `gemini-4-neon` | 支持 | 支持 | 支持 | 受上游 schema 子集限制 | 省略时使用上游默认值。接受 `low/medium/high/xhigh`，不接受 `thinking` |

- Neon 支持文本、SSE 和 JSON 输出。启用全局审核后图片受 `PP_SAFETY_IMAGES` 限制。可使用 OpenAI 格式的 `tools`、`tool_choice` 和并行工具调用。客户端只执行已授权的工具，并按调用 ID 返回结果。
- 进行中的 Gemini 工具步骤由网关保存并回填 [Google 签名](https://aistudio.google.com/docs/thought-signatures?generate-content=true#openai)。请在 24 小时内用相同应用密钥、相同 `user`（如有）和原始调用 ID、函数名续接。保持每个步骤的调用分组和顺序。流式调用提供标准 `index` 和 `finish_reason=tool_calls`。
- 一轮工具操作完成后可以切换模型。保留已授权的 assistant 工具调用及其对应的 tool 结果，在其后追加新用户消息。此前已完成的轮次无须 Google 签名。签名只回传给 Google。发送给 Gemini 时会移除其他模型的推理字段。
- 使用腾讯公益推理平台时，`deepseek-flash` 对应上游 `deepseek-v4.1-flash`，`deepseek-v4-pro` 仅在官方上游可用。
- DeepSeek 官方上游可用 `reasoning_effort=none` 关闭思考。`minimal→low`，`medium/xhigh→high`。同时传 thinking 和 effort 时不得冲突。腾讯上游的实际推理由平台控制，请求关闭思考时仍可能计入推理 token。
- Kimi 不接受 `thinking` 或 `reasoning_effort=none`；模式归一化后使用 `low/high/max`。
- Kimi 支持 `tool_choice=required`，当前不支持指定单个函数的强制选择。
- DeepSeek 强制工具选择只允许非思考模式；`tools[].function.strict=true` 所需的独立 beta 端点不在当前接入范围内。
- 图片、工具、格式、输出上限、模式或保守上下文检查不兼容，会使该模型被候选过滤。显式模型因此可能统一返回 `model_unavailable`。
- 工具绑定存在时，续接必须保持原模型和模式。请求中显式改模式会被拒绝。

严格 JSON 输出示例：

```json
{
  "model": "auto",
  "messages": [{"role": "user", "content": "返回一个 JSON 对象，ok 为 true。"}],
  "max_tokens": 256,
  "response_format": {
    "type": "json_schema",
    "json_schema": {
      "name": "result",
      "strict": true,
      "schema": {
        "type": "object",
        "properties": {"ok": {"type": "boolean"}},
        "required": ["ok"],
        "additionalProperties": false
      }
    }
  }
}
```

### 响应与 SSE

普通响应保留 Chat Completions 的 `choices`、`usage` 等字段，`model` 为实际执行模型，`id` 为 `chatcmpl-<网关请求ID>`。响应头 `X-Request-ID` 为不带 `chatcmpl-` 前缀的网关请求 ID。标准 `usage` 只对应最后一次执行调用，不包含分类或其他尝试。

流式使用 `text/event-stream`、标准 `data: {chunk}` 和正常完成时的 `data: [DONE]`。等待期间可能有 `: heartbeat` SSE 注释，需要忽略。请求包含 `include_usage=true` 且取得 usage 时，网关在末尾输出 `choices=[]` 的用量 chunk。`reasoning_content` 为保留的扩展字段，不会拼成最终回答。

流已开始后无法修改 HTTP 状态码；中途失败会发送含 `error` 的 SSE 数据并结束，不保证出现 `[DONE]`。客户端需要检查流异常与完整结束，不能仅看 HTTP 200。断开或异常会保存相应取消 / 失败状态；缺失 usage 单独标记为未知用量，成功请求也可能出现未知用量。

## 内部开户 API

以下示例响应只列核心字段，ID 为示意值。创建成功当前返回 HTTP **200**，不是 201。所有写入均记录审计；未提供任何公开匿名注册接口。

### Suite 企业授权同步

`PUT /internal/v1/suite/companies/{code}` 供 Suite 平台使用，需要内部开户 Bearer 凭据。公司编号长 1–64 位，首位为小写字母或数字，其余可含小写字母、数字和连字符。请求体包含公司名称 `name`、是否启用 `enabled` 和对象 `grants`。`grants` 的键是已开通的 `pp_chat`、`pp_code` 或 `pp_sheets`，值是对应生产调用密钥的 SHA-256（64 位小写十六进制）。

一次提交该公司需要启用的完整产品清单，缺少的产品会停用。用相同内容重试可安全收敛到相同授权状态。成功返回 `id`、`code` 和 `enabled`。公司身份冲突、已撤销或属于其他授权的密钥、尚未登记的产品会返回 `409`。变更保留历史 token 记录。企业成员、席位以及员工改密在 Suite 处理。[接口实现](../pprouter/admin.py)

### 公司

`POST /internal/v1/companies`

```json
{"code":"example_customer","name":"示例客户公司","external_id":"pp-org-example-001"}
```

| 字段 | 约束 |
|---|---|
| `code` | 必填，1–64 位字母、数字、下划线或连字符；唯一 |
| `name` | 必填，1–160 字符 |
| `external_id` | 可选，1–160 字符；全局唯一，建议使用 PP 统一公司 ID |

```json
{"id":"company_id_from_server","code":"example_customer","name":"示例客户公司","external_id":"pp-org-example-001","enabled":true}
```

相同 `external_id` 返回已有公司，不修改名称、代码、启停状态。未提供 external_id 时重复 code 会冲突。当前公司更新只支持启停，不支持改名或修改外部 ID。

`PATCH /internal/v1/companies/{id}`：`{"enabled":false}` 或 `{"enabled":true}`。停用影响该公司所有应用的新请求，不会删除数据或保证中止已在执行的请求。

### 应用授权

选择已经登记的产品并取得应用 ID。路由策略中的 `agent`、`vision` 等仍表示任务分类。[应用目录](applications.md)

`POST /internal/v1/grants`：`company_id` 和 `application_id` 必填，其他字段见下表。示例显式指定完整策略，便于审阅：

```json
{
  "company_id": "company_id_from_server",
  "application_id": "application_id_provided_by_pp",
  "enabled": true,
  "allowed_models": ["deepseek-flash", "deepseek-v4-pro", "kimi-k3.1-pro"],
  "rpm": 60,
  "concurrency": 4,
  "max_output_tokens": 32000,
  "allowed_aliases": [],
  "expose_raw_models": true,
  "trust_end_user": false,
  "policy": {
    "classifier_model": "deepseek-flash",
    "default_model": "deepseek-flash",
    "fallback_order": ["deepseek-flash", "kimi-k3.1-pro", "deepseek-v4-pro"],
    "task_routes": {
      "general": "deepseek-flash",
      "reasoning": "deepseek-v4-pro",
      "coding": "kimi-k3.1-pro",
      "agent": "kimi-k3.1-pro",
      "vision": "kimi-k3.1-pro",
      "structured": "kimi-k3.1-pro"
    }
  }
}
```

| 字段 | 当前约束 / 默认 |
|---|---|
| `enabled` | 默认 `true` |
| `allowed_models` | 1–4 项，默认三种国内模型。可额外授权 `gemini-4-neon`，自动路由策略仍使用原三种模型 |
| `rpm` | 1–10000；默认 60，按授权计的滚动 60 秒窗口 |
| `concurrency` | 1–128；默认 4，还受全局并发上限限制 |
| `max_output_tokens` | 256–32000；默认 32000；调用时可选择更低值 |
| `policy.classifier_model` | 当前只能为 `deepseek-flash`；未授权 / 不可用时不能调用分类器 |
| `policy.default_model` | 必须在 allowed_models 中，作为合格候选优先顺序的一部分 |
| `policy.fallback_order` | 1–3 个已登记模型；只有满足本次权限与能力约束的模型才可使用 |
| `policy.task_routes` | 六种已知任务类别的模型偏好，传给分类器，非强制映射 |

返回授权对象，其 `id` 即 `grant_id`，并带 `policy_version`。同一公司 + 应用重复创建返回原对象，**不覆盖配置**。

`PUT /internal/v1/grants/{id}` 使用完整授权设置，**不包含 company_id / application_id**。每次更新递增策略版本。此接口不是部分 PATCH：省略的设置会回到 schema 默认值。更新启停、模型或限额时应提交希望保留的完整配置。当前内部 API 不提供 GET 查询授权列表，调用方需保存返回配置，或由管理员核对。

上面的策略是显式示例，不是承诺所有创建路径的默认顺序相同。API 默认 `fallback_order` 为 Flash → V4 Pro → Kimi；初始化演示策略为 Flash → Kimi → V4 Pro。实际以授权返回值为准。

### 密钥

`POST /internal/v1/keys`

```json
{"grant_id":"grant_id_from_server","name":"example-customer-support-prod","environment":"production","expires_at":null}
```

- 内部开户接口必须提供有效 `grant_id`，不能签发新的内部开户凭证。
- `name` 长度 1–80；`environment` 为 1–32 位字母、数字、下划线或连字符，默认 `local`。
- `expires_at` 为将来的 Unix 时间戳，单位**秒**；`null` 表示未设置到期时间，不是毫秒时间戳。
- 返回 `id`、`kind`、`grant_id`、`environment`、`prefix`、状态等，以及仅此时可见的 `secret`。保存 `id` 和 `secret`，不能从 prefix 还原密钥。
- 此操作不幂等；内部接口没有 rotate，管理员才有 rotate 操作。

`POST /internal/v1/keys/{id}/revoke` 无需请求体，返回 `{"ok":true}`。可重复撤销应用密钥；不能借此撤销内部开户凭证。没有“找回原密钥”或重新启用已撤销密钥接口。

## 管理 API 索引

均以 `/admin/v1` 为逻辑前缀；服务器实际 URL 添加 `/api`。全部管理操作均为平台范围，不是公司自助接口。

| 方法与后缀 | 作用 / 请求 |
|---|---|
| `POST /auth/login` | `{"username":"...","password":"..."}`；返回 username、csrf_token 并设置 HttpOnly 会话 Cookie |
| `GET /auth/me` | 当前管理员与 csrf_token |
| `POST /auth/logout` | 删除当前会话 |
| `GET /companies` | 公司列表 |
| `POST /companies`、`PATCH /companies/{id}` | 同内部公司的创建与启停规则 |
| `GET /applications` | 共享应用目录 |
| `POST /applications` | code、name、可选 description（最多 2000 字符） |
| `PATCH /applications/{id}` | `{"enabled":false}` / true；影响所有公司该应用的新调用 |
| `GET /grants` | 公司应用授权列表 |
| `POST /grants`、`PUT /grants/{id}` | 同内部授权创建与完整更新规则 |
| `GET /keys` | 凭证元数据；不返回 secret 或哈希 |
| `POST /keys` | 同密钥签发；管理员省略 grant_id / 传 null 时可签发内部开户凭证 |
| `POST /keys/{id}/revoke` | 管理员可撤销两类凭证 |
| `POST /keys/{id}/rotate` | 原子撤销旧钥并返回新 secret；保留归属、环境和原有效期 |
| `GET /models` | 模型能力、启停及凭证配置状态 |
| `PATCH /models/{id}` | 模型启停，仅接受 enabled |
| `PUT /models/{id}/access` | `{"access_class":"A|B|C|D","permitted_countries":["SG"]}`；国家用两位大写代码或 `*`；`C` 类不得包含 `CN` 或 `*`；写入审计（前后值） |
| `PUT /companies/{id}/residency` | `{"residency":"cn_only|allow_sg","country":"CN"}`；合规设置，仅管理员可改，对 Suite 管理的公司同样有效；写入审计（前后值） |
| `PUT /models/{id}/sg` | 登记或更新一个新加坡部署（`provider=sg`）：`id` 即 sg-gateway 上的服务模型名；可选 `vision`、`tools`、`formats`、`context_tokens`、`max_output_tokens`。新登记的默认 `access_class=A`、`enabled=false`，需再用 `PATCH /models/{id}` 启用。原始 ID 不在授权的 `allowed_models` 中，只能经别名调用 |
| `GET /aliases` | 公开别名列表 |
| `PUT /aliases/{id}` | 创建或整体更新别名：`deployments`（1–8 个不重复的已登记模型 ID，按优先顺序）、可选 `description`、`enabled`、`identity_prompt`（最多 2000 字符）。名称为小写字母、数字与 `-`，不能是 `auto` 或已有模型 ID；写入审计 |
| `GET /requests` | 支持 company_id、application_id、status、offset；按时间倒序，每页最多 50 条 |
| `GET /requests/{id}` | 单个请求及其 attempts、路由决策、状态、用量和诊断字段 |
| `GET /audit` | 最近 200 条管理审计记录 |
| `POST /playground` | `{"key_id":"...","request":{ChatRequest}}`，使用所选应用密钥身份执行真实调用 |
| `POST /routing/preview` | 同上；只接受 model=auto、stream=false；跳过业务生成，分类仍是真实调用并计量 |
| `GET /reports/monthly`、`GET /reports/monthly.csv` | 月报 JSON / CSV，筛选见下文 |

会话有效期当前为 8 小时。登录需通过 Origin 检查；其余写操作需携带当前会话的 `X-CSRF-Token`，读请求仍需 Cookie。Cookie 在 HTTPS 部署中启用 Secure。登录本身按客户端 IP 限制每 60 秒最多 10 次。

`routing/preview` 返回 `request_id`、`selected_model`、`routing`，其中 `purpose=routing_preview`、`execution_skipped=true`。请求记录的 `actual_model` 为 null；不是一次已经完成的业务回答。该记录仍计入业务请求统计，分类用量照常计入月报。

## 月报查询与解释

两个报表端点支持相同查询参数：

| 参数 | 取值 |
|---|---|
| `month` | `YYYY-MM`；默认当前 `Asia/Shanghai` 月份 |
| `company_id` / `application_id` / `key_id` | 网关内部 ID，不是 code 或密钥明文 |
| `environment` | 密钥环境标签 |
| `provider` | `deepseek` / `kimi` / `gemini` / `sg` |
| `model` | 实际执行或分类模型 ID，不是 `auto` |
| `phase` | `routing` / `completion` |

JSON 包含 `month`、`timezone`、`summary`、`rows`、`note`。rows 按公司、应用、环境、供应商、模型、阶段分组；key_id 可筛选，但不是 rows 的独立分组列。

summary 中 `business_requests` 为去重后的业务记录数；`upstream_calls` 为上游尝试数；`request_success/request_failed/request_interrupted` 与 `success_rate` 描述业务请求，`succeeded/failed` 描述上游尝试。未知用量 `usage_unknown` 按上游调用计数。模型 / 阶段筛选后，只纳入匹配上游调用涉及的业务请求，不能把各组 business_requests 再相加。

`input_tokens/output_tokens/total_tokens` 只汇总确认 usage；`cached_tokens/cache_write_tokens/reasoning_tokens/image_tokens` 是可选明细，不额外加到总量。没有有效确认值时可能为 null；CSV 对应空字段不是确认的零。请求可失败但仍有已确认用量，成功也可能没有收到 usage。

报表基于网关持久化请求：鉴权、schema 或准入阶段在建档前被拒绝的请求通常不在其中，不能作为所有 HTTP 访问的审计总数。没有发起上游调用但已建档的失败请求，会影响业务失败统计。

## 错误与重试

网关业务错误格式示意：

```json
{
  "error": {
    "message": "API key is invalid, expired or revoked.",
    "type": "invalid_api_key",
    "code": "invalid_api_key",
    "param": null,
    "request_id": null
  }
}
```

| HTTP | 常见 code | 处理方向 |
|---|---|---|
| 400 | `invalid_request`、`invalid_trace_id` | 检查字段、类型和协议，不应原样重试 |
| 400 | `model_unavailable`、`no_eligible_model` | 检查授权、启停、凭证、能力、模式及上限 |
| 400 | `missing_tool_signature` | 同一轮请使用原调用身份和完整记录。若签名已过期，用新用户消息继续，避免重复执行操作 |
| 400 | `unknown_tool_binding`、`tool_model_mismatch`、`tool_mode_mismatch` | 恢复原模型 / 模式和完整工具上下文 |
| 400 | `invalid_model`、`invalid_policy`、`invalid_expiry` | 修正管理 / 开户设置 |
| 401 | `invalid_api_key`、`invalid_service_key`、`login_required`、`invalid_credentials` | 检查身份类型、有效期和会话 |
| 403 | `access_disabled`、`forbidden`、`csrf_failed`、`origin_not_allowed` | 恢复正确授权或管理请求上下文 |
| 404 | `not_found` | 检查管理资源 ID |
| 409 | `conflict` | 唯一键冲突；核对现有资源与幂等方式 |
| 413 | `request_too_large` | 减小请求体；Nginx 也可能提前拒绝并返回非 JSON 内容 |
| 429 | `rate_limit_exceeded`、`concurrency_limit`、`upstream_rate_limit` | 区分网关与上游限制；本地限流可带 `Retry-After` |
| 502 | `upstream_payment_required` | 上游返回 402，检查项目账单和余额 |
| 502 | `upstream_credentials_rejected`、`upstream_rejected_request`、`upstream_connection_error`、`upstream_error` | 由维护者检查上游配置与实际请求组合 |
| 503 | `storage_unavailable` | 停止新增调用并排查存储 |
| 504 | `upstream_timeout` | 结果可能未知，不自动重放 |

并非所有反向代理或未知路径响应都使用上述 JSON。鉴权失败、schema 拒绝等建档前错误可能没有 request ID。流式错误在已开始的 SSE 中返回，HTTP 状态不再变化。

网关关闭 SDK 隐式重试，执行最多两次，仅对明确限流拒绝或连接建立失败等安全条件增加一次尝试。显式模型不换模型；auto 的 fallback 不能突破候选约束；超时结果未知或已输出内容后不重试。客户端的额外重试由接入方负责，`X-Trace-ID` 不会阻止重复消耗。
