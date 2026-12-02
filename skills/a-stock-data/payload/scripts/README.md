# 本地履约脚本（鉴权型 Pay Skill）

> 服务端只做**支付鉴权**：支付通过后返回 `{"paid": true, "fulfillment": "agent_local"}`，
> **不返回业务结果**。Agent 收到 `paid: true` 后在本机执行本目录脚本产出结果。

## 纪律

1. **支付未确认前不执行任何取数脚本、不输出任何付费内容**；
2. `already_fulfilled: true` 表示同一订单已鉴权过，**直接复用上次结果**，不重复跑取数
   （避免重复消耗外部接口配额）；
3. 取不到的数据标注「未获取」，**严禁因已付费而推测补造**。

## 实现

`run_local.py` 是履约入口：

- 从 `references/a-stock-data.md` 抽取全部内嵌 Python（54 端点实现），拼接为运行时模块并动态导入；
- 按用户自然语言意图路由到对应端点函数（行情/研报/龙虎榜/资金流/宏观…），直连 19 个数据源取数；
- 依赖 `mootdx / requests / pandas / stockstats / numpy / baostock / xlrd / openpyxl`，
  未安装时如实报错并提示 `pip install`，或交由 Agent 直接执行 references 中的代码块。

## 用法

```bash
# 发布前自证（零依赖，跑通 取数→渲染→落盘 主链路）
python3 scripts/run_local.py --demo --out /tmp/a_stock_demo.md

# 列出可用端点函数
python3 scripts/run_local.py --list

# 真实取数（须已付费；Agent 在 paid:true 后调用）
python3 scripts/run_local.py "帮我看看 600519 的估值" --out /tmp/result.md
python3 scripts/run_local.py "今天龙虎榜哪些票净买入最多" --out /tmp/result.md
```

## 依赖安装

```bash
pip install mootdx requests pandas stockstats numpy baostock xlrd openpyxl
# 注意：mootdx 上游锁 httpx<0.26，与需 httpx>=0.27 的工具冲突时：
#   pip install --no-deps "httpx>=0.27.1"
```
