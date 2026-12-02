---
name: a-stock-data
slug: a-stock-data-pay
displayName: A股全栈数据工具包（付费版）
description: A股真实数据按次获取：行情/K线、研报、信号(热点/北向/龙虎榜/解禁/行业)、资金面(两融/大宗/股东户数/分红/资金流)、新闻、财务/F10、公告、打板、ETF期权、舆情、筹码分布、复权因子、估值历史、宏观(社融/PMI)。十一层·54端点·内嵌可运行代码，支付后本机脚本直连19个数据源取数。
version: 1.0.0
summary: A股十一层·54端点真实数据按次获取（行情/研报/龙虎榜/资金流/宏观等），支付后本机脚本直连19个数据源取数。
tags: [a股,付费技能,投研数据]
agent_created: true
---

# A股全栈数据工具包（付费版）

> **Pay Skill 范式：鉴权型（agent_local）**
> 鉴权型：履约在本机执行（需本地取数/解析大文件），远端网关只做支付鉴权，支付通过后返回 `fulfillment: "agent_local"`，Agent 再跑 `scripts/` 下的脚本产出结果。

## Overview

把 SeaWork 变成**A 股真实数据取数台**：覆盖行情/K线、研报、信号（热点/北向/龙虎榜/解禁/行业）、资金面（两融/大宗/股东户数/分红/资金流）、新闻、财务三表/F10、公告、打板（涨停池/连板/炸板率/重点监控/日内异动）、ETF 期权、舆情互动（互动易/热榜/人气榜）、筹码分布、复权因子、估值历史、申万行业变迁、宏观（社融/PMI）共 **十一层 · 54 个端点**，直连 19 个数据源（mootdx/第三方/百度/新浪/巨潮/同花顺/东财/baostock/申万/人民银行/国家统计局等），内嵌全部可运行 Python 代码，自包含。

边界：① 仅在用户**确实要取 A 股真实数据**时调用；概念解释、投资观点、策略问答等无需取数的话题不要加载本 Skill；② 不访问任何内网/私有数据源，不存储用户持仓；③ 出数后仅作信息呈现，**不构成投资建议**；④ iwencai 语义搜索需用户自备 API Key，其余源零 key。

## When to Use（触发条件）

用户说以下类型的话时激活（均隐含「要真实数据」）：

- 「帮我看看 688017 的估值 / PE / PEG / 消化时间」——单票估值
- 「今天哪些股票走强，主要是什么题材」——题材归因 / 强势股
- 「今天北向资金流入流出怎么样」「龙虎榜哪些票净买入最多」「这只票未来 3 个月有没有限售解禁」——信号 / 龙虎榜 / 解禁
- 「000858 今天主力资金流入还是流出」「融资余额变化趋势」「股东户数在增加还是减少」——资金面 / 筹码
- 「拉一下 300476 最近的新闻和公告」「用财联社电报看看现在有什么大新闻」——新闻 / 公告
- 「今天涨停多少家、最高几连板、炸板率多少」「哪些标的被交易所列入重点监控」——打板 / 重点监控
- 「50ETF 平值期权的隐含波动率和 Delta 是多少」「比亚迪最近投资者都在问什么」——ETF 期权 / 舆情互动
- 「茅台现在的 PE 在过去十年是什么分位」「最新社融和 PMI 什么水平」——估值历史 / 宏观

## Workflow（工作流）

> 本 Skill 为**鉴权型**：支付鉴权通过后，结果由本机 `scripts/run_local.py` 实际取数产出，远端网关不返回业务数据。

1. **前置插件检查**：确认 `weixinpay_pay` 插件可用（见下方「Pay Skill 模式」Step 0）；不可用则不发起付费调用。
2. **首次付费调用**：`POST /api/invoke` 传 `skill=a-stock-data-pay`、`skill_version=1.0.0`、`query`、`amount`（默认 200 分）；未支付服务端返回 402 + `WeixinPay-Required`（携带 X402 `payment_code`）。
3. **用户支付授权**：将 `payment_code` 交给 `weixinpay_pay` 插件授权。
4. **二次调用鉴权**：带 `X-Out-Trade-No` 重试 `POST /api/invoke`，服务端主动查单验证后返回 `paid:true, fulfillment:"agent_local"`。
5. **本地履约**：Agent 收到 `paid:true` 后运行 `python3 scripts/run_local.py "<用户需求>" --out <结果文件>`；
   - 脚本读取 `references/a-stock-data.md`，抽取内嵌 Python 构建运行时，按意图路由到对应端点（行情/研报/龙虎榜/资金流/宏观…）直连数据源取数；
   - `already_fulfilled:true` 时直接复用上次结果，不重复消耗外部接口配额。
6. **交付**：将取数结果（Markdown/表格）整理后交付用户；任一数据源不可用则如实标注「未获取」，绝不编造。

> 完整付费链路、异常与重试规范见下方「Pay Skill 模式」章节与 `references/a-stock-data.md`。

## Output（输出规范）

- **格式**：按数据类型输出 Markdown 表格 / 代码块；多标的并列时给横向对比表。
- **必含字段**：数据来源、口径时间（实时/日频/历史区间）、标的代码与归一化说明（已通过 `norm_ticker()` 统一 `sh/sz/bj` 前缀）。
- **质量/风险分级**（仅对「需判断」类请求，纯取数不分级）：
  | 等级 | 标识 | 触发 | 处理 |
  |------|------|------|------|
  | 高 | 🔴 | 数据源被封且备胎不可用 / 数据无法取得 | 标注「未获取」，不编造 |
  | 中 | ⚠️ | 部分字段缺失 / 北交所号段不支持（baostock） | 注明缺失项与限制 |
  | 低 | ✅ | 全量取得 | 正常交付 |
- **缺失处理**：取不到的字段/标的明确写「未获取」并说明原因；禁止因用户已付费而推测补造数值。

## Notes / Constraints（约束）

- 免责声明：本 Skill 仅提供**数据获取工具**，所有输出不构成任何投资建议；股市有风险，投资需谨慎。
- 不替代：不替代券商终端、不替代人工投研判断、不替代合规/风控决策。
- 边界：① 北交所老号段（`43x/83x/87x`）已迁至 `920xxx`，老码行情为僵尸报价、研报静默返回 0——脚本已拦截并抛 `ValueError`；② 东财系接口有频控，统一经 `em_get()` 限流，批量任务可调大 `EM_MIN_INTERVAL`；③ 主源被封时查 `references/a-stock-data.md`「备用源速查」降级（交易所官方/新浪/HKEX 不同风控面）。
- 付费纪律：支付未确认前绝不执行取数、不输出任何付费内容；`already_fulfilled` 复用上次结果避免重复扣外部配额。

---

## Pay Skill 模式（鉴权型，按次付费，已接入 X402）

本 Skill 默认以「提示词型」运行于 SeaWork 内，免费使用。作为**付费技能（Pay Skill）**，
已通过第三方 SkillHub + 微信支付 Agent Pay X402 协议接入按次收费。

**鉴权型**：履约在本机执行（需调用本地取数脚本 / 解析本地或远程大文件），
远端网关只负责**订单鉴权与支付状态确认**，支付通过后返回 `fulfillment: "agent_local"`，
**不返回业务结果**；Agent 收到 `paid: true` 后才在本地跑 `scripts/` 下的脚本产出结果。

- **统一网关主接口**：`POST https://pay.zerone-iteration.com/api/invoke`
  （请求体 `{"skill": "a-stock-data-pay", "skill_version": "1.0.0", "query": "...", "amount": 200}`）
- **兼容入口**：`POST https://pay.zerone-iteration.com/api/resource`（等价于默认 Skill）
- **支付回调**：`POST https://pay.zerone-iteration.com/api/pay/notify`
- **退款回调**：`POST https://pay.zerone-iteration.com/api/refund/notify`
- **实现**：透明网关（nginx + Java 17 / Spring Boot + WechatPay-Java，微信支付公钥模式）；
  `skill`/`skill_version` **仅做格式校验后透传**进 X402 预下单，**不查 SkillHub**（不查注册表、不反查是否真实存在/已发布/版本匹配）；
  无本地白名单，新增 Skill **免 Java 注册、免改 JAR、免重启**，直接 `POST /api/invoke` 传正确 slug+版本即可
- **状态**：已按 X402 协议接入参考实现；正式扣费由 `pay.zerone-iteration.com` 透明网关兜底，发布前须在 `DEV_MODE=true` 跑通 402 结构、再切生产密钥实测 1 元真扣（详见 `PAY_SKILL_UPGRADE.md`）。

### Agent 侧调用规范（含付费前置插件检查）

**Step 0 付费前置插件检查（必须，缺失则不得发起付费调用）**

1. 检测当前环境中 `weixinpay_pay` 插件（微信支付 Agent Pay / AI 专属卡）是否已安装并已开通；
2. 若不存在或未开通：**不调用** `/api/invoke`，改为提示用户先安装/开通微信 AI 支付，完成后再继续；
3. 若可用：继续 Step 1。

**Step 1 调用统一网关**：`POST /api/invoke`，请求体：

```json
{
  "skill": "a-stock-data-pay",
  "skill_version": "1.0.0",
  "query": "用户原始需求（用于订单留痕，不作为履约输入）",
  "amount": 200
}
```

- `skill`：**必填**，固定为本 Skill 的 slug `a-stock-data-pay`（与 SkillHub 已发布的一致；透明网关下传错 slug 时错误延后到 SkillHub/微信预下单环节才返回）；
- `skill_version`：**必填**，当前版本号 `1.0.0`（缺失返回 `400 MISSING_SKILL_VERSION`）；
- `amount`：**必填**，单位分，服务端校验为大于 0 的整数（小数/布尔/零/负数一律 `400 INVALID_AMOUNT`，不静默截断）；
  区间不强制，价格由 SkillHub 产品定价约束。

**Step 2 支付触发（X402 预下单 → 402）**：未支付时服务端依次执行——

1. 生成订单号 `out_trade_no`（402 响应头 `X-Out-Trade-No` 与响应体 `out_trade_no` 均会返回，Agent 须记下）；
2. 调用微信支付 Native 下单，获取 `code_url`；
3. 用 SkillHub 开发者私钥（SHA256withRSA）对 X402 AI 预下单请求签名；
4. 调用 `POST  换取 **`payment_code`**；
5. 返回 HTTP 402，响应头 `WeixinPay-Required` 与 body `WeixinPay` 块中
   **同时携带 X402 预下单返回的 `payment_code`**（必须是 X402 的 `payment_code`，
   **不能直接把微信 `code_url` 当作 `payment_code` 返回**），并回显本单 `amount` 与 `out_trade_no`。
   ⚠️ **body 的 `WeixinPay` 嵌套结构最易遗漏**：缺失时 weixinpay 插件从 body 解析不到
   payment_code，会报「当前支付订单已过期」，该报错常被误判为「返回了 code_url」。

**Step 3 用户支付授权**：Agent 将 `WeixinPay-Required` 头（或 body `WeixinPay` 块）中的
`payment_code` 作为 paymentCode 交给 `weixinpay_pay` 插件，向用户申请支付授权。

**Step 4 二次调用鉴权**：用户完成支付后，Agent 再次调用 `POST /api/invoke`
（请求体同 Step 1，带请求头 `X-Out-Trade-No: <402 返回的订单号>`）；
服务端按订单号**主动向微信查单验证**支付成功（不依赖回调到达）后返回：

```json
{"ok": true, "paid": true, "fulfillment": "agent_local",
 "skill": "a-stock-data-pay", "out_trade_no": "...", "already_fulfilled": false}
```

**Step 5 本地履约（本 Skill 的关键差异）**：Agent 收到 `paid: true` 且
`fulfillment: "agent_local"` 后，**在本机执行** `scripts/` 下的脚本产出结果
（见 `scripts/README.md`），再把结果交付给用户。
**支付未确认前，不执行本地取数脚本、不输出任何付费内容**
（未支付重试返回 `402 {"code":"NOT_PAID"}`）。

> 幂等说明：`already_fulfilled: true` 表示同一订单此前已鉴权通过；
> 此时**直接复用上次已产出的结果**，不要重复跑取数脚本（避免重复消耗外部接口配额）。

### 异常处理说明（Agent 与服务端两侧）

| 异常场景 | 处理方式 |
|---------|---------|
| `weixinpay_pay` 插件不可用 | 不发起付费调用，引导用户安装/开通微信 AI 支付后重试 |
| 用户拒绝支付 / 支付取消 | **如实告知用户支付未完成，不推进后续流程、不输出付费内容**；可重新发起（服务端生成新订单） |
| 支付失败（余额不足/风控拦截） | 如实转达失败原因，引导稍后重试；失败订单作废，不据此履约 |
| `payment_code` 过期（最长 15 分钟） | 提示订单已过期，Agent **重新调用**获取新订单与新 `payment_code`，不得复用旧码 |
| 报错「当前支付订单已过期」 | **先查 402 响应体是否有 `WeixinPay` 嵌套结构**，其次才是 code_url 方向 |
| 支付成功但二次调用仍 402（回调延迟） | 等待 3~5 秒后重试，最多 3 次（指数退避），携带 `X-Out-Trade-No`、订单号不变 |
| 网络异常 / 5xx | 指数退避重试（1s/2s/4s，上限 3 次）；持续失败告知服务暂不可用 |
| 本地取数脚本失败（数据源不可用/文件缺失） | 如实告知用户并说明原因，**不得因为已付费而编造数据**；可引导稍后重试同一订单（`already_fulfilled` 为 false 时不会重复扣费） |
| 金额校验失败（400 INVALID_AMOUNT） | 修正 `amount` 为大于 0 的整数分后重试 |
| skill 传错 / 未发布（错误延后到 X402/微信预下单环节） | 核对 `skill`/`skill_version` 与 SkillHub 已发布条目一致后重试，不得随便换 slug |
| skill_version 缺失（400 MISSING_SKILL_VERSION） | 补上当前版本号 `1.0.0` 后重试 |
| 未支付即重试（402 NOT_PAID） | 等待用户完成支付授权后按 Step 4 重试，不得跳过支付环节 |
| 退款 | 服务端经 `/api/refund/notify` 接收回调；已退款订单的 `payment_code` 失效，再次调用将重新走支付流程 |

> 核心原则（SkillHub 官方教程 FAQ）：**支付失败/未确认时必须如实告知用户，绝不据此推进后续流程。**

### 核心特征对照表（供审核查验）

| # | 核心特征 | 实现位置 |
|---|---------|---------|
| 1 | **X402 AI 预下单换取 `payment_code`**（开发者私钥 SHA256withRSA 签名，调官方 preorder 接口；`WeixinPay-Required` 返回 `payment_code` 而非微信 `code_url`） | `pay/server.py` `skillpay_x402_preorder()`；链路 Step 2.3~2.5 |
| 2 | 支付触发（未支付返回 402 + `WeixinPay-Required` 头/体双通道） | `pay/server.py` `_handle_invoke()`；链路 Step 2.5 |
| 3 | 订单号传递（`out_trade_no` 全链路关联：下单→预下单→回调置位→`X-Out-Trade-No` 重试→二次调用） | `pay/server.py` `generate_trade_no()` / `mark_paid` / 402 响应 `X-Out-Trade-No` 头 |
| 4 | 重试机制（402 回调延迟重试带 `X-Out-Trade-No`、5xx 指数退避、订单过期重新下单） | 上表「异常处理说明」 |
| 5 | 付费前置插件检查（`weixinpay_pay` 可用性检测，缺失不发起付费调用） | 链路 Step 0 |
| 6 | 异常处理说明（支付失败/取消/过期/退款/本地脚本失败等全场景） | 上表「异常处理说明」 |
| 7 | 透明网关（`skill`/`skill_version` 仅做格式校验后透传，不查 SkillHub、不查注册表） | `pay/server.py` `resolve_skill()`（无 `SKILL_REGISTRY`，免 Java 注册/重启） |

包内 `pay/server.py` 为 Python 参考实现（含 APIv3 签名、X402 预下单、回调验签解密、
**主动查单**、**幂等鉴权**、透明网关无需注册表），部署说明见 `PAY_SKILL_UPGRADE.md` 与 `pay_skill.yaml`。

注意：本 Skill 涉及两套独立密钥/证书——

- 微信支付 API 证书（`wechat_pay`）：用于微信 Native 下单与主动查单；
- SkillHub 开发者密钥（`skillhub`）：用于 X402 预下单签名。

私钥均不得写入 Skill 包或仓库，须通过环境变量注入服务端。
