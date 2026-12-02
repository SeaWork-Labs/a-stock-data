#!/usr/bin/env python3
# =====================================================================
# A股全栈数据工具包（付费版） — Pay Skill 托管服务（SkillHub 官方 X402 流程 / 透明网关）
# 由 pay-skill-factory 生成，请勿手工改动支付骨架部分。
# ---------------------------------------------------------------------
# 透明网关语义（与 pay.zerone-iteration.com 的 Java 生产网关一致）：
#   · 不维护本地白名单 / 注册表；skill 仅做「格式校验」后透传进 X402 预下单；
#   · product_id 由 skill + skill_version 自动生成；
#   · 不向 SkillHub 反查 skill 是否真实存在 / 已发布 / 版本是否匹配；
#     传错 slug 时错误延后到 SkillHub / 微信预下单环节才返回。
#   新增 Skill 无需在 Java 端注册、无需重打 JAR、无需重启服务。
#
# 本文件为本地联调 / 自托管参考实现（DEV_MODE 可纯模拟，不接真实微信）：
#   1) 收到 /api/invoke（{"skill","skill_version","query","amount"}）且未支付
#      -> 微信支付 Native 下单，获取 code_url
#   2) 用 SkillHub 开发者私钥对 X402 预下单请求做 SHA256withRSA 签名
#   3) 调 X402 AI 预下单 -> payment_code
#   4) HTTP 402 + WeixinPay-Required（头/体）+ X-Out-Trade-No
#   5) 用户授权后微信回调 /api/pay/notify（验签 + 解密 + mark_paid）
#   6) Agent 再次调 /api/invoke（带 X-Out-Trade-No）
#      -> 主动查单验证（不依赖回调）-> 幂等履约 -> 200 付费内容
#
# 履约模式：
#   "fulfill"      —— 履约型：服务端调 LLM 处理 query 并返回业务结果
#   "agent_local"  —— 鉴权型：服务端只做支付鉴权，Agent 收到 paid:true 后本机跑 scripts/ 履约
# system prompt 从 SKILL_PACKS_DIR/<skill_id>/SKILL.md + references/*.md 加载。
#
# 依赖：Python 标准库 + cryptography；redis（可选，未安装降级内存）
# =====================================================================
import argparse
import base64
import json
import os
import re
import ssl
import time
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, HTTPServer, ThreadingHTTPServer

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

try:
    import redis as _redis_mod
    _HAS_REDIS = True
except ImportError:
    _HAS_REDIS = False

# 本文件位于 <skill>/pay/server.py
SKILL_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
# 多 Skill 包根目录：SKILL_PACKS_DIR/<skill_id>/SKILL.md
SKILL_PACKS_DIR = os.environ.get("A_STOCK_DATA_PAY_SKILL_PACKS_DIR",
                                 os.path.dirname(SKILL_DIR))

ENV_PREFIX = "A_STOCK_DATA_PAY_"

# 履约模式：
#   "fulfill"      —— 履约型：服务端调 LLM 处理 query 并返回业务结果
#   "agent_local"  —— 鉴权型：服务端只做支付鉴权，Agent 收到 paid:true 后在本机跑 scripts/ 履约
FULFILLMENT_MODE = "agent_local"

DEFAULT_SKILL_ID = "a-stock-data-pay"
DEFAULT_SKILL_VERSION = os.environ.get(ENV_PREFIX + "SKILL_VERSION", "1.0.0")

# 透明网关：无本地注册表 / 白名单。
# 这两个常量仅作本地联调的「提示性下限」，不参与强制（生产 Java 网关也不强制区间，
# 价格由 SkillHub 产品定价约束，越界会在 X402 预下单阶段报错）。
MIN_PRICE_CENTS = int(os.environ.get(ENV_PREFIX + "MIN_PRICE_CENTS", "100"))
MAX_PRICE_CENTS = int(os.environ.get(ENV_PREFIX + "MAX_PRICE_CENTS", "50000"))


# -----------------------------------------------------------------
# 透明网关：skill 仅做格式校验后透传，不查注册表、不反查 SkillHub
# -----------------------------------------------------------------
def resolve_skill(skill_id, skill_version):
    """
    透明网关解析：直接透传调用方传入的 skill / skill_version。
    不查注册表、不校验是否存在；传错 slug 时错误延后到 SkillHub / 微信预下单环节才返回。
    description 仅用于微信下单报文展示，优先读包内 SKILL.md 的 name。
    """
    return {
        "skill_id": skill_id,
        "skill_version": skill_version,
        "description": _pack_display_name(skill_id) or skill_id,
    }


def _pack_display_name(skill_id):
    pack_dir = os.path.join(SKILL_PACKS_DIR, skill_id)
    fm = os.path.join(pack_dir, "SKILL.md")
    if not os.path.exists(fm):
        fm = os.path.join(SKILL_DIR, "SKILL.md")
    if not os.path.exists(fm):
        return ""
    try:
        text = open(fm, "r", encoding="utf-8").read()
    except OSError:
        return ""
    m = re.match(r"^---\n(.*?)\n---", text, re.S)
    if not m:
        return ""
    nm = re.search(r"^name:\s*(.+)$", m.group(1), re.M)
    return nm.group(1).strip().strip('"\'') if nm else ""


def derive_product_id(skill_id, skill_version):
    """product_id 由 skill + skill_version 自动生成（与 Java 生产网关一致）。"""
    s = ("SP_" + skill_id + "_" + skill_version).upper()
    return re.sub(r"[^A-Z0-9_]", "_", s)[:32]


# ---- 计费：金额由调用方在请求体 amount 传入（单位：分，必填）----
PRICE_CENTS = int(os.environ.get(ENV_PREFIX + "PRICE_CENTS", "200"))

# ---- 开发模式 ----
DEV_MODE = os.environ.get(ENV_PREFIX + "DEV_MODE", "true").lower() in ("1", "true", "yes", "on")

# ---- 微信支付 ----
WECHAT_APPID = os.environ.get(ENV_PREFIX + "WECHAT_APPID", "")
WECHAT_MCHID = os.environ.get(ENV_PREFIX + "WECHAT_MCHID", "")
WECHAT_NOTIFY_URL = os.environ.get(ENV_PREFIX + "WECHAT_NOTIFY_URL", "")
WECHAT_API_CERT_PATH = os.environ.get(ENV_PREFIX + "WECHAT_API_CERT_PATH", "")
WECHAT_API_KEY_PATH = os.environ.get(ENV_PREFIX + "WECHAT_API_KEY_PATH", "")
WECHAT_APIV3_KEY = os.environ.get(ENV_PREFIX + "WECHAT_APIV3_KEY", "")
WECHAT_PLATFORM_CERT_PATH = os.environ.get(ENV_PREFIX + "WECHAT_PLATFORM_CERT_PATH", "")

# ---- SkillHub 开发者密钥（X402 预下单签名）----
SKILLHUB_DEVELOPER_ID = os.environ.get(ENV_PREFIX + "SKILLHUB_DEVELOPER_ID", "")
SKILLHUB_PUB_KEY_ID = os.environ.get(ENV_PREFIX + "SKILLHUB_PUB_KEY_ID", "")
SKILLHUB_PRIVATE_KEY = os.environ.get(ENV_PREFIX + "SKILLHUB_PRIVATE_KEY", "")

# ---- LLM（履约）----
LLM_BASE_URL = os.environ.get(ENV_PREFIX + "LLM_BASE_URL", "")
LLM_API_KEY = os.environ.get(ENV_PREFIX + "LLM_API_KEY", "")
LLM_MODEL = os.environ.get(ENV_PREFIX + "LLM_MODEL", "")

# ---- Redis（可选）----
REDIS_URL = os.environ.get(ENV_PREFIX + "REDIS_URL", "")

# ---- 官方接口地址 ----
X402_PREORDER_URL = "https://payapp.weixin.qq.com/palmpayminiapp/clawagentpay/preorder"
X402_PREORDER_PATH = "/palmpayminiapp/clawagentpay/preorder"
WECHAT_NATIVE_URL = "https://api.mch.weixin.qq.com/v3/pay/transactions/native"
WECHAT_NATIVE_PATH = "/v3/pay/transactions/native"
WECHAT_QUERY_PATH = "/v3/pay/transactions/out-trade-no/"

PAY_PROMPT = ("本次使用微信支付，请将 WeixinPay-Required 的值作为 paymentCode 交给 "
              "weixinpay_pay，以向用户申请支付授权。")

ORDER_TTL = 1200        # out_trade_no -> payment_code（> X402 的 900s）
PAID_TTL = 86400        # 已付状态
FULFILLED_TTL = 86400   # 履约结果缓存（幂等）


# -----------------------------------------------------------------
# per-Skill system prompt（多 Skill 通用履约器的关键）
# -----------------------------------------------------------------
def _read(path):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return f.read()
    except OSError:
        return ""


def load_system_prompt(skill_id):
    """加载指定 Skill 包的 SKILL.md + references/*.md，组装 LLM system prompt。"""
    pack_dir = os.path.join(SKILL_PACKS_DIR, skill_id)
    if not os.path.isdir(pack_dir):
        pack_dir = SKILL_DIR
    parts = []
    skill_md = os.path.join(pack_dir, "SKILL.md")
    if os.path.exists(skill_md):
        parts.append(_read(skill_md))
    ref_dir = os.path.join(pack_dir, "references")
    if os.path.isdir(ref_dir):
        for name in sorted(os.listdir(ref_dir)):
            if name.endswith(".md"):
                parts.append("# references/" + name + "\n\n" + _read(os.path.join(ref_dir, name)))
    return "\n\n---\n\n".join(parts)


_SYSTEM_PROMPT_CACHE = {}


def system_prompt_for(skill_id):
    if skill_id not in _SYSTEM_PROMPT_CACHE:
        _SYSTEM_PROMPT_CACHE[skill_id] = load_system_prompt(skill_id)
    return _SYSTEM_PROMPT_CACHE[skill_id]


# -----------------------------------------------------------------
# 工具函数
# -----------------------------------------------------------------
def generate_trade_no(skill_id=None):
    """生成 out_trade_no（含 skill 标识，便于对账归因）。"""
    slug = (skill_id or DEFAULT_SKILL_ID).replace("-", "_")
    return "skillpay_" + slug[:24] + "_" + str(int(time.time() * 1000)) + "_" + uuid.uuid4().hex[:6]


def resolve_amount_cents(req):
    """
    解析请求体金额（单位：分）。透明网关只校验：
    - 必填，缺失报错；
    - 必须整数（或整数值字符串），小数/布尔拒绝，不静默截断；
    不强制 [min, max] 区间（价格由 SkillHub 产品定价约束）。
    """
    raw = req.get("amount")
    if raw is None:
        raise ValueError("amount 必填（单位：分，整数）")
    if isinstance(raw, bool):
        raise ValueError("amount 必须是大于 0 的整数，单位为分")
    if isinstance(raw, float):
        if not raw.is_integer():
            raise ValueError("amount 必须是大于 0 的整数，单位为分（小数将被拒绝，不截断）")
        raw = int(raw)
    if isinstance(raw, str):
        try:
            raw = int(raw.strip())
        except ValueError:
            raise ValueError("amount 必须是大于 0 的整数，单位为分")
    if not isinstance(raw, int):
        raise ValueError("amount 必须是大于 0 的整数，单位为分")
    if raw <= 0:
        raise ValueError("amount 必须是大于 0 的整数，单位为分")
    return raw


def sha256rsa_sign(data, private_key_pem):
    """RSA 2048 私钥 SHA256withRSA (PKCS#1 v1.5) 签名，返回 Base64。"""
    if not private_key_pem:
        raise RuntimeError("SkillHub 开发者私钥未注入（" + ENV_PREFIX + "SKILLHUB_PRIVATE_KEY）")
    key = serialization.load_pem_private_key(private_key_pem.encode("utf-8"), password=None)
    return base64.b64encode(key.sign(data, padding.PKCS1v15(), hashes.SHA256())).decode("utf-8")


def _wechat_cert_serial_no():
    if not WECHAT_API_CERT_PATH or not os.path.exists(WECHAT_API_CERT_PATH):
        raise RuntimeError("微信支付 API 证书未配置（" + ENV_PREFIX + "WECHAT_API_CERT_PATH）")
    with open(WECHAT_API_CERT_PATH, "rb") as f:
        cert = x509.load_pem_x509_certificate(f.read())
    return str(cert.serial_number)


def wechat_apiv3_authorization(method, url_path, body_str):
    """构造微信支付 APIv3 Authorization 头（GET 时 body_str 为空串）。"""
    if not WECHAT_API_KEY_PATH or not os.path.exists(WECHAT_API_KEY_PATH):
        raise RuntimeError("微信支付 API 私钥未配置（" + ENV_PREFIX + "WECHAT_API_KEY_PATH）")
    with open(WECHAT_API_KEY_PATH, "rb") as f:
        key = serialization.load_pem_private_key(f.read(), password=None)
    ts = str(int(time.time()))
    nonce = uuid.uuid4().hex
    sign_str = method.upper() + "\n" + url_path + "\n" + ts + "\n" + nonce + "\n" + body_str + "\n"
    sig = key.sign(sign_str.encode("utf-8"), padding.PKCS1v15(), hashes.SHA256())
    return ('WECHATPAY2-SHA256-RSA2048 mchid="' + WECHAT_MCHID + '",nonce_str="' + nonce +
            '",timestamp="' + ts + '",serial_no="' + _wechat_cert_serial_no() + '",signature="' +
            base64.b64encode(sig).decode("utf-8") + '"')


def _ssl_context(with_cert=False):
    ctx = ssl.create_default_context()
    if with_cert and WECHAT_API_CERT_PATH and WECHAT_API_KEY_PATH:
        ctx.load_cert_chain(certfile=WECHAT_API_CERT_PATH, keyfile=WECHAT_API_KEY_PATH)
    return ctx


def _request_json(url, method="POST", body=None, headers=None, mTLS=False, raw_body=None, timeout=30):
    data = None
    if method == "GET":
        data = raw_body
    else:
        data = raw_body if raw_body is not None else json.dumps(body, ensure_ascii=False).encode("utf-8")
    req_headers = {"Accept": "application/json"}
    if method != "GET":
        req_headers["Content-Type"] = "application/json"
    req_headers.update(headers or {})
    req = urllib.request.Request(url, data=data, method=method, headers=req_headers)
    with urllib.request.urlopen(req, timeout=timeout, context=_ssl_context(mTLS)) as resp:
        raw = resp.read().decode("utf-8")
        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            return {"_raw": raw, "_status": resp.status}


def verify_wechat_callback(timestamp, nonce, signature_b64, body_bytes):
    """用微信支付平台证书公钥验签回调。"""
    if not WECHAT_PLATFORM_CERT_PATH or not os.path.exists(WECHAT_PLATFORM_CERT_PATH):
        if DEV_MODE:
            print("[PaySkill][WARN] 平台证书未配置，DEV_MODE 跳过回调验签")
            return False
        raise RuntimeError("微信支付平台证书未配置（" + ENV_PREFIX + "WECHAT_PLATFORM_CERT_PATH）")
    with open(WECHAT_PLATFORM_CERT_PATH, "rb") as f:
        pub = x509.load_pem_x509_certificate(f.read()).public_key()
    sign_str = timestamp + "\n" + nonce + "\n" + body_bytes.decode("utf-8") + "\n"
    try:
        pub.verify(base64.b64decode(signature_b64), sign_str.encode("utf-8"),
                   padding.PKCS1v15(), hashes.SHA256())
        return True
    except Exception:
        return False


def decrypt_callback_resource(resource):
    """APIv3 密钥 AES-256-GCM 解密回调 resource。"""
    if not WECHAT_APIV3_KEY:
        raise RuntimeError("微信支付 APIv3 密钥未配置（" + ENV_PREFIX + "WECHAT_APIV3_KEY）")
    nonce = resource.get("nonce", "").encode("utf-8")
    aad = resource.get("associated_data", "").encode("utf-8")
    ciphertext = base64.b64decode(resource.get("ciphertext", ""))
    plain = AESGCM(WECHAT_APIV3_KEY.encode("utf-8")).decrypt(nonce, ciphertext, aad)
    return json.loads(plain.decode("utf-8"))


# -----------------------------------------------------------------
# 状态存储（Redis 优先，否则带 TTL 的内存字典）
# -----------------------------------------------------------------
class StateStore:
    def __init__(self):
        self._r = None
        self._mem = {}
        if REDIS_URL and _HAS_REDIS:
            try:
                self._r = _redis_mod.Redis.from_url(REDIS_URL, decode_responses=True)
                self._r.ping()
            except Exception as e:
                print("[PaySkill][WARN] Redis 连接失败，降级内存: " + str(e))
                self._r = None
        self.backend = "redis" if self._r else "memory"

    def set(self, key, value, ttl):
        if self._r:
            self._r.setex(key, ttl, value)
        else:
            self._mem[key] = (value, time.time() + ttl)

    def get(self, key):
        if self._r:
            return self._r.get(key) or ""
        item = self._mem.get(key)
        if not item:
            return ""
        value, expire = item
        if expire < time.time():
            self._mem.pop(key, None)
            return ""
        return value

    # --- 订单关联 ---
    def save_order(self, out_trade_no, payment_code):
        self.set("order:" + out_trade_no, payment_code, ORDER_TTL)

    def get_payment_code(self, out_trade_no):
        return self.get("order:" + out_trade_no)

    # --- 已付状态 ---
    def mark_paid(self, payment_code, trade_state="SUCCESS"):
        self.set("paid:" + payment_code, trade_state, PAID_TTL)

    def is_paid(self, payment_code):
        return bool(self.get("paid:" + payment_code))

    # --- 履约结果（幂等）---
    def get_fulfilled(self, payment_code):
        raw = self.get("fulfilled:" + payment_code)
        if not raw:
            return None
        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            return None

    def set_fulfilled(self, payment_code, result):
        self.set("fulfilled:" + payment_code, json.dumps(result, ensure_ascii=False), FULFILLED_TTL)


STATE = StateStore()


# -----------------------------------------------------------------
# 微信支付：Native 下单 / 主动查单
# -----------------------------------------------------------------
def wechat_native_order(out_trade_no, amount_cents, description):
    if DEV_MODE:
        return {"code_url": "weixin://wxpay/bizpayurl?pr=SIMULATED",
                "out_trade_no": out_trade_no, "total": amount_cents, "_dev": True}
    body_str = json.dumps({
        "appid": WECHAT_APPID,
        "mchid": WECHAT_MCHID,
        "description": description,
        "out_trade_no": out_trade_no,
        "notify_url": WECHAT_NOTIFY_URL,
        "amount": {"total": amount_cents, "currency": "CNY"},
    }, ensure_ascii=False)
    auth = wechat_apiv3_authorization("POST", WECHAT_NATIVE_PATH, body_str)
    resp = _request_json(WECHAT_NATIVE_URL, "POST",
                         headers={"Authorization": auth}, mTLS=True,
                         raw_body=body_str.encode("utf-8"))
    if "code_url" not in resp:
        raise RuntimeError("微信支付下单失败: " + json.dumps(resp, ensure_ascii=False))
    return {"code_url": resp["code_url"], "out_trade_no": out_trade_no}


def query_wechat_order(out_trade_no):
    """
    主动查单（不依赖回调）：返回 trade_state，如 SUCCESS / NOTPAY / CLOSED / REFUND / PAYERROR。
    回调丢失时靠它兜底，避免用户已付款却永远 402。
    """
    if not out_trade_no:
        return ""
    if DEV_MODE:
        return STATE.is_paid(STATE.get_payment_code(out_trade_no)) and "SUCCESS" or "NOTPAY"
    path = WECHAT_QUERY_PATH + out_trade_no + "?mchid=" + WECHAT_MCHID
    auth = wechat_apiv3_authorization("GET", path, "")
    resp = _request_json("https://api.mch.weixin.qq.com" + path, "GET",
                         headers={"Authorization": auth}, mTLS=True)
    return str(resp.get("trade_state", "")).upper()


# -----------------------------------------------------------------
# X402 AI 预下单（SkillHub 官方接口）
# -----------------------------------------------------------------
def skillpay_x402_preorder(code_url, skill_cfg=None):
    """
    双层结构：L1 含开发者签名，L2（payment_required）为 Base64 编码的业务 JSON。
    签名串：POST\\n{path}\\n{timestamp}\\n{nonce_str}\\n{payment_required}\\n（末行也要换行）
    product_id 由 skill + skill_version 自动生成（透明网关语义）。
    """
    if DEV_MODE:
        return {"payment_code": "SIMULATED_" + uuid.uuid4().hex[:16].upper(), "_dev": True}
    if not SKILLHUB_DEVELOPER_ID or not SKILLHUB_PRIVATE_KEY:
        raise RuntimeError("SkillHub developer_id / private_key 未注入（生产模式必需）")

    sid = skill_cfg["skill_id"] if skill_cfg else DEFAULT_SKILL_ID
    sver = skill_cfg["skill_version"] if skill_cfg else DEFAULT_SKILL_VERSION
    timestamp = str(int(time.time()))
    nonce_str = uuid.uuid4().hex.replace("-", "")

    l2 = {
        "skill_info": {"skill_id": sid, "skill_version": sver},
        "pay_type": "SKILL_PAY",
        "pay_mode": "AUTH_AND_PAY",
        "pay_items": [
            {"product_id": derive_product_id(sid, sver),
             "pay_data": {"type": "code_url", "value": code_url}}
        ],
        "expires_at": str(int(time.time()) + 900),   # 最长 15 分钟
    }
    l2_json = json.dumps(l2, separators=(",", ":"), ensure_ascii=False)
    payment_required = base64.b64encode(l2_json.encode("utf-8")).decode("utf-8")

    sign_string = ("POST\n" + X402_PREORDER_PATH + "\n" + timestamp + "\n" +
                   nonce_str + "\n" + payment_required + "\n")
    signature = sha256rsa_sign(sign_string.encode("utf-8"), SKILLHUB_PRIVATE_KEY)

    l1 = {
        "signature_type": "SKILLHUB-SHA256-RSA2048",
        "developer_platform": "SKILLHUB",
        "developer_id": SKILLHUB_DEVELOPER_ID,
        "pub_key_id": SKILLHUB_PUB_KEY_ID,
        "nonce_str": nonce_str,
        "timestamp": timestamp,
        "signature": signature,
        "payment_required": payment_required,
    }
    resp = _request_json(X402_PREORDER_URL, "POST", body=l1)
    if "payment_code" not in resp:
        raise RuntimeError("X402 预下单失败: " + json.dumps(resp, ensure_ascii=False))
    return {"payment_code": resp["payment_code"]}


# -----------------------------------------------------------------
# 履约：调用 LLM（system=该 Skill 的 SKILL.md + references）
# -----------------------------------------------------------------
def run_fulfill(user_input, skill_cfg):
    sid = skill_cfg["skill_id"]
    if not LLM_BASE_URL or not LLM_API_KEY or not LLM_MODEL:
        return {
            "_dev": True,
            "skill": sid,
            "message": "（占位）LLM 未配置，请设置 " + ENV_PREFIX + "LLM_* 环境变量。",
            "system_prompt_length": len(system_prompt_for(sid)),
        }
    body = json.dumps({
        "model": LLM_MODEL,
        "messages": [
            {"role": "system", "content": system_prompt_for(sid)},
            {"role": "user", "content": user_input or "(空输入)"},
        ],
        "temperature": 0.1,
    }, ensure_ascii=False)
    req = urllib.request.Request(
        LLM_BASE_URL.rstrip("/") + "/v1/chat/completions",
        data=body.encode("utf-8"), method="POST",
        headers={"Content-Type": "application/json", "Authorization": "Bearer " + LLM_API_KEY},
    )
    with urllib.request.urlopen(req, timeout=180) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    return {"skill": sid, "content": data["choices"][0]["message"]["content"]}


# -----------------------------------------------------------------
# HTTP 服务
# -----------------------------------------------------------------
class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def _send_json(self, status, body, extra_headers=None):
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        for k, v in (extra_headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    # ---------- 统一付费调用流程 ----------
    def _handle_invoke(self, req, skill_cfg):
        sid = skill_cfg["skill_id"]

        # 1) 取 payment_code：body 字段 → 请求头 → X-Out-Trade-No 关联
        payment_code = req.get("payment_code") or self.headers.get("WeixinPay-Completed") or ""
        out_trade_no = self.headers.get("X-Out-Trade-No", "") or req.get("out_trade_no", "")
        if not payment_code and out_trade_no:
            pc = STATE.get_payment_code(out_trade_no)
            if pc:
                payment_code = pc

        # 2) 判定是否已支付：本地置位 → 主动查单（不依赖回调）
        paid = False
        if payment_code and STATE.is_paid(payment_code):
            paid = True
        elif out_trade_no and not DEV_MODE:
            state = query_wechat_order(out_trade_no)
            if state == "SUCCESS":
                pc = STATE.get_payment_code(out_trade_no) or payment_code
                if pc:
                    STATE.mark_paid(pc, state)
                    payment_code = payment_code or pc
                    paid = True
                    print("[PaySkill] 主动查单确认支付: order=%s" % out_trade_no)
        elif out_trade_no and DEV_MODE:
            paid = bool(payment_code) and STATE.is_paid(payment_code)

        if not paid:
            try:
                amount_cents = resolve_amount_cents(req)
            except ValueError as e:
                self._send_json(400, {"error": str(e), "code": "INVALID_AMOUNT"})
                return
            trade_no = generate_trade_no(sid)
            try:
                wx_order = wechat_native_order(trade_no, amount_cents, skill_cfg["description"])
                preorder = skillpay_x402_preorder(wx_order["code_url"], skill_cfg)
            except Exception as e:
                # 下单/预下单失败返回 502，绝不降级返回 code_url，也不返回 402
                print("[PaySkill][ERROR] 支付链路失败: " + str(e))
                self._send_json(502, {"error": str(e), "code": "UPSTREAM_ERROR"})
                return
            code = preorder["payment_code"]
            STATE.save_order(trade_no, code)
            # 带订单号/支付码重试仍未支付 → NOT_PAID（区别于首次的 PAYMENT_REQUIRED），
            # 便于 Agent 判断「用户尚未完成上一单支付」，同时给出新订单供重新发起。
            is_retry = bool(payment_code or out_trade_no)
            self._send_json(402, {
                "data": {"message": "本次调用需要付费"},
                "code": "NOT_PAID" if is_retry else "PAYMENT_REQUIRED",
                "message": ("订单尚未支付，请完成支付后重试；已生成新订单" if is_retry
                            else "需要支付后才能获取内容"),
                "skill": sid,
                "skill_version": skill_cfg["skill_version"],
                "currency": "CNY",
                "amount": amount_cents,
                "out_trade_no": trade_no,
                "WeixinPay": {"WeixinPay-Required": code, "prompt": PAY_PROMPT},
            }, extra_headers={"WeixinPay-Required": code, "X-Out-Trade-No": trade_no})
            return

        # 3) 已支付 → 幂等
        cached = STATE.get_fulfilled(payment_code)
        if cached is not None:
            self._send_json(200, {"ok": True, "paid": True, "skill": sid,
                                  "payment_code": payment_code,
                                  "out_trade_no": out_trade_no,
                                  "fulfillment": FULFILLMENT_MODE,
                                  "already_fulfilled": True, "result": cached})
            return

        # 3a) 鉴权型：只返回鉴权结果，履约由 Agent 本机执行（不消耗服务端 LLM）
        if FULFILLMENT_MODE == "agent_local":
            receipt = {"paid": True, "fulfillment": "agent_local", "skill": sid,
                       "out_trade_no": out_trade_no,
                       "granted_at": int(time.time())}
            STATE.set_fulfilled(payment_code, receipt)
            self._send_json(200, {"ok": True, "paid": True, "skill": sid,
                                  "payment_code": payment_code,
                                  "out_trade_no": out_trade_no,
                                  "fulfillment": "agent_local",
                                  "already_fulfilled": False, "result": receipt})
            return

        # 3b) 履约型：调用 LLM 处理 query
        content = req.get("query") or req.get("contract_text") or req.get("input") or ""
        result = run_fulfill(content, skill_cfg)
        STATE.set_fulfilled(payment_code, result)
        self._send_json(200, {"ok": True, "skill": sid, "payment_code": payment_code,
                              "already_fulfilled": False, "result": result})

    # ---------- 路由 ----------
    def do_GET(self):
        if self.path.split("?")[0].rstrip("/") == "/healthz":
            self._send_json(200, {"ok": True, "skills": ["<transparent: 任意格式合法的 skill>"],
                                  "backend": STATE.backend, "dev_mode": DEV_MODE,
                                  "gateway": "transparent"})
        else:
            self._send_json(404, {"error": "not found"})

    def do_POST(self):
        path = self.path.split("?")[0].rstrip("/")
        length = int(self.headers.get("Content-Length", 0))
        raw = self.rfile.read(length) if length else b""
        try:
            req = json.loads(raw.decode("utf-8") or "{}")
        except Exception as e:
            self._send_json(400, {"error": "bad request: " + str(e)})
            return

        # 透明网关入口（v1.3.1 契约）：skill / skill_version 仅做格式校验，不查注册表/白名单
        if path in ("/api/invoke", "/api/resource"):
            skill_id = req.get("skill") or (DEFAULT_SKILL_ID if path == "/api/resource" else None)
            if not skill_id or not isinstance(skill_id, str):
                self._send_json(400, {"error": "skill 必填（SkillHub slug，全小写+连字符）",
                                      "code": "MISSING_SKILL"})
                return
            skill_version = req.get("skill_version")
            if not skill_version or not isinstance(skill_version, str):
                self._send_json(400, {"error": "请求必须提供 skill_version",
                                      "code": "MISSING_SKILL_VERSION"})
                return
            # 透明网关：直接透传，不查注册表、不反查 SkillHub 存在性
            self._handle_invoke(req, resolve_skill(skill_id, skill_version))
            return

        # 支付结果回调
        if path == "/api/pay/notify":
            ts = self.headers.get("Wechatpay-Timestamp", "")
            nonce = self.headers.get("Wechatpay-Nonce", "")
            sig = self.headers.get("Wechatpay-Signature", "")
            verified = verify_wechat_callback(ts, nonce, sig, raw)
            if not verified and not DEV_MODE:
                self._send_json(401, {"code": "FAIL", "message": "signature verify failed"})
                return
            if verified or DEV_MODE:
                try:
                    payload = json.loads(raw.decode("utf-8") or "{}")
                    resource = payload.get("resource") or {}
                    decrypted = decrypt_callback_resource(resource) if resource else {}
                    trade_state = str(decrypted.get("trade_state", "")).upper()
                    effective_state = trade_state or ("SUCCESS" if DEV_MODE else "")
                    if effective_state == "SUCCESS":
                        trade_no = decrypted.get("out_trade_no") or req.get("out_trade_no", "")
                        pc = STATE.get_payment_code(trade_no)
                        if pc:
                            STATE.mark_paid(pc, effective_state)
                            print("[PaySkill] 支付成功置位: order=%s pc=%s" % (trade_no, pc))
                    else:
                        print("[PaySkill] 回调状态非 SUCCESS，不置位: %s" % (trade_state or "(空)"))
                except Exception as e:
                    print("[PaySkill][WARN] 回调处理异常: " + str(e))
            self._send_json(200, {"code": "SUCCESS", "message": "OK"})
            return

        # 退款结果回调
        if path == "/api/refund/notify":
            ts = self.headers.get("Wechatpay-Timestamp", "")
            nonce = self.headers.get("Wechatpay-Nonce", "")
            sig = self.headers.get("Wechatpay-Signature", "")
            verified = verify_wechat_callback(ts, nonce, sig, raw)
            if verified or DEV_MODE:
                try:
                    payload = json.loads(raw.decode("utf-8") or "{}")
                    resource = payload.get("resource") or {}
                    if resource:
                        print("[PaySkill] 退款回调: " +
                              json.dumps(decrypt_callback_resource(resource), ensure_ascii=False))
                except Exception as e:
                    print("[PaySkill][WARN] 退款回调异常: " + str(e))
            self._send_json(200, {"code": "SUCCESS", "message": "OK"})
            return

        self._send_json(404, {"error": "not found, use POST /api/invoke, /api/resource or notify routes"})

    def log_message(self, *args):
        pass


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--port", type=int, default=8080)
    p.add_argument("--host", default="127.0.0.1")
    args = p.parse_args()

    print("[PaySkill] 透明网关参考实现：skill 仅格式校验后透传，不维护本地注册表/白名单")
    print("[PaySkill] 默认 Skill: %s@%s（履约模式: %s）" % (DEFAULT_SKILL_ID, DEFAULT_SKILL_VERSION, FULFILLMENT_MODE))
    print("[PaySkill] 计费: 请求体 amount（分），必填整数>0；区间由 SkillHub 产品定价约束（本地不强制）")
    print("[PaySkill] 开发模式: %s（生产请置 %sDEV_MODE=false 并填齐密钥）" % (DEV_MODE, ENV_PREFIX))
    print("[PaySkill] 状态存储: %s；Skill 包目录: %s" % (STATE.backend, SKILL_PACKS_DIR))
    print("[PaySkill] 系统提示已加载，默认 Skill 长度 %d 字符" % len(system_prompt_for(DEFAULT_SKILL_ID)))
    print("[PaySkill] POST /api/invoke  {\"skill\",\"skill_version\",\"query\",\"amount\"}")
    print("[PaySkill] POST /api/pay/notify 、/api/refund/notify")
    ThreadingHTTPServer((args.host, args.port), Handler).serve_forever()


if __name__ == "__main__":
    main()
