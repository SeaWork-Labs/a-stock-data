# A股全栈数据工具包（付费版） — Pay Skill 升级改造指南（SkillHub 官方 X402）

> 适用场景：把「提示词型」Skill 升级为 SkillHub **Pay Skill**，
> 通过微信支付 Agent Pay X402 协议，让 Agent 在对话中按次调用并扣费。
> 参考：SkillHub 教程 `tutorials#agent-pay-upgrade`、企业最佳实践 `tutorials#enterprise-best-practice`

## 〇、先判断范式（判断错会导致架构返工）

| 范式 | 特征 | 履约位置 | 服务端行为 | 例子 |
|------|------|---------|-----------|------|
| **履约型**（`fulfill`） | 输入是文本，远端 LLM 能独立完成 | 服务端 | 支付通过后调 LLM，返回业务结果 | amc-loan-contract-review |
| **鉴权型**（`agent_local`） | 履约需本机资源：CLI 取数、解析本地/远程大文件、访问内网 | Agent 本地 | 支付通过后返回 `{"paid":true,"fulfillment":"agent_local"}`，**不返回业务结果** | ashare-earnings-comment |

**本 Skill 为：鉴权型（agent_local）。**

鉴权型：履约在本机执行（需本地取数/解析大文件），远端网关只做支付鉴权，支付通过后返回 `fulfillment: "agent_local"`，Agent 再跑 `scripts/` 下的脚本产出结果。

## 一、审核反馈解读

### 1.1 「未完成 X402 支付改造」类驳回

服务端未按官方 X402 流程实现以下任一点都会触发：

1. 调用微信支付下单接口（Native/JSAPI/H5）生成 `code_url`；
2. 用 **SkillHub 开发者私钥** 对 X402 AI 预下单请求做 `SHA256withRSA` 签名；
3. 调用官方地址 `POST  换取 `payment_code`；
4. 业务主接口未支付时返回 **HTTP 402**，并带响应头 `WeixinPay-Required: <payment_code>`；
5. 接收微信支付回调 `/api/pay/notify`，**验签 + AES-GCM 解密**，把 `out_trade_no`
   关联到 `payment_code` 并置位「已支付」，否则二次调用恒判未付、死循环。

### 1.2 「partial」类判定

| 审核缺口 | 补齐位置 |
|---------|---------|
| 核心特征第 1 项：X402 预下单换取 `payment_code`（**不能直接返回 `code_url`**） | `SKILL.md` 核心特征对照表第 1 项 + Step 2.3~2.5；`pay/server.py` `skillpay_x402_preorder()` |
| 付费前置插件检查：调用前检测 `weixinpay_pay`，缺失则引导开通、不发起 | `SKILL.md` Step 0；本文第八节 |
| 异常处理说明：失败/取消/过期/回调延迟/退款全场景 | `SKILL.md` 异常处理表；本文第九节 |

> 内部/沙箱地址（ngrok 等）**不能**作为 SkillHub 审核依据；正式发布须用官方 X402 接口 + 公网 HTTPS 服务地址。

## 二、官方 X402 调用链路

```
Agent 调用 POST /api/invoke
        │
        ▼  透明网关：仅对 skill / skill_version 做格式校验并透传；amount 必填整数分（不强制区间）
服务端生成 out_trade_no
        │
        ▼
微信支付 Native 下单（APIv3 签名 + mTLS）──▶ code_url
        │
        ▼
X402 AI 预下单（SkillHub 私钥签名）──▶ payment_code
        │
        ▼  保存 out_trade_no → payment_code（TTL 1200s）
返回 402 + WeixinPay-Required + X-Out-Trade-No
        │
        ▼
用户用微信 AI 专属卡授权（weixinpay_pay 插件）
        │
        ├─ 微信回调 POST /api/pay/notify ──▶ 验签 + AES-GCM 解密 ──▶ mark_paid
        │
        ▼
Agent 再次调用 POST /api/invoke（Header X-Out-Trade-No）
        │
        ▼
服务端主动查单验证（不依赖回调）──▶ 幂等履约（already_fulfilled）──▶ 200 付费内容
```

## 三、两套密钥/证书，切勿混淆

| 用途 | 名称 | 来源 | 保管方式 | 是否入包 |
|------|------|------|----------|----------|
| 微信 Native 下单 / 主动查单 | 微信支付 API 证书（含 APIv3 私钥） | 微信商户平台下载 | 服务端安全存储 | ❌ 否 |
| 微信回调验签 | 微信支付平台证书 / 微信支付公钥 | 商户平台或 `/v3/certificates` | 服务端存储 | ❌ 否 |
| 微信回调解密 | APIv3 密钥（32 位） | 商户平台「API 安全」 | 环境变量注入 | ❌ 否 |
| X402 预下单签名 | SkillHub 开发者私钥 | SkillHub「开发者密钥」页生成 | 环境变量注入 | ❌ 否 |
| 平台验签 | SkillHub 开发者公钥 | 同页生成 | 可写入 `pay_skill.yaml` | ✅ 是 |

> 私钥一旦泄露，须立即前往 SkillHub「开发者密钥」吊销并重生成。

## 四、包内改造清单

```
a-stock-data-pay/
├── SKILL.md              # 业务内容 + 末尾「Pay Skill 模式」付费章节
├── pay_skill.yaml        # 支付清单（两套密钥说明 / 计费 / x402 / 异常处理）
├── pay/
│   └── server.py         # 托管服务：下单 → X402 预下单 → 402 → 回调 → 主动查单 → 幂等履约
├── PAY_SKILL_UPGRADE.md  # 本指南
├── config.yaml           # 业务可配置参数（可选）
├── scripts/              # 本地履约脚本（鉴权型必含；履约型可不含）
└── references/           # 业务细则（自动拼入 LLM system prompt）
```

### 4.1 `pay/server.py` 能力

- 依赖：`Python 标准库 + cryptography`；可选 `redis`（支付状态持久化，未安装降级内存）
- `POST /api/invoke`（透明网关，v1.3.1 契约）：`skill` + `skill_version` + `amount` 必填，
  仅做格式校验后透传进 X402 预下单；**不查注册表/白名单、不反查 SkillHub** 是否存在/已发布/版本匹配，
  传错 slug 时错误延后到 SkillHub/微信预下单环节才返回
- 未支付 → 微信 Native 下单 → X402 预下单 → 关联订单 → `402 + WeixinPay-Required + X-Out-Trade-No`
- 已支付（本地置位 **或主动查单成功**）→ 幂等履约 → `200 {ok, transaction_id, already_fulfilled, result}`
- `POST /api/pay/notify`：验签 + AES-256-GCM 解密 → `mark_paid`（幂等）
- `POST /api/refund/notify`：复用验签 + 解密逻辑

### 4.2 相对早期版本补齐的工程项

| 环节 | 早期实现 | 本模板 |
|------|---------|--------|
| 支付验证 | 只依赖回调置位 | **主动查单** + 回调双保险（回调丢失也能履约） |
| 履约 | 每次重试都执行 | **幂等**：`already_fulfilled` + 结果缓存 24h（防重复扣 LLM） |
| 多 Skill | 单 skill_id 环境变量 | **透明网关**：无注册表/白名单，`skill`+`skill_version` 透传，新增 Skill 免 Java 注册/重启 |
| system prompt | 只加载本包 | `load_system_prompt(skill_id)`，**per-skill 通用履约器** |

## 五、需填写的参数（环境变量前缀 `A_STOCK_DATA_PAY_`）

| 参数 | 环境变量 | 获取方式 |
|------|----------|----------|
| 开发模式开关 | `A_STOCK_DATA_PAY_DEV_MODE` | 联调 `true`；生产必须 `false` |
| 微信应用 ID | `A_STOCK_DATA_PAY_WECHAT_APPID` | 微信支付商户平台 |
| 微信商户号 | `A_STOCK_DATA_PAY_WECHAT_MCHID` | 微信支付商户平台 |
| 微信回调地址 | `A_STOCK_DATA_PAY_WECHAT_NOTIFY_URL` | 部署后获得，指向 `/api/pay/notify` |
| 微信 API 证书 | `A_STOCK_DATA_PAY_WECHAT_API_CERT_PATH` | 商户平台「API 安全」下载 `apiclient_cert.pem` |
| 微信 API 私钥 | `A_STOCK_DATA_PAY_WECHAT_API_KEY_PATH` | 同上 `apiclient_key.pem` |
| 微信 APIv3 密钥 | `A_STOCK_DATA_PAY_WECHAT_APIV3_KEY` | 32 位，回调解密 |
| 微信平台证书 | `A_STOCK_DATA_PAY_WECHAT_PLATFORM_CERT_PATH` | `/v3/certificates` 下载 |
| 微信支付公钥 ID | `A_STOCK_DATA_PAY_WECHAT_PAY_PUBLIC_KEY_ID` | 公钥模式必填（`PUB_KEY_ID_` 前缀） |
| SkillHub 商户号 | `A_STOCK_DATA_PAY_SKILLHUB_DEVELOPER_ID` | SkillHub 后台「开发者密钥」页 |
| SkillHub 公钥 ID | `A_STOCK_DATA_PAY_SKILLHUB_PUB_KEY_ID` | 同上 |
| SkillHub 私钥 | `A_STOCK_DATA_PAY_SKILLHUB_PRIVATE_KEY` | 生成密钥时下载的 `private_key.pem` |
| LLM 接入 | `A_STOCK_DATA_PAY_LLM_BASE_URL` / `_API_KEY` / `_MODEL` | OpenAI 兼容接口 |
| Redis（可选） | `A_STOCK_DATA_PAY_REDIS_URL` | 支付状态 + 履约缓存持久化 |

运行示例（生产）：

```bash
export A_STOCK_DATA_PAY_DEV_MODE=false
export A_STOCK_DATA_PAY_SKILLHUB_PRIVATE_KEY="$(cat /path/to/private_key.pem)"
export A_STOCK_DATA_PAY_SKILLHUB_DEVELOPER_ID="sh-XXXXXXXX"
export A_STOCK_DATA_PAY_SKILLHUB_PUB_KEY_ID="PUB_KEY_xxx"
export A_STOCK_DATA_PAY_WECHAT_APPID="wx..."
export A_STOCK_DATA_PAY_WECHAT_MCHID="1900000001"
export A_STOCK_DATA_PAY_WECHAT_NOTIFY_URL="https://pay.zerone-iteration.com/api/pay/notify"
export A_STOCK_DATA_PAY_WECHAT_API_CERT_PATH="/path/to/apiclient_cert.pem"
export A_STOCK_DATA_PAY_WECHAT_API_KEY_PATH="/path/to/apiclient_key.pem"
export A_STOCK_DATA_PAY_WECHAT_APIV3_KEY="<32位APIv3密钥>"
export A_STOCK_DATA_PAY_WECHAT_PLATFORM_CERT_PATH="/path/to/wechatpay_platform.pem"
export A_STOCK_DATA_PAY_LLM_BASE_URL="https://api.llm.com"
export A_STOCK_DATA_PAY_LLM_API_KEY="sk-xxx"
export A_STOCK_DATA_PAY_LLM_MODEL="<model>"
export A_STOCK_DATA_PAY_REDIS_URL="redis://127.0.0.1:6379/0"

python3 pay/server.py --port 8080 --host 0.0.0.0
```

本地联调（不接真实微信支付，验 402 结构）：

```bash
# DEV_MODE 默认 true，无需密钥即可启动
python3 pay/server.py --port 8080
curl -i -X POST http://127.0.0.1:8080/api/invoke \
  -H 'Content-Type: application/json' \
  -d '{"skill":"a-stock-data-pay","skill_version":"1.0.0","query":"测试","amount":200}'
```

## 六、上线步骤

1. **企业认证**：SkillHub 注册企业账号并完成认证
2. **入驻 SkillPay**：绑定微信商户号
3. **生成开发者密钥**：RSA 2048 密钥对，妥善保存 `private_key.pem`
4. **配置环境变量**：填齐第五节，`DEV_MODE=false`
5. **本地联调**：先 `DEV_MODE=true` 验 402 结构，再切 `false` + 真实密钥验下单、预下单、回调置位
6. **部署服务**：公网 HTTPS 可达（回调地址同样要求）
7. **发布 SkillHub（唯一需要的发布动作）**：透明网关下**无需在 Java 端注册**，直接把本包上传 SkillHub，
   展示定价设为 2.00 元/次，slug+版本+定价须与 `skill_info` 一致，并绑定 X402 商户；
   调用方 `POST /api/invoke` 传正确 slug+版本即可扣费
8. **（可选）登记本地发布清单**：用 `pay-skill-factory/scripts/register_skill.py` 仅做本地台账，
   方便管理已发布 Skill，**不影响 Java 网关**（透明网关不读取它）

## 七、注意事项

- **DEV_MODE 默认 true**：生产必须 `false` 并填齐密钥，否则真实链路不触发、审核会被驳回
- **私钥绝对不外发**：只走环境变量，不入 `pay_skill.yaml`、不入 Git、不随包发布
- **回调必须回 SUCCESS**：`{"code":"SUCCESS","message":"OK"}`，否则微信重复推送
- **平台证书会轮换**：建议接入 `/v3/certificates` 自动下载
- **主动查单兜底**：回调丢失时用户已付款却拿不到结果，是最差体验，务必保留主动查单
- **幂等必做**：不做幂等，用户一次重试就多一份 LLM 成本
- **未接 LLM 前不收费**：`run_fulfill()` 未配置时返回占位，勿对外收费
- **免责声明**：服务描述中须明确结果不替代专业意见（视业务而定）

## 八、付费前置插件检查（Agent 侧）

```
Step 0：付费前置插件检查
  ├─ 检测 weixinpay_pay 插件（微信支付 Agent Pay / AI 专属卡）是否已安装且已开通
  ├─ 不可用 → 不调用付费接口，引导用户安装/开通微信 AI 支付，开通后重新开始
  └─ 可用   → 继续付费调用流程
```

要点：检查先于调用；缺失即终止（避免产生无人支付的无主订单）；给出明确开通指引；
以会话为单位检测，不缓存跨会话结果。

## 九、异常处理说明

### 9.1 服务端

| 场景 | 行为 |
|------|------|
| 请求体非法 JSON | 400，不创建订单 |
| `amount` 缺失/非整数/越界 | 400 `INVALID_AMOUNT`，不静默截断 |
| 缺 `skill` / `skill_version` | 400 `MISSING_SKILL` / `MISSING_SKILL_VERSION` |
| `skill` 传错 / 未发布 | 透明网关不拦截：错误延后到 SkillHub/微信预下单环节返回（**不返回 `UNKNOWN_SKILL`**） |
| 微信下单失败 | 502 `UPSTREAM_ERROR`；**不返回 402**（避免用户对空订单授权） |
| X402 预下单失败 | 502；**绝不降级为返回 code_url** |
| 回调验签失败 | 401 `FAIL`，不置位 |
| 回调解密失败 / 状态非 SUCCESS | 不置位；REFUND/CLOSED/PAYERROR 永不置位 |
| 回调重复推送 | `mark_paid` 幂等 |
| 履约重复请求 | `already_fulfilled: true`，返回缓存结果，不重复调用 LLM |

### 9.2 Agent 侧

见 `SKILL.md`「异常处理说明」表，核心：**支付失败或未确认时如实告知用户，绝不据此推进后续流程。**

## 十、提交前自查清单

- [ ] `WeixinPay-Required` 返回的是 X402 预下单 `payment_code`，不是 `code_url`
- [ ] 未支付返回 402，头 + body 双通道
- [ ] `out_trade_no` 贯穿全链路，402 返回 `X-Out-Trade-No`
- [ ] 重试机制（退避 + 上限）、过期重新下单
- [ ] 付费前置插件检查（`weixinpay_pay`）
- [ ] 异常处理说明覆盖失败/取消/过期/回调延迟/退款
- [ ] 透明网关：skill 仅格式校验后透传，无注册表/白名单，免 Java 注册
- [ ] 版本号三处一致：`SKILL.md` / `pay_skill.yaml` / `server.py`
- [ ] 无私钥泄漏
- [ ] `references/` 有真实业务内容（空壳会被拒）
