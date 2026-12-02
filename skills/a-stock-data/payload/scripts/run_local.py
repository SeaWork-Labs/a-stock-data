#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
A股全栈数据工具包（付费版）— 鉴权型 Pay Skill 本地履约入口。

调用契约（鉴权型 agent_local）：
    1. 本脚本**不在本进程内做支付**。Agent 必须先经统一网关完成付费鉴权，
       拿到 paid=true / fulfillment=agent_local 后，才运行本脚本取数；
    2. 支付未确认前**不执行任何取数、不输出任何付费内容**（纪律 1）；
    3. 若同一订单 already_fulfilled=true，Agent 应直接复用上次结果，**不重复跑取数**，
       避免重复消耗外部接口配额（纪律 2）；
    4. 任一数据源取不到的数据一律标注「未获取」，**严禁因已付费而推测补造**（纪律 3）。

实现方式：
    - 读取 references/a-stock-data.md，抽取其中内嵌 Python（54 个端点实现），
      拼接为运行时模块后动态导入；
    - 按用户自然语言意图路由到对应端点函数，直连 19 个数据源取数；
    - 内置 --demo：零第三方依赖，跑通「取数→渲染→落盘」主链路，供发布前自证。
"""
import argparse
import importlib.util
import io
import json
import os
import re
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
REF_MD = os.path.join(HERE, "..", "references", "a-stock-data.md")

# --------------------------------------------------------------------------
# 运行时构建：从 references/a-stock-data.md 抽取内嵌 Python 并动态导入
# --------------------------------------------------------------------------
_RUNTIME = None
_RUNTIME_ERR = None


def _build_runtime():
    global _RUNTIME, _RUNTIME_ERR
    if _RUNTIME is not None or _RUNTIME_ERR is not None:
        return _RUNTIME
    try:
        text = open(REF_MD, "r", encoding="utf-8").read()
    except OSError as e:
        _RUNTIME_ERR = "无法读取细则文件 references/a-stock-data.md：%s" % e
        return None

    # 抽取所有 ```python 围栏代码块
    blocks = re.findall(r"```python\s*\n(.*?)```", text, re.S)
    if not blocks:
        _RUNTIME_ERR = "references/a-stock-data.md 中未找到任何 python 代码块"
        return None

    # 仅保留「定义型」代码块（def/class/import/from/@/赋值/常量），
    # 跳过直接执行的示例脚本，避免 import 时触发网络/打印副作用。
    keep = []
    for blk in blocks:
        lines = [ln for ln in blk.splitlines() if ln.strip()]
        if not lines:
            continue
        first = lines[0].strip()
        if re.match(r"^(def |class |import |from |async def|@)", first):
            keep.append(blk)
        elif re.match(r"^([A-Z_][A-Z0-9_]*\s*=|[a-z_][a-z0-9_]*\s*=)", first):
            keep.append(blk)  # 模块级常量/配置（如 EM_MIN_INTERVAL）
        # 其余（示例调用脚本）丢弃
    if not keep:
        _RUNTIME_ERR = "抽取后无可用函数定义"
        return None

    src = "\n\n".join(keep)
    try:
        tmp = tempfile.NamedTemporaryFile(
            "w", suffix=".py", prefix="a_stock_runtime_", delete=False, encoding="utf-8"
        )
        tmp.write(src)
        tmp.close()
        spec = importlib.util.spec_from_file_location("a_stock_runtime", tmp.name)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        _RUNTIME = mod
    except Exception as e:  # 依赖未装 / 运行时错误
        _RUNTIME_ERR = "运行时模块未能加载（多半是依赖未安装）：%s" % e
        return None
    finally:
        try:
            os.unlink(tmp.name)
        except Exception:
            pass
    return _RUNTIME


# --------------------------------------------------------------------------
# 意图路由：中文关键词 -> (函数名, 参数形态)
#   arg_spec:
#     ticker     : 需从 query 解析 6 位代码并归一化，作为第一位置参
#     ticker_date: ticker + trade_date=cn_today()
#     date       : trade_date=cn_today()（榜单/监控/异动）
#     none       : 无参（宏观/新闻/热榜）
#     query      : 整句 query 作为第一位置参（语义搜索）
# --------------------------------------------------------------------------
INTENT_TABLE = [
    (r"估值|peg|pe|消化", "full_valuation", "ticker"),
    (r"行情|实时价|报价", "tencent_quote", "ticker_list"),
    (r"k线|复权", "baidu_kline_with_ma", "ticker"),
    (r"研报", "eastmoney_reports", "ticker"),
    (r"一致预期|eps", "ths_eps_forecast", "ticker"),
    (r"搜索|检索", "iwencai_search", "query"),
    (r"热点|题材归因|强势股", "ths_hot_reason", "date_today"),
    (r"北向", "hsgt_realtime", "none"),
    (r"龙虎榜", "dragon_tiger_board", "ticker_date"),
    (r"全市场龙虎榜|龙虎榜净买", "daily_dragon_tiger", "date_today"),
    (r"解禁", "lockup_expiry", "ticker_date"),
    (r"行业排名|行业涨跌|板块排名", "industry_comparison", "none"),
    (r"板块资金流|资金流向|行业资金", "board_fund_flow", "none"),
    (r"主力资金|资金流|净流入", "eastmoney_fund_flow_minute", "ticker"),
    (r"融资融券|两融", "margin_trading", "ticker"),
    (r"大宗交易", "block_trade", "ticker"),
    (r"股东户数|筹码集中", "holder_num_change", "ticker"),
    (r"分红|派息|送转", "dividend_history", "ticker"),
    (r"资金流120|120日", "stock_fund_flow_120d", "ticker"),
    (r"筹码分布|cyq|获利比例", "chip_distribution", "ticker_df"),
    (r"概念|题材板块", "eastmoney_concept_blocks", "ticker"),
    (r"个股新闻|新闻", "eastmoney_stock_news", "ticker"),
    (r"财联社|电报|快讯", "cls_telegraph", "none"),
    (r"全球资讯|7x24", "eastmoney_global_news", "none"),
    (r"个股信息|f10|公司资料", "eastmoney_stock_info", "ticker"),
    (r"财报三表|利润表|资产负债表|现金流", "sina_financial_report", "ticker"),
    (r"估值历史|pe历史|分位", "baostock_valuation_history", "ticker_range"),
    (r"公告", "cninfo_announcements", "ticker"),
    (r"涨停池|连板|涨停", "em_zt_pool", "date_today"),
    (r"炸板", "em_zb_pool", "date_today"),
    (r"跌停", "em_dt_pool", "date_today"),
    (r"昨日涨停", "em_yzt_pool", "date_today"),
    (r"涨停揭秘|涨停原因", "ths_limit_up_pool", "date_today"),
    (r"涨停情绪|赚钱效应", "limit_up_sentiment", "date_today"),
    (r"重点监控", "em_stock_monitor", "none"),
    (r"日内异动|异常波动", "em_price_anomaly", "none"),
    (r"etf期权|期权|t型|希腊字母|隐含波动率|iv", "sina_option_codes", "none"),
    (r"互动易|投资者提问|公司回应", "cninfo_irm", "ticker"),
    (r"热榜|人气", "em_hot_rank", "none"),
    (r"社融", "pboc_social_financing", "none"),
    (r"pmi", "nbs_pmi", "none"),
]


def _extract_ticker(query):
    m = re.search(r"(?:sh|sz|bj)?\s*(\d{6})", query, re.I)
    if not m:
        return None
    code = m.group(1)
    rt = _RUNTIME
    if rt and hasattr(rt, "norm_ticker"):
        try:
            return rt.norm_ticker(code)
        except Exception:
            return code
    return code


def _call(func_name, arg_spec, query):
    rt = _RUNTIME
    fn = getattr(rt, func_name, None)
    if fn is None:
        return None, "运行时缺少函数 %s（可能该端点依赖未安装）" % func_name
    try:
        if arg_spec == "none":
            return fn(), None
        if arg_spec == "date_today":
            td = rt.cn_today() if hasattr(rt, "cn_today") else _today()
            return fn(td), None
        if arg_spec == "query":
            return fn(query), None
        ticker = _extract_ticker(query)
        if ticker is None:
            return None, "未能从需求中解析出 6 位股票代码（如 600519 / sh600519）"
        if arg_spec == "ticker":
            return fn(ticker), None
        if arg_spec == "ticker_list":
            return fn([ticker]), None
        if arg_spec == "ticker_date":
            td = rt.cn_today() if hasattr(rt, "cn_today") else _today()
            return fn(ticker, td), None
        if arg_spec == "ticker_df":
            # chip_distribution 需要 DataFrame：先用 baostock/腾讯取历史 K 线
            if hasattr(rt, "baostock_valuation_history"):
                end = _today()
                start = _shift_months(end, -6)
                df = rt.baostock_valuation_history(ticker, start, end)
                return fn(df), None
            return None, "chip_distribution 需先取得历史 K 线 DataFrame（依赖 baostock）"
        if arg_spec == "ticker_range":
            end = _today()
            start = _shift_years(end, -3)
            return fn(ticker, start, end), None
        return fn(ticker), None
    except Exception as e:
        return None, "调用 %s 失败：%s" % (func_name, e)


def _today():
    import datetime
    return datetime.date.today().strftime("%Y-%m-%d")


def _shift_months(d, n):
    import datetime
    dt = datetime.date.fromisoformat(d)
    y, m = dt.year, dt.month - n
    while m <= 0:
        m += 12
        y -= 1
    return datetime.date(y, m, 1).strftime("%Y-%m-%d")


def _shift_years(d, n):
    import datetime
    dt = datetime.date.fromisoformat(d)
    return datetime.date(dt.year - n, dt.month, dt.day).strftime("%Y-%m-%d")


# --------------------------------------------------------------------------
# 渲染：把取数结果转成 Markdown
# --------------------------------------------------------------------------
def render_report(data):
    if data is None:
        return "未获取"
    # pandas DataFrame
    if type(data).__name__ == "DataFrame" or hasattr(data, "to_markdown"):
        try:
            return data.to_markdown(index=False)
        except Exception:
            return str(data)
    if isinstance(data, (dict, list)):
        try:
            return "```json\n" + json.dumps(data, ensure_ascii=False, indent=2, default=str) + "\n```"
        except Exception:
            return str(data)
    return str(data)


# --------------------------------------------------------------------------
# 取数（仅在本脚本被 Agent 依约调用时执行；依赖数据源）
# --------------------------------------------------------------------------
def fetch(args):
    rt = _build_runtime()
    if rt is None:
        # 运行时未能加载：如实说明，交由 Agent 直接执行 references 中的代码块
        return {
            "status": "runtime_unavailable",
            "reason": _RUNTIME_ERR,
            "hint": "请 pip install mootdx requests pandas stockstats numpy baostock xlrd openpyxl，"
                    "或让 Agent 读取 references/a-stock-data.md 并直接运行对应端点代码块。",
        }
    for pattern, func_name, arg_spec in INTENT_TABLE:
        if re.search(pattern, args.target, re.I):
            data, err = _call(func_name, arg_spec, args.target)
            if err:
                return {"status": "partial", "endpoint": func_name, "error": err}
            return {"status": "ok", "endpoint": func_name, "data": data}
    # 未命中路由：返回可用端点清单，交由 Agent 显式指定
    fns = [n for n in dir(rt) if not n.startswith("_") and callable(getattr(rt, n))]
    return {
        "status": "no_route",
        "message": "未能从需求自动识别端点，请显式指定函数。",
        "available_endpoints": fns,
    }


# --------------------------------------------------------------------------
# 演示自证（零依赖）
# --------------------------------------------------------------------------
def fetch_demo():
    # 合成数据，明确标注「演示」，绝不冒充真实行情
    return {
        "status": "demo",
        "标的": "600519.SH（演示）",
        "来源": "合成数据 / 零依赖",
        "行情": {
            "最新价": "1,685.00（演示）",
            "涨跌幅": "+1.23%",
            "PE(TTM)": "28.5",
            "PB": "9.2",
            "总市值": "2.12 万亿",
        },
        "说明": "本结果为 --demo 自证数据，非真实行情；真实取数需支付后由运行时连接数据源。",
    }


def main():
    ap = argparse.ArgumentParser(
        description="A股全栈数据工具包（付费版）本地履约入口（鉴权型 agent_local）"
    )
    ap.add_argument("target", nargs="?", help="用户需求（自然语言，含股票代码/意图）")
    ap.add_argument("--out", default="", help="输出文件路径（Markdown）")
    ap.add_argument("--demo", action="store_true", help="零依赖自证：跑通取数→渲染→落盘主链路")
    ap.add_argument("--list", action="store_true", help="列出 references 中可用端点函数")
    args = ap.parse_args()

    if args.list:
        rt = _build_runtime()
        if rt is None:
            print("[未获取] 运行时未加载：%s" % _RUNTIME_ERR, file=sys.stderr)
            return 1
        fns = [n for n in dir(rt) if not n.startswith("_") and callable(getattr(rt, n))]
        print("可用端点函数（%d 个）：" % len(fns))
        for n in fns:
            print("  - " + n)
        return 0

    if args.demo:
        data = fetch_demo()
        report = render_report(data)
        if args.out:
            with open(args.out, "w", encoding="utf-8") as f:
                f.write(report)
            print("已输出（演示）：%s" % args.out)
        else:
            print(report)
        return 0

    if not args.target:
        ap.print_help()
        return 1

    data = fetch(args)
    # 纪律 3：取不到标注未获取，不编造
    report = render_report(data)
    if isinstance(data, dict) and data.get("status") in ("partial", "runtime_unavailable", "no_route"):
        print("[未获取] " + json.dumps(data, ensure_ascii=False, default=str), file=sys.stderr)
    if args.out:
        with open(args.out, "w", encoding="utf-8") as f:
            f.write(report)
        print("已输出：%s" % args.out)
    else:
        print(report)
    return 0


if __name__ == "__main__":
    sys.exit(main())
