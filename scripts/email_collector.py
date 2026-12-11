#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
client-email-collector 核心脚本（零第三方依赖，全程只读）

整合了以下能力：
  1. diagnose       ：域名 + MX 记录识别服务商、判断授权码或软件导出兜底路线
  2. config         ：本机多账号安全配置（add / list / test / remove / clear-all）
  3. search         ：全库只读检索、正文导出、附件与内嵌图分离去重落盘、断点续传
  4. import-local   ：离线导入本地 .eml 目录或 .mbox 文件，输出同款目录与 manifest
  5. merge-manifests：合并多个邮箱各自的 manifest，供下游统一初筛

安全契约（硬性）：
  - 全程只读：仅使用 SELECT(..., readonly=True) 和 BODY.PEEK[...]。
  - 源码中无任何删信、移动、标记已读或发信功能。
  - 所有附件与正文文件名均按不可信输入净化并校验落盘目录边界。

退出码：0 成功 / 全部取到；2 参数错误或拒绝执行；3 有邮件没取到或被截断。
"""

import argparse
import glob
import hashlib
import imaplib
import io
import json
import mailbox
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unicodedata
import xml.etree.ElementTree as ET
import zipfile
from datetime import datetime, timedelta
from email import message_from_bytes
from email.header import decode_header
from email.utils import parsedate_to_datetime
from html import unescape
from getpass import getpass
from typing import Any, Dict, List, Optional, Tuple
import urllib.parse
import urllib.request

VERSION = "1.4.0"


def _tolerant_stdio() -> None:
    """中文 Windows 管道输出默认 GBK，遇到 emoji 会抛 UnicodeEncodeError；改为替换，不让输出崩掉取料。"""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")
        except (AttributeError, ValueError):
            pass


_tolerant_stdio()

MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun",
          "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]

JUNK_HINT = ("垃圾", "spam", "junk", "trash", "已删除", "deleted")

RISK_EXTS = {
    ".exe", ".scr", ".com", ".pif", ".bat", ".cmd", ".ps1", ".vbs", ".jse",
    ".wsf", ".hta", ".lnk", ".jar", ".msi", ".reg", ".dll", ".cpl", ".inf",
}

_WIN_RESERVED = (
    {"CON", "PRN", "AUX", "NUL"}
    | {"COM%d" % i for i in range(1, 10)}
    | {"LPT%d" % i for i in range(1, 10)}
)

_BAD_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f\x7f]')
_DOMAIN_RE = re.compile(r"^[A-Za-z0-9.-]+$")
_CID_RE = re.compile(r"cid:([^\"'\s<>)]+)", re.I)

HEADER_FETCH_ITEMS = "(UID FLAGS BODY.PEEK[HEADER.FIELDS (DATE FROM SUBJECT MESSAGE-ID)])"

DOC_EXTS = {
    ".pdf", ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx",
    ".csv", ".rtf", ".odt", ".ods", ".odp",
}

TRANSACTION_FILENAME_RE = re.compile(
    r"(?:^|[\s_\-\.(（\[&])(?:pi|spi|po|ci|pl|inv|awb|bl|so|si|proforma)(?:[\s_\-\.\d)）\]&]|$)"
    r"|(?:invoice|payment|remittance|swift|receipt|quotation|quote[\s_\-]?(?:sheet|list|request)?"
    r"|price[\s_\-]?list|packing[\s_\-]?list|purchase[\s_\-]?order|sales[\s_\-]?contract"
    r"|proforma[\s_\-]?invoice|commercial[\s_\-]?invoice|airway[\s_\-]?bill|bill[\s_\-]?of[\s_\-]?lading|waybill"
    r"|customs(?:[\s_\-]?(?:declaration|clearance|invoice|doc))?|clearance|debit[\s_\-]?note|credit[\s_\-]?note|bank[\s_\-]?slip|wire[\s_\-]?transfer)"
    r"|(?:发票|形式发票|商业发票|报价单|价格表|采购单|采购订单|订单确认|合同|水单|付款凭证|银行回执|回单"
    r"|装箱单|箱单|提单|运单|空运单|报关|清关|出货单|发货单|托书|订舱|舱单|草单|核销单|安检申报|物流保函|对账单)",
    re.I,
)

TRANSACTION_CONTEXT_SUBJECT_RE = re.compile(
    r"(?:报关单|报关资料|清关资料|清关单据|出口报关|进口报关|装箱单|提单|空运单|订舱|托书|水单|付款凭证|银行回单|对账单|形式发票|商业发票|采购订单"
    r"|customs[\s_\-]?(?:declaration|clearance)|packing[\s_\-]?list|commercial[\s_\-]?invoice|proforma[\s_\-]?invoice|bill[\s_\-]?of[\s_\-]?lading|airway[\s_\-]?bill|wire[\s_\-]?transfer|remittance[\s_\-]?advice)",
    re.I,
)

TRANSACTION_SENDER_ROLE_RE = re.compile(
    r"(?:^|[\s<\"'(])(?:customs|clearance|shipping|logistics|freight|forwarder|finance|accounting|billing|invoice|ap|ar|treasury)[._\-0-9]*@",
    re.I,
)

TRANSACTION_CONTENT_STRONG_TITLE_RE = re.compile(
    r"(?:中华人民共和国海关(?:出口|进口)货物报关单|海关(?:出口|进口)货物报关单|代理报关委托书"
    r"|增值税(?:专用|普通)发票|电子发票(?:（普通发票）|（增值税专用发票）)?"
    r"|银行电子回单|电子回单|付款回单|境内汇款申请书|境外汇款申请书|国内信用证"
    r"|proforma[\s_\-]?invoice|commercial[\s_\-]?invoice|customs[\s_\-]?declaration"
    r"|bill[\s_\-]?of[\s_\-]?lading|air[\s_\-]?waybill|packing[\s_\-]?list"
    r"|purchase[\s_\-]?order|sales[\s_\-]?contract|debit[\s_\-]?note|credit[\s_\-]?note"
    r"|remittance[\s_\-]?advice|payment[\s_\-]?receipt|statement[\s_\-]?of[\s_\-]?account)",
    re.I,
)

TRANSACTION_CONTENT_FIELD_PATTERNS = [
    re.compile(r"境内发货人|境内收货人", re.I),
    re.compile(r"境外收货人|境外发货人", re.I),
    re.compile(r"预录入编号|海关编号|申报单位", re.I),
    re.compile(r"提运单号|指运港|出境关别|随附单证", re.I),
    re.compile(r"合同协议号|成交方式", re.I),
    re.compile(r"单价\s*/\s*总价|价税合计|税额|开票日期", re.I),
    re.compile(r"发票代码|发票号码", re.I),
    re.compile(r"收款人账号|付款人账号|收款银行|付款金额", re.I),
    re.compile(r"\bshipper\b", re.I),
    re.compile(r"\bconsignee\b", re.I),
    re.compile(r"\bnotify\s+party\b", re.I),
    re.compile(r"\bport\s+of\s+(?:loading|discharge)\b", re.I),
    re.compile(r"\b(?:b/l|awb|invoice|p/?o)\s*(?:no\.?|number|#)\b", re.I),
    re.compile(r"\bhs\s*code\b|商品编码", re.I),
    re.compile(r"\bunit\s+price\b", re.I),
    re.compile(r"\b(?:total\s+amount|grand\s+total)\b", re.I),
    re.compile(r"\b(?:swift(?:\s+code)?|iban|beneficiary|bank\s+account)\b", re.I),
    re.compile(r"\bpayment\s+terms\b", re.I),
]

AUTO_NOTICE_RE = re.compile(
    r"(?:no-?reply|donotreply|mailer-daemon|postmaster|notifications?@|notify@|alert@|security@"
    r"|验证码|一次性验证码|安全提醒|eSecure|待批准列表|Delivery Status Notification"
    r"|Undeliverable|Automatic reply|自动回复|退信)",
    re.I,
)

TECH_DOC_HINT_RE = re.compile(
    r"(?:datasheet|data[\s_\-]?sheet|spec(?:ification)?|manual|guide|catalog(?:ue)?|brochure"
    r"|overview|calibration|test[\s_\-]?report|coc|certificate|declaration|rohs|iso"
    r"|drawing|outline|\bvs\b|comparison|手册|规格|目录|画册|认证|证书|报告|图纸|选型|参数)",
    re.I,
)


def parse_ext_list(raw: Optional[str]) -> Optional[set]:
    if not raw:
        return None
    exts = set()
    for part in re.split(r"[,，\s]+", raw.strip()):
        part = part.strip().lower()
        if not part:
            continue
        if not part.startswith("."):
            part = "." + part
        exts.add(part)
    return exts or None


def parse_keyword_list(raw: Optional[str]) -> List[str]:
    if not raw:
        return []
    return [p.strip().lower() for p in re.split(r"[,，]+", raw) if p.strip()]


def extract_preview_text_from_bytes(filename: str, payload: bytes, max_chars: int = 24000) -> str:
    """纯内存提取附件前部文本用于单据指纹识别（零第三方强依赖，失败静默返回空串）。"""
    if not payload:
        return ""
    ext = os.path.splitext(filename or "")[1].lower()
    chunks: List[str] = []
    total = 0

    def _add(text: str) -> bool:
        nonlocal total
        if not text:
            return False
        chunks.append(text)
        total += len(text)
        return total >= max_chars

    try:
        if ext in {".xlsx", ".xlsm"}:
            with zipfile.ZipFile(io.BytesIO(payload)) as zf:
                names = zf.namelist()
                targets = []
                if "xl/sharedStrings.xml" in names:
                    targets.append("xl/sharedStrings.xml")
                sheets = sorted(n for n in names if n.startswith("xl/worksheets/sheet") and n.endswith(".xml"))
                targets.extend(sheets[:2])
                for name in targets:
                    raw_xml = zf.read(name)[:512 * 1024]
                    root = ET.fromstring(raw_xml)
                    for elem in root.iter():
                        if elem.text and elem.text.strip():
                            if _add(elem.text.strip()):
                                return "\n".join(chunks)[:max_chars]
        elif ext == ".docx":
            with zipfile.ZipFile(io.BytesIO(payload)) as zf:
                if "word/document.xml" in zf.namelist():
                    raw_xml = zf.read("word/document.xml")[:512 * 1024]
                    root = ET.fromstring(raw_xml)
                    for elem in root.iter():
                        if elem.text and elem.text.strip():
                            if _add(elem.text.strip()):
                                return "\n".join(chunks)[:max_chars]
        elif ext in {".csv", ".tsv", ".txt"}:
            sample = payload[:32768]
            for enc in ("utf-8-sig", "gb18030", "latin-1"):
                try:
                    return sample.decode(enc)[:max_chars]
                except Exception:
                    continue
        elif ext == ".pdf":
            try:
                from pypdf import PdfReader  # type: ignore
                reader = PdfReader(io.BytesIO(payload))
                for page in reader.pages[:2]:
                    txt = page.extract_text() or ""
                    if _add(txt):
                        break
            except Exception:
                return ""
    except Exception:
        return ""
    return "\n".join(chunks)[:max_chars]


def detect_transaction_content(filename: str, payload: Optional[bytes]) -> Optional[str]:
    """落盘前按文件内容结构指纹识别报关单/发票/提单/箱单/合同/水单（无视文件名）。"""
    if not payload:
        return None
    preview = extract_preview_text_from_bytes(filename, payload)
    if not preview:
        return None
    if TRANSACTION_CONTENT_STRONG_TITLE_RE.search(preview):
        return "content_transaction_doc"
    if TECH_DOC_HINT_RE.search(filename or ""):
        return None
    hits = sum(1 for pat in TRANSACTION_CONTENT_FIELD_PATTERNS if pat.search(preview))
    if hits >= 3:
        return "content_transaction_doc"
    return None


def classify_attachment_skip(
    filename: str,
    kind: str,
    *,
    allowed_exts: Optional[set] = None,
    skip_transaction_docs: bool = False,
    exclude_keywords: Optional[List[str]] = None,
    subject: str = "",
    sender: str = "",
) -> Optional[str]:
    """判断普通附件是否按扩展名、文件名黑名单或邮件单据上下文跳过；内嵌图交给 inline 逻辑。"""
    if kind != "attachment":
        return None
    if allowed_exts is not None:
        ext = os.path.splitext(filename or "")[1].lower()
        if ext not in allowed_exts:
            return "non_doc_ext" if allowed_exts == DOC_EXTS else "ext_filtered"
    if skip_transaction_docs and TRANSACTION_FILENAME_RE.search(filename or ""):
        return "transaction_doc"
    if skip_transaction_docs and not TECH_DOC_HINT_RE.search(filename or ""):
        if (subject and TRANSACTION_CONTEXT_SUBJECT_RE.search(subject)) or (
            sender and TRANSACTION_SENDER_ROLE_RE.search(sender)
        ):
            return "transaction_context"
    if exclude_keywords:
        low = (filename or "").lower()
        if any(kw in low for kw in exclude_keywords):
            return "filename_excluded"
    return None

BUILTIN_IMAP = {
    "qq.com": ("QQ 邮箱", "imap.qq.com", 993, "卡片 1 · QQ 邮箱", "auth_code", False),
    "foxmail.com": ("QQ / Foxmail 个人邮箱", "imap.qq.com", 993, "卡片 1 · QQ 邮箱", "auth_code", False),
    "vip.qq.com": ("QQ 邮箱 VIP", "imap.qq.com", 993, "卡片 1 · QQ 邮箱", "auth_code", False),
    "163.com": ("网易 163 邮箱", "imap.163.com", 993, "卡片 2 · 网易个人邮箱", "auth_code", False),
    "126.com": ("网易 126 邮箱", "imap.126.com", 993, "卡片 2 · 网易个人邮箱", "auth_code", False),
    "yeah.net": ("网易 yeah.net 邮箱", "imap.yeah.net", 993, "卡片 2 · 网易个人邮箱", "auth_code", False),
    "vip.163.com": ("网易 VIP 163 邮箱", "imap.vip.163.com", 993, "卡片 2 · 网易个人邮箱", "auth_code", False),
    "vip.126.com": ("网易 VIP 126 邮箱", "imap.vip.126.com", 993, "卡片 2 · 网易个人邮箱", "auth_code", False),
    "188.com": ("网易 188 邮箱", "imap.188.com", 993, "卡片 2 · 网易个人邮箱", "auth_code", False),
    "gmail.com": ("Gmail 个人邮箱", "imap.gmail.com", 993, "卡片 6 · Gmail 个人", "auth_code", False),
    "googlemail.com": ("Gmail 个人邮箱", "imap.gmail.com", 993, "卡片 6 · Gmail 个人", "auth_code", False),
    "outlook.com": ("微软个人 Outlook（已停用密码连 IMAP）", None, 993, "卡片 7 · 微软/谷歌兜底", "client_export", False),
    "hotmail.com": ("微软个人 Hotmail（已停用密码连 IMAP）", None, 993, "卡片 7 · 微软/谷歌兜底", "client_export", False),
    "live.com": ("微软个人邮箱（已停用密码连 IMAP）", None, 993, "卡片 7 · 微软/谷歌兜底", "client_export", False),
}

ID_COMMAND_DOMAINS = ("163.com", "126.com", "yeah.net", "vip.163.com", "vip.126.com", "188.com")


# ============================================================
# 通用工具：编码 / IMAP UTF-7 / 净化 / 路径
# ============================================================
def decode_str(raw: Any) -> str:
    """解码 RFC2047 编码头或字节串。"""
    if raw is None:
        return ""
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8", errors="ignore")
    s = str(raw)
    if "=?" not in s:
        return s
    out: List[str] = []
    try:
        for chunk, enc in decode_header(s):
            if isinstance(chunk, bytes):
                out.append(decode_bytes(chunk, enc))
            else:
                out.append(chunk)
        return "".join(out)
    except Exception:
        return s


def decode_bytes(raw: bytes, charset: Optional[str]) -> str:
    if not raw:
        return ""
    for enc in [charset, "utf-8", "gb18030", "big5", "latin-1"]:
        if not enc:
            continue
        try:
            return raw.decode(enc)
        except Exception:
            continue
    return raw.decode("utf-8", "ignore")


def decode_imap_utf7(name: str) -> str:
    """把 IMAP modified UTF-7（如 &V4NXPpCuTvY-）解码为可读中文。"""
    if not name or "&" not in name:
        return name
    res: List[str] = []
    i = 0
    n = len(name)
    while i < n:
        ch = name[i]
        if ch != "&":
            res.append(ch)
            i += 1
            continue
        end = name.find("-", i + 1)
        if end == -1:
            res.append(name[i:])
            break
        if end == i + 1:
            res.append("&")
            i = end + 1
            continue
        b64 = name[i + 1:end].replace(",", "/")
        pad = (-len(b64)) % 4
        try:
            import base64
            raw = base64.b64decode(b64 + "=" * pad)
            res.append(raw.decode("utf-16-be"))
        except Exception:
            res.append(name[i:end + 1])
        i = end + 1
    return "".join(res)


def safe_filename(name: str, fallback: str = "attachment") -> str:
    """把任意附件名/主题净化成安全的单层文件名：去路径、去盘符、去非法字符、避开保留名。"""
    name = (name or "").replace("\\", "/")
    name = name.split("/")[-1]
    name = re.sub(r"^[A-Za-z]:", "", name)
    name = unicodedata.normalize("NFC", name)
    name = _BAD_CHARS.sub("_", name)
    name = name.rstrip(" .")
    name = name.lstrip()
    if not name or name in (".", ".."):
        name = fallback
    stem, ext = os.path.splitext(name)
    if stem.upper() in _WIN_RESERVED:
        stem = "_" + stem
    if len(stem) > 120:
        stem = stem[:120]
    if len(ext) > 16:
        ext = ext[:16]
    return (stem + ext) or fallback


def dedupe_path(dirpath: str, name: str) -> str:
    """同名自动加 _1 / _2 序号，绝不覆盖已有文件。"""
    base, ext = os.path.splitext(name)
    candidate = os.path.join(dirpath, name)
    n = 1
    while os.path.exists(candidate):
        candidate = os.path.join(dirpath, "%s_%d%s" % (base, n, ext))
        n += 1
        if n > 9999:
            candidate = os.path.join(
                dirpath, "%s_%s%s" % (base, datetime.now().strftime("%H%M%S%f"), ext))
            break
    return candidate


def inside(dirpath: str, target: str) -> bool:
    """确认落盘路径确实在目标目录内（防目录穿越）。"""
    d = os.path.realpath(dirpath)
    t = os.path.realpath(target)
    return t == d or t.startswith(d + os.sep)


def quote_mailbox(name: str) -> str:
    """SELECT 带空格或特殊字符的文件夹前加引号。"""
    if name.startswith('"') or not re.search(r'[\s(){%*\\"]', name):
        return name
    return '"%s"' % name.replace("\\", "\\\\").replace('"', '\\"')


def parse_list_line(line: Any) -> Tuple[str, str]:
    """用正则解析 LIST 响应，支持带引号、不带引号和字面量 tuple。"""
    if isinstance(line, tuple):
        if len(line) >= 2 and isinstance(line[0], bytes) and isinstance(line[1], bytes):
            line = line[0].rsplit(b"{", 1)[0] + line[1]
        else:
            return "", ""
    if not isinstance(line, bytes):
        return "", ""
    match = re.match(
        r'^\(([^)]*)\)\s+(?:"(?:[^"\\]|\\.)*"|NIL|\S+)\s+(.+?)\s*$',
        line.decode(errors="ignore"),
    )
    if not match:
        return "", ""
    flags, name = match.groups()
    if len(name) >= 2 and name[0] == '"' and name[-1] == '"':
        name = name[1:-1].replace('\\"', '"').replace("\\\\", "\\")
    return flags, name


def strip_html(s: str) -> str:
    s = re.sub(r"(?is)<(script|style).*?</\1>", " ", s)
    s = re.sub(r"(?s)<[^>]+>", " ", s)
    s = unescape(s)
    return re.sub(r"\s+", " ", s).strip()


def strip_html_keep_structure(s: str) -> str:
    """HTML → 纯文本，保留段落、换行和表格行结构。"""
    s = re.sub(r"(?is)<(script|style|head).*?</\1>", " ", s)
    s = re.sub(r"(?i)<\s*br\s*/?\s*>", "\n", s)
    s = re.sub(r"(?i)</\s*(td|th)\s*>", "\t", s)
    s = re.sub(r"(?i)<\s*(td|th)[^>]*>", "", s)
    s = re.sub(r"(?i)</\s*(tr|p|div|li|h[1-6]|table|section|blockquote|ul|ol)\s*>", "\n", s)
    s = re.sub(r"(?s)<[^>]+>", "", s)
    s = unescape(s)
    s = s.replace("\r\n", "\n").replace("\r", "\n")
    s = re.sub(r"[ \u00a0]+", " ", s)
    s = re.sub(r" *\t *", "\t", s)
    s = re.sub(r"\t+\n", "\n", s)
    s = re.sub(r" *\n *", "\n", s)
    s = re.sub(r"\n{3,}", "\n\n", s)
    return s.strip()


def parse_date(raw: str) -> Tuple[str, Optional[datetime]]:
    raw = (raw or "").strip()
    if not raw:
        return "", None
    try:
        dt = parsedate_to_datetime(raw)
        if dt.tzinfo is not None:
            dt = dt.astimezone().replace(tzinfo=None)
        return dt.strftime("%Y-%m-%d %H:%M"), dt
    except Exception:
        return raw, None


def imap_date(dt: datetime) -> str:
    return "%02d-%s-%d" % (dt.day, MONTHS[dt.month - 1], dt.year)


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


# ============================================================
# 1. 服务商诊断（域名 + MX）
# ============================================================
def _parse_nslookup_mx(text: str) -> List[str]:
    records: List[str] = []
    for m in re.finditer(r"mail exchanger\s*=\s*([^\s,]+)", text, re.I):
        records.append(m.group(1).rstrip(".").lower())
    for m in re.finditer(r"\bMX\s+\d+\s+([^\s,]+)", text, re.I):
        records.append(m.group(1).rstrip(".").lower())
    return sorted(set(records))


def lookup_mx_doh(domain: str, timeout: int = 5) -> List[str]:
    """用阿里公共 DoH（HTTPS）查 MX，绕开本机默认 IPv6/内网 DNS 超时问题。"""
    if not domain or not _DOMAIN_RE.match(domain):
        return []
    url = "https://dns.alidns.com/resolve?name=%s&type=MX" % urllib.parse.quote(domain)
    try:
        req = urllib.request.Request(url, headers={"Accept": "application/dns-json"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            payload = json.loads(resp.read().decode("utf-8", errors="ignore"))
    except Exception:
        return []
    records: List[str] = []
    for ans in payload.get("Answer") or []:
        if ans.get("type") == 15:
            data = str(ans.get("data") or "").strip()
            parts = data.split()
            host = parts[-1] if parts else ""
            host = host.rstrip(".").lower()
            if host:
                records.append(host)
    return sorted(set(records))


def lookup_mx(domain: str) -> List[str]:
    """查 MX 记录：本机 DNS → 阿里/腾讯公共 DNS → HTTPS DoH 三级回退。"""
    if not domain or not _DOMAIN_RE.match(domain):
        return []
    exe = shutil.which("nslookup")
    if exe:
        for server in (None, "223.5.5.5", "119.29.29.29"):
            cmd = [exe, "-type=mx", domain] + ([server] if server else [])
            try:
                proc = subprocess.run(
                    cmd,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="ignore",
                    timeout=4,
                    shell=False,
                )
                text = (proc.stdout or "") + "\n" + (proc.stderr or "")
                records = _parse_nslookup_mx(text)
                if records:
                    return records
            except Exception:
                continue
    return lookup_mx_doh(domain)


def match_mx_provider(mx_hosts: List[str]) -> Optional[Dict[str, Any]]:
    joined = " ".join(mx_hosts)
    if "mxhichina" in joined or "qiye.aliyun" in joined or "alibabacloud" in joined:
        return {
            "provider": "阿里邮箱 / 钉钉企业邮箱",
            "imap_host": "imap.qiye.aliyun.com",
            "imap_port": 993,
            "route": "auth_code",
            "card": "卡片 3 · 阿里邮箱 / 钉钉企业邮箱",
            "manual_host_required": True,
            "notes": "先确认是否为阿里企业邮箱免费版（新开通或此前未开过协议的免费版官方已停用 IMAP/POP/SMTP，本工具和 Foxmail 等三方客户端均无法连接；如不升级付费版，请改在网页端按关键词/附件手动下载重点资料放入原始资料）。"
                     "付费版（或已开通协议的老免费版）：管理员先在域管后台「安全 → 账号安全 → 访问策略」把该账号加为「三方客户端访问策略」例外（5 分钟生效）；"
                     "员工生成「三方客户端安全密码」；IMAP 收取邮件范围改成全部。香港用 imaphk.qiye.aliyun.com，信创版用 imap.xc.aliyun.com。",
        }
    if "exmail.qq.com" in joined or "mxbiz1.qq.com" in joined or "mxbiz2.qq.com" in joined:
        return {
            "provider": "腾讯企业邮箱 / 企业微信邮箱",
            "imap_host": "imap.exmail.qq.com",
            "imap_port": 993,
            "route": "auth_code",
            "card": "卡片 4 · 腾讯企业邮箱",
            "manual_host_required": True,
            "notes": "管理员先在企业微信后台把成员加进 IMAP/SMTP 服务范围；本人开启 IMAP、生成「客户端专用密码」、"
                     "收取选项改为全部。境外用 hwimap.exmail.qq.com。",
        }
    if "ym.163.com" in joined:
        return {
            "provider": "网易免费企业邮（ym.163.com）",
            "imap_host": "imap.ym.163.com",
            "imap_port": 993,
            "route": "auth_code",
            "card": "卡片 5 · 网易企业邮箱（含免费版 ym.163.com）",
            "manual_host_required": True,
            "notes": "免费企业邮服务器是 imap.ym.163.com:993（非 imaphz.qiye.163.com），后台无协议总开关；"
                     "自 2024 年起免费版第三方客户端常仅能同步近 30 天，若拉不到历史邮件或报 LOGIN.PERMDENY，"
                     "请直接用网易邮箱大师电脑端（专有协议，无需开 IMAP）或网页端批量导出 .eml 后走 import-local。",
        }
    if "qiye163mx" in joined or "netease" in joined or "qiye.163.com" in joined:
        return {
            "provider": "网易企业邮箱",
            "imap_host": "imaphz.qiye.163.com",
            "imap_port": 993,
            "route": "auth_code",
            "card": "卡片 5 · 网易企业邮箱",
            "manual_host_required": True,
            "notes": "服务器是 imaphz.qiye.163.com；在「设置 → 账户与安全 → 客户端设置」生成客户端授权码，收取范围默认近 30 天要改成全部。"
                     "若为体验版或高级安全模式导致管理员无法放开 IMAP 并报 LOGIN.PERMDENY，无需再换授权码，"
                     "直接用网易邮箱大师电脑端（专有协议，无需开 IMAP）批量导出 .eml 后走 import-local。",
        }
    if "protection.outlook.com" in joined:
        return {
            "provider": "Microsoft 365 企业邮箱",
            "imap_host": None,
            "imap_port": 993,
            "route": "client_export",
            "card": "卡片 7 · 微软/谷歌兜底",
            "manual_host_required": True,
            "notes": "M365 已禁用密码/授权码登录，请直接走软件导出兜底（Outlook/Thunderbird 导出后用 import-local）。",
        }
    if "google.com" in joined or "googlemail.com" in joined:
        return {
            "provider": "Google Workspace 谷歌企业邮",
            "imap_host": None,
            "imap_port": 993,
            "route": "client_export",
            "card": "卡片 7 · 微软/谷歌兜底",
            "manual_host_required": True,
            "notes": "Google Workspace 自 2025-05 起停用密码登录，请走 Google Takeout 或 Thunderbird 导出后用 import-local。",
        }
    if "feishu.cn" in joined:
        return {
            "provider": "飞书邮箱",
            "imap_host": "imap.feishu.cn",
            "imap_port": 993,
            "route": "auth_code",
            "card": "卡片 8 · 飞书邮箱",
            "manual_host_required": True,
            "notes": "需管理员先在飞书管理后台开启「第三方邮箱客户端」；成员只能在飞书桌面端生成专用密码。",
        }
    if "larksuite.com" in joined:
        return {
            "provider": "Lark 邮箱（飞书海外版）",
            "imap_host": None,
            "imap_port": 993,
            "route": "check_admin_or_export",
            "card": "卡片 8 · 飞书邮箱（海外版服务器地址以专用密码弹窗里显示的为准）",
            "manual_host_required": True,
            "notes": "需管理员开启第三方邮箱客户端；服务器地址以生成专用密码时页面显示的为准。",
        }
    return None


def diagnose_email(email_addr: str, mx_lookup_fn=lookup_mx) -> Dict[str, Any]:
    addr = (email_addr or "").strip()
    if "@" not in addr:
        raise ValueError("邮箱格式不正确：%s" % addr)
    domain = addr.rsplit("@", 1)[1].lower()
    if domain in BUILTIN_IMAP:
        provider, host, port, card, route, manual = BUILTIN_IMAP[domain]
        return {
            "email": addr,
            "domain": domain,
            "mx_records": [],
            "provider": provider,
            "imap_host": host,
            "imap_port": port,
            "route": route,
            "card": card,
            "manual_host_required": manual,
            "notes": "已命中内置常用域名表。",
        }
    mx_hosts = mx_lookup_fn(domain) if mx_lookup_fn else []
    matched = match_mx_provider(mx_hosts)
    if matched:
        return {
            "email": addr,
            "domain": domain,
            "mx_records": mx_hosts,
            **matched,
        }
    return {
        "email": addr,
        "domain": domain,
        "mx_records": mx_hosts,
        "provider": "未收录企业/自建邮箱",
        "imap_host": None,
        "imap_port": 993,
        "route": "search_official_help",
        "card": "未收录（需现场向客户 IT 询问或联网查官方帮助中心）",
        "manual_host_required": True,
        "notes": "请先向客户 IT 询问 IMAP 服务器地址，或根据 MX 记录联网搜索该服务商官方帮助中心。",
    }


# ============================================================
# 2. 本地多账号配置管理（绝不打印明文授权码）
# ============================================================
def default_config_path() -> str:
    env = os.environ.get("EMAIL_COLLECTOR_CONFIG", "").strip()
    if env:
        return os.path.abspath(env)
    skill_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(skill_root, ".local", "accounts.json")


def load_accounts(config_path: Optional[str] = None) -> Dict[str, Any]:
    path = config_path or default_config_path()
    if not os.path.exists(path):
        return {"default": None, "accounts": {}}
    with open(path, "r", encoding="utf-8") as f:
        data = json.load(f)
    if not isinstance(data, dict):
        return {"default": None, "accounts": {}}
    data.setdefault("default", None)
    data.setdefault("accounts", {})
    return data


def save_accounts(data: Dict[str, Any], config_path: Optional[str] = None) -> str:
    path = config_path or default_config_path()
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)
    return path


def resolve_account(data: Dict[str, Any], name: Optional[str]) -> Dict[str, Any]:
    accounts = data.get("accounts") or {}
    if not accounts:
        raise ValueError("尚未配置任何邮箱账号，请先运行 config add 或改用 import-local。")
    target = name or data.get("default")
    if not target:
        if len(accounts) == 1:
            target = next(iter(accounts))
        else:
            raise ValueError("存在多个账号，请用 --account 指定代号：%s" % ", ".join(accounts.keys()))
    if target not in accounts:
        # 也支持按邮箱地址匹配
        for k, acc in accounts.items():
            if (acc.get("email") or "").lower() == target.lower():
                return {**acc, "name": k}
        raise ValueError("找不到账号代号或邮箱：%s" % target)
    return {**accounts[target], "name": target}


def needs_id_command(acc: Dict[str, Any], capabilities: Tuple[str, ...]) -> bool:
    email_addr = (acc.get("email") or "").lower()
    host = (acc.get("imap_host") or "").lower()
    domain = email_addr.rsplit("@", 1)[1] if "@" in email_addr else ""
    if domain in ID_COMMAND_DOMAINS or "163.com" in host or "126.com" in host or "yeah.net" in host:
        return True
    return any(c.upper() == "ID" for c in capabilities)


# ============================================================
# 3. 只读 IMAP 客户端
# ============================================================
class ReadonlySearchClient:
    CACHE_MAX_BYTES = 300 * 1024 * 1024
    SOCKET_TIMEOUT = 60
    RETRIES = 3
    RETRY_DELAY = 5
    MAX_CONSECUTIVE_FAILS = 5
    DEFAULT_BATCH_SIZE = 20

    def __init__(self, account: Dict[str, Any]):
        self.account = account
        self.imap: Optional[imaplib.IMAP4_SSL] = None
        self._current: Optional[str] = None
        self._full_cache: Dict[Tuple[Optional[str], str], bytes] = {}
        self._cache_bytes = 0
        self.folder_flags: Dict[str, str] = {}
        self.failed: List[Tuple[Optional[str], str]] = []
        self.truncated: List[Dict[str, Any]] = []
        self.rate_limited = False
        self._consecutive_fails = 0

    def connect_imap(self) -> None:
        host = self.account.get("imap_host")
        port = int(self.account.get("imap_port") or 993)
        if not host:
            raise ValueError("账号 %s 未配置 imap_host" % self.account.get("name"))
        try:
            self.imap = imaplib.IMAP4_SSL(host, port, timeout=self.SOCKET_TIMEOUT)
        except TypeError:
            self.imap = imaplib.IMAP4_SSL(host, port)
        sock = getattr(self.imap, "sock", None)
        if sock is not None:
            sock.settimeout(self.SOCKET_TIMEOUT)
        self.imap.login(self.account["email"], self.account["password"])
        self._send_id_if_needed()

    def _send_id_if_needed(self) -> None:
        """网易 163/126 等要求在 SELECT 前发送 RFC 2971 IMAP ID，否则报 Unsafe Login。"""
        if self.imap is None:
            return
        caps = tuple(getattr(self.imap, "capabilities", ()) or ())
        if not needs_id_command(self.account, caps):
            return
        if "ID" not in imaplib.Commands:
            imaplib.Commands["ID"] = ("AUTH", "SELECTED")
        try:
            args = '("name" "client-email-collector" "version" "%s")' % VERSION
            self.imap._simple_command("ID", args)
        except Exception:
            # 服务端不支持 ID 时安静跳过，不能让正常连接失败
            pass

    def close(self) -> None:
        if self.imap is not None:
            try:
                self.imap.logout()
            except Exception:
                try:
                    self.imap.shutdown()
                except Exception:
                    pass
            self.imap = None

    def _select(self, name: str, readonly: bool = True) -> Tuple[str, Any]:
        """强制 readonly=True，保持会话只读。"""
        if self.imap is None:
            raise imaplib.IMAP4.abort("not connected")
        typ, data = self.imap.select(quote_mailbox(name), readonly=True)
        if typ != "OK":
            raise imaplib.IMAP4.error("SELECT %s failed: %s" % (name, data))
        self._current = name
        return typ, data

    def _reconnect(self) -> None:
        try:
            if self.imap is not None:
                self.imap.shutdown()
        except Exception:
            pass
        self.imap = None
        self.connect_imap()
        if self._current is not None:
            self._select(self._current, readonly=True)

    def _fetch_batch(self, batch: List[str], items: str) -> Optional[List[Any]]:
        for attempt in range(self.RETRIES):
            try:
                if self.imap is None:
                    raise imaplib.IMAP4.abort("not connected")
                typ, data = self.imap.uid("FETCH", ",".join(batch), items)
                if typ == "OK":
                    return data or []
            except (imaplib.IMAP4.abort, OSError):
                pass
            except imaplib.IMAP4.error:
                return None
            if attempt + 1 == self.RETRIES:
                break
            wait = 0 if self.RETRY_DELAY == 0 else self.RETRY_DELAY * (3 ** attempt)
            sys.stderr.write("⚠️ 连接中断，%d 秒后第 %d 次重试…\n" % (wait, attempt + 1))
            if wait > 0:
                time.sleep(wait)
            try:
                self._reconnect()
            except Exception as e:
                sys.stderr.write("⚠️ 重连失败：%s\n" % e)
        return None

    def all_uids(self) -> List[bytes]:
        if self.imap is None:
            return []
        typ, data = self.imap.uid("SEARCH", None, "ALL")
        if typ != "OK" or not data:
            return []
        return (data[0] or b"").split()

    def folders(self) -> List[Tuple[str, str]]:
        if self.imap is None:
            return []
        typ, data = self.imap.list()
        out: List[Tuple[str, str]] = []
        if typ != "OK":
            return out
        for line in (data or []):
            flags, raw = parse_list_line(line)
            if not raw:
                continue
            if "\\Noselect" in flags or "\\NonExistent" in flags:
                continue
            self.folder_flags[raw] = flags
            out.append((raw, decode_imap_utf7(raw)))
        return out

    def fetch_structures(self, uids: List[str], chunk: Optional[int] = None) -> Dict[str, Any]:
        """只取 BODYSTRUCTURE（附件名/大小/类型），不下载正文和附件内容。"""
        chunk = chunk or self.DEFAULT_BATCH_SIZE
        out: Dict[str, Any] = {}
        total = len(uids)
        folder_name = decode_imap_utf7(self._current or "")
        for i in range(0, total, chunk):
            batch = [str(u) for u in uids[i:i + chunk]]
            data = self._fetch_batch(batch, "(UID BODYSTRUCTURE)")
            if data is not None:
                self._consecutive_fails = 0
                for resp in parse_fetch_responses(data):
                    uid = resp.get("UID")
                    if uid and resp.get("BODYSTRUCTURE") is not None:
                        out[str(uid)] = resp["BODYSTRUCTURE"]
                for uid in batch:
                    if uid not in out:
                        self.failed.append((self._current, uid))
            else:
                self._consecutive_fails += 1
                for uid in batch:
                    self.failed.append((self._current, uid))
                if self._consecutive_fails >= self.MAX_CONSECUTIVE_FAILS:
                    self.rate_limited = True
                    rem = uids[i + chunk:]
                    for uid in rem:
                        self.failed.append((self._current, str(uid)))
                    sys.stderr.write(
                        "⚠️ [%s] 连续 %d 批读取附件结构失败，疑似触发服务端限频，已暂停剩余 %d 封（请冷却 5~10 分钟后再试或缩小时间范围）。\n"
                        % (folder_name, self._consecutive_fails, len(rem))
                    )
                    break
            done = min(i + chunk, total)
            if total > chunk and (done == total or (i // chunk) % 2 == 0):
                sys.stderr.write("  · [%s] 读取附件结构 %d/%d…\n" % (folder_name, done, total))
        return out

    def try_search(self, crit: List[Any]) -> Tuple[bool, List[bytes]]:
        if self.imap is None:
            return False, []
        attempts: List[Tuple[Optional[str], List[Any]]] = [(None, crit)]
        if any(isinstance(c, bytes) and not c.isascii() for c in crit):
            attempts.append(("UTF-8", crit))
        for charset, args in attempts:
            try:
                typ, data = self.imap.uid("SEARCH", charset, *args)
            except Exception:
                continue
            if typ == "OK" and data:
                return True, (data[0] or b"").split()
        return False, []

    def fetch_many(self, uids: List[Any], items: str = HEADER_FETCH_ITEMS,
                   chunk: Optional[int] = None) -> Dict[str, Dict[str, Any]]:
        chunk = chunk or self.DEFAULT_BATCH_SIZE
        out: Dict[str, Dict[str, Any]] = {}
        str_uids = [u.decode() if isinstance(u, bytes) else str(u) for u in uids]
        total = len(str_uids)
        folder_name = decode_imap_utf7(self._current or "")
        for i in range(0, total, chunk):
            batch = str_uids[i:i + chunk]
            data = self._fetch_batch(batch, items)
            if data is not None:
                self._consecutive_fails = 0
                for pos, item in enumerate(data):
                    if not isinstance(item, tuple):
                        continue
                    prefix = item[0] if isinstance(item[0], bytes) else b""
                    body = item[1] if isinstance(item[1], bytes) else b""
                    following = data[pos + 1] if pos + 1 < len(data) else b""
                    meta = prefix + b" " + (following if isinstance(following, bytes) else b"")
                    found = re.search(rb"\bUID (\d+)", meta)
                    if not found:
                        # 绝不用响应开头的序号顶替 UID
                        continue
                    uid = found.group(1).decode()
                    m = re.search(rb"FLAGS \(([^)]*)\)", meta)
                    out[uid] = {
                        "flags": m.group(1).decode(errors="ignore") if m else "",
                        "body": body,
                    }
                for uid in batch:
                    if uid not in out:
                        self.failed.append((self._current, uid))
            else:
                self._consecutive_fails += 1
                for uid in batch:
                    self.failed.append((self._current, uid))
                if self._consecutive_fails >= self.MAX_CONSECUTIVE_FAILS:
                    self.rate_limited = True
                    rem = str_uids[i + chunk:]
                    for uid in rem:
                        self.failed.append((self._current, uid))
                    sys.stderr.write(
                        "⚠️ [%s] 连续 %d 批请求失败，疑似触发服务端限频，已暂停剩余 %d 封（请冷却 5~10 分钟后再试或缩小时间范围）。\n"
                        % (folder_name, self._consecutive_fails, len(rem))
                    )
                    break
            done = min(i + chunk, total)
            if total > chunk and (done == total or (i // chunk) % 2 == 0):
                sys.stderr.write("  · [%s] 拉取邮件头 %d/%d…\n" % (folder_name, done, total))
        return out

    def fetch_full(self, uid: Any, cache: bool = False) -> Optional[bytes]:
        key = (self._current, str(uid))
        if key in self._full_cache:
            return self._full_cache[key]
        got = self.fetch_many([uid], items="(UID BODY.PEEK[])")
        val = got.get(str(uid), {}).get("body")
        if cache and val is not None:
            if self._cache_bytes + len(val) > self.CACHE_MAX_BYTES:
                self._full_cache.clear()
                self._cache_bytes = 0
            self._full_cache[key] = val
            self._cache_bytes += len(val)
        return val

    def fetch_body_text(self, uid: Any) -> str:
        raw = self.fetch_full(uid, cache=True)
        if not raw:
            return ""
        snippet, _ = extract_parts(message_from_bytes(raw))
        return snippet


# ============================================================
# 3b. BODYSTRUCTURE 解析（列清单时用，不下载整封信）
# ============================================================
_LITERAL_TAIL = re.compile(rb"\{\d+\}\s*$")
_ATOM_RE = re.compile(rb'[^\s()"]+')


class _Literal(bytes):
    """IMAP 字面量 {n}：内容原样保留。"""


def _tokenize_fetch(data: List[Any]) -> List[Any]:
    tokens: List[Any] = []

    def scan(buf: bytes) -> None:
        i, n = 0, len(buf)
        while i < n:
            c = buf[i:i + 1]
            if c.isspace():
                i += 1
            elif c in (b"(", b")"):
                tokens.append(c.decode())
                i += 1
            elif c == b'"':
                j, out = i + 1, bytearray()
                while j < n and buf[j:j + 1] != b'"':
                    if buf[j:j + 1] == b"\\" and j + 1 < n:
                        j += 1
                    out += buf[j:j + 1]
                    j += 1
                tokens.append(_Literal(bytes(out)))
                i = j + 1
            else:
                m = _ATOM_RE.match(buf, i)
                tokens.append(m.group(0).decode(errors="ignore"))
                i = m.end()

    for item in data or []:
        if isinstance(item, tuple):
            head = item[0] if isinstance(item[0], bytes) else b""
            scan(_LITERAL_TAIL.sub(b"", head))
            tokens.append(_Literal(item[1] if isinstance(item[1], bytes) else b""))
        elif isinstance(item, bytes):
            scan(item)
    return tokens


def _parse_sexpr(tokens: List[Any], i: int) -> Tuple[Any, int]:
    tok = tokens[i]
    if tok == "(":
        out: List[Any] = []
        i += 1
        while i < len(tokens) and tokens[i] != ")":
            val, i = _parse_sexpr(tokens, i)
            out.append(val)
        return out, i + 1
    if isinstance(tok, _Literal):
        return decode_bytes(bytes(tok), "utf-8"), i + 1
    return (None if tok.upper() == "NIL" else tok), i + 1


def parse_fetch_responses(data: List[Any]) -> List[Dict[str, Any]]:
    """把 imaplib 的 FETCH 返回（含字面量元组）解析成 [{'UID': '7', 'BODYSTRUCTURE': [...]}, ...]。"""
    tokens = _tokenize_fetch(data)
    out: List[Dict[str, Any]] = []
    i = 0
    while i < len(tokens):
        if tokens[i] == "(":
            try:
                items, i = _parse_sexpr(tokens, i)
            except (IndexError, AttributeError):
                break
            resp: Dict[str, Any] = {}
            for k in range(0, len(items) - 1, 2):
                if isinstance(items[k], str):
                    resp[items[k].upper()] = items[k + 1]
            out.append(resp)
        else:
            i += 1
    return out


def _param_dict(raw: Any) -> Dict[str, str]:
    out: Dict[str, str] = {}
    if isinstance(raw, list):
        for k in range(0, len(raw) - 1, 2):
            if isinstance(raw[k], str) and isinstance(raw[k + 1], str):
                out[raw[k].lower()] = raw[k + 1]
    return out


def _param_filename(params: Dict[str, str], key: str) -> Optional[str]:
    """支持普通值、RFC 2231（key*= / key*0*=）和 RFC 2047 编码。"""
    from urllib.parse import unquote
    if key in params:
        return decode_str(params[key])
    pieces = sorted(
        (k for k in params if k == key + "*" or re.match(re.escape(key) + r"\*\d+\*?$", k)),
        key=lambda k: int(re.sub(r"\D", "", k) or 0),
    )
    if not pieces:
        return None
    charset = "utf-8"
    text = ""
    for idx, k in enumerate(pieces):
        v = params[k]
        encoded = k.endswith("*")
        if idx == 0 and encoded and v.count("'") >= 2:
            charset, _, v = v.split("'", 2)
            charset = charset or "utf-8"
        text += unquote(v, encoding=charset, errors="replace") if encoded else v
    return text


def structure_to_attachments(node: Any) -> List[Dict[str, Any]]:
    """按 extract_parts 的同一套规则，从 BODYSTRUCTURE 推出附件/内嵌图清单（大小为估算值）。"""
    raw_items: List[Dict[str, Any]] = []

    def walk(n: Any) -> None:
        if not isinstance(n, list) or not n:
            return
        if isinstance(n[0], list):
            for child in n:
                if isinstance(child, list):
                    walk(child)
            return
        if len(n) < 7:
            return
        maintype = (n[0] or "").lower()
        subtype = (n[1] or "").lower()
        if maintype == "message" and subtype == "rfc822" and len(n) > 8:
            walk(n[8])
            return
        params = _param_dict(n[2])
        cid = (n[3] or "").strip().strip("<>").lower()
        encoding = (n[5] or "").lower()
        try:
            size = int(n[6] or 0)
        except (TypeError, ValueError):
            size = 0
        ext = 8 if maintype == "text" else 7
        disp_raw = n[ext + 1] if len(n) > ext + 1 else None
        disp, disp_params = "", {}
        if isinstance(disp_raw, list) and disp_raw:
            disp = (disp_raw[0] or "").lower()
            disp_params = _param_dict(disp_raw[1] if len(disp_raw) > 1 else None)
        fname = _param_filename(disp_params, "filename") or _param_filename(params, "name")
        if disp != "attachment" and not fname and maintype == "text":
            return
        if encoding == "base64":
            size = size * 3 // 4
        raw_items.append({"maintype": maintype, "subtype": subtype, "disp": disp,
                          "fname": fname, "cid": cid, "size": size})

    walk(node)
    atts: List[Dict[str, Any]] = []
    for idx, item in enumerate(raw_items, 1):
        raw_name = item["fname"] or "unnamed-%d.%s" % (idx, item["subtype"] or "bin")
        if item["disp"] == "attachment":
            kind = "attachment"
        elif item["disp"] == "inline" or item["cid"] or (not item["fname"] and item["maintype"] == "image"):
            kind = "inline"
        else:
            kind = "attachment"
        atts.append({
            "filename": safe_filename(raw_name, "attachment-%d.bin" % idx),
            "kind": kind,
            "bytes": item["size"],
            "sha256": None,
            "saved_to": None,
            "saved_name": None,
            "duplicate_of": None,
            "skipped": None,
            "warning": None,
        })
    return atts


# ============================================================
# 4. 正文与附件 / 内嵌图抽取 + 去重落盘
# ============================================================
def _collect_html_cids(html_text: str) -> set:
    if not html_text:
        return set()
    return {m.group(1).strip().strip("<>").lower() for m in _CID_RE.finditer(html_text)}


def extract_parts(msg) -> Tuple[str, List[Dict[str, Any]]]:
    """返回 (snippet, parts_list)。区分真附件 (attachment) 与内嵌图 (inline)。"""
    snippet = ""
    html_parts: List[str] = []
    raw_items: List[Dict[str, Any]] = []
    idx = 0

    def walk_parts(m):
        if m.is_multipart():
            for p in m.walk():
                if p.get_content_maintype() in ("multipart", "message"):
                    continue
                yield p
        else:
            yield m

    for part in walk_parts(msg):
        ctype = part.get_content_type()
        maintype = part.get_content_maintype()
        disp = (part.get_content_disposition() or "").lower()
        fname = part.get_filename()
        cid = (part.get("Content-ID") or "").strip().strip("<>").lower()

        if disp != "attachment" and not fname and maintype == "text":
            payload = part.get_payload(decode=True) or b""
            text = decode_bytes(payload, part.get_content_charset())
            if ctype == "text/plain" and not snippet:
                snippet = text
            elif ctype == "text/html":
                html_parts.append(text)
            continue

        if disp == "attachment" or fname or maintype != "text":
            idx += 1
            payload = part.get_payload(decode=True) or b""
            if fname is None:
                raw_name = "unnamed-%d.%s" % (idx, part.get_content_subtype() or "bin")
            else:
                raw_name = decode_str(fname)
            raw_items.append({
                "filename": safe_filename(raw_name, "attachment-%d.bin" % idx),
                "size": len(payload),
                "sha256": sha256_bytes(payload),
                "payload": payload,
                "disp": disp,
                "has_fname": bool(fname),
                "cid": cid,
                "maintype": maintype,
            })

    full_html = "\n".join(html_parts)
    cids = _collect_html_cids(full_html)
    atts: List[Dict[str, Any]] = []
    for item in raw_items:
        is_cid_ref = bool(item["cid"] and item["cid"] in cids)
        if item["disp"] == "attachment":
            kind = "attachment"
        elif item["disp"] == "inline" or is_cid_ref or (not item["has_fname"] and item["maintype"] == "image"):
            kind = "inline"
        else:
            kind = "attachment"
        atts.append({
            "filename": item["filename"],
            "kind": kind,
            "bytes": item["size"],
            "sha256": item["sha256"],
            "payload": item["payload"],
        })

    if not snippet.strip() and full_html:
        snippet = strip_html(full_html)
    snippet = re.sub(r"\s+", " ", snippet).strip()
    return snippet, atts


def extract_body(msg) -> Tuple[str, str]:
    """保留原始换行/段落/表格行结构，供正文导出用。"""
    plain = ""
    html = ""

    def take(part) -> str:
        payload = part.get_payload(decode=True) or b""
        return decode_bytes(payload, part.get_content_charset())

    if msg.is_multipart():
        for part in msg.walk():
            if part.get_content_maintype() in ("multipart", "message"):
                continue
            if (part.get_content_disposition() or "").lower() == "attachment":
                continue
            if part.get_filename():
                continue
            ctype = part.get_content_type()
            if ctype == "text/plain" and not plain:
                plain = take(part)
            elif ctype == "text/html" and not html:
                html = take(part)
    else:
        text = decode_bytes(msg.get_payload(decode=True) or b"", msg.get_content_charset())
        if msg.get_content_type() == "text/html":
            html = text
        else:
            plain = text

    if plain.strip():
        return plain.replace("\r\n", "\n").replace("\r", "\n").strip(), "plain"
    if html.strip():
        return strip_html_keep_structure(html), "html"
    return "", "empty"


class AttachmentSaver:
    """按内容 sha256 去重、过滤小内嵌图与非目标附件，并统计节省空间。"""

    def __init__(self, base_dir: Optional[str], max_mb: float = 50.0,
                 inline_mode: str = "filter", min_inline_kb: float = 15.0,
                 seen_hashes: Optional[Dict[str, str]] = None,
                 allowed_exts: Optional[set] = None,
                 skip_transaction_docs: bool = False,
                 exclude_keywords: Optional[List[str]] = None):
        self.base_dir = base_dir
        self.max_bytes = int(max_mb * 1048576)
        self.inline_mode = inline_mode
        self.min_inline_bytes = int(min_inline_kb * 1024)
        self.seen_hashes: Dict[str, str] = dict(seen_hashes or {})
        self.allowed_exts = allowed_exts
        self.skip_transaction_docs = skip_transaction_docs
        self.exclude_keywords = exclude_keywords or []
        self.stats = {
            "saved_count": 0,
            "filtered_count": 0,
            "deduped_count": 0,
            "saved_bytes_eliminated": 0,
        }

    def process(self, atts: List[Dict[str, Any]], *, subject: str = "", sender: str = "") -> None:
        for att in atts:
            att.setdefault("saved_to", None)
            att.setdefault("saved_name", None)
            att.setdefault("duplicate_of", None)
            att.setdefault("skipped", None)
            att.setdefault("warning", None)

            kind = att["kind"]
            size = att["bytes"]
            digest = att["sha256"]

            if kind == "inline":
                if self.inline_mode == "skip":
                    att["skipped"] = "inline_skipped"
                    self.stats["filtered_count"] += 1
                    self.stats["saved_bytes_eliminated"] += size
                    continue
                if self.inline_mode == "filter" and size < self.min_inline_bytes:
                    att["skipped"] = "inline_small"
                    self.stats["filtered_count"] += 1
                    self.stats["saved_bytes_eliminated"] += size
                    continue

            skip_reason = classify_attachment_skip(
                att["filename"], kind,
                allowed_exts=self.allowed_exts,
                skip_transaction_docs=self.skip_transaction_docs,
                exclude_keywords=self.exclude_keywords,
                subject=subject,
                sender=sender,
            )
            if not skip_reason and self.skip_transaction_docs and kind == "attachment":
                skip_reason = detect_transaction_content(att["filename"], att.get("payload"))
            if skip_reason:
                att["skipped"] = skip_reason
                self.stats["filtered_count"] += 1
                self.stats["saved_bytes_eliminated"] += size
                continue

            if not self.base_dir:
                continue

            if size > self.max_bytes:
                att["skipped"] = "too_large_%.1fMB" % (size / 1048576.0)
                self.stats["filtered_count"] += 1
                continue

            if digest in self.seen_hashes:
                first_path = self.seen_hashes[digest]
                att["duplicate_of"] = first_path
                att["saved_to"] = first_path
                att["saved_name"] = os.path.basename(first_path)
                self.stats["deduped_count"] += 1
                self.stats["saved_bytes_eliminated"] += size
                continue

            dest_dir = os.path.join(self.base_dir, "内嵌图") if kind == "inline" else self.base_dir
            os.makedirs(dest_dir, exist_ok=True)
            target = dedupe_path(dest_dir, att["filename"])
            if not inside(dest_dir, target):
                att["skipped"] = "path_check_failed"
                continue
            with open(target, "wb") as f:
                f.write(att["payload"])
            abs_target = os.path.abspath(target)
            att["saved_to"] = abs_target
            att["saved_name"] = os.path.basename(abs_target)
            self.seen_hashes[digest] = abs_target
            self.stats["saved_count"] += 1
            if os.path.splitext(abs_target)[1].lower() in RISK_EXTS:
                att["warning"] = "可执行/脚本类文件，仅落地保存，绝不自动打开或运行"


def save_body_md(dirpath: str, row: Dict[str, Any]) -> str:
    """导出一封邮件的正文 .md，来源头部不含发件人邮箱地址。"""
    os.makedirs(dirpath, exist_ok=True)
    body = row.get("body_text") or ""
    date_part = (row.get("date") or "无日期")[:10].replace("/", "-")
    subj = re.sub(r"\s+", " ", (row.get("subject") or "无主题")).strip()
    slug = safe_filename("%s %s" % (date_part, subj), "mail-%s" % row.get("uid", "0"))
    name = slug if slug.lower().endswith(".md") else slug + ".md"
    target = dedupe_path(dirpath, name)
    if not inside(dirpath, target):
        raise ValueError("正文目标路径越界：%s" % target)
    head = [
        "---",
        "date: %s" % (row.get("date") or ""),
        "subject: %s" % subj,
        "folder: %s" % decode_imap_utf7(row.get("folder") or ""),
        "uid: %s" % row.get("uid", ""),
        "---",
        "",
    ]
    text = "\n".join(head) + body + "\n"
    with open(target, "w", encoding="utf-8") as f:
        f.write(text)
    abs_target = os.path.abspath(target)
    row["body_path"] = abs_target
    return abs_target


# ============================================================
# 5. 搜索逻辑（服务端 + 两阶段本地回退）
# ============================================================
def quote_imap_arg(s: str) -> bytes:
    b = s.encode("utf-8") if not s.isascii() else s.encode("ascii")
    b = b.replace(b"\\", b"\\\\").replace(b'"', b'\\"')
    return b'"' + b + b'"'


def build_criteria(a, *, since_override: Optional[datetime] = None,
                   before_override: Optional[datetime] = None) -> Optional[List[Any]]:
    parts: List[Any] = []
    if a.unread:
        parts.append("UNSEEN")
    if a.sender:
        parts += ["FROM", quote_imap_arg(a.sender)]
    if since_override is not None or before_override is not None:
        if since_override is not None:
            parts += ["SINCE", imap_date(since_override)]
        if before_override is not None:
            parts += ["BEFORE", imap_date(before_override)]
    else:
        if a.days:
            parts += ["SINCE", imap_date(datetime.now() - timedelta(days=a.days))]
        if a.since:
            parts += ["SINCE", imap_date(datetime.strptime(a.since, "%Y-%m-%d"))]
        if a.before:
            parts += ["BEFORE", imap_date(datetime.strptime(a.before, "%Y-%m-%d"))]
    if a.keyword:
        kw = quote_imap_arg(a.keyword)
        if a.where == "subject":
            parts += ["SUBJECT", kw]
        elif a.where == "body":
            parts += ["BODY", kw]
        else:
            parts += ["OR", "SUBJECT", kw, "BODY", kw]
    return parts or None


def iter_date_chunks(start_dt: datetime, end_dt: datetime, chunk_days: int) -> List[Tuple[datetime, datetime]]:
    """把大时间范围按 chunk_days 切成连续区间，按最新窗口优先排序。"""
    chunks: List[Tuple[datetime, datetime]] = []
    cur = start_dt
    step = timedelta(days=chunk_days)
    while cur < end_dt:
        nxt = min(cur + step, end_dt)
        chunks.append((cur, nxt))
        cur = nxt
    chunks.reverse()
    return chunks


def header_message_id(msg) -> str:
    return (msg.get("Message-ID") or "").strip().strip("<>").strip().lower()


def header_matches(row: Dict[str, Any], a) -> bool:
    if a.unread and "\\Seen" in row["flags"]:
        return False
    if a.sender and a.sender.lower() not in row["sender"].lower():
        return False
    if a.days and row["ts"] and row["ts"] < datetime.now() - timedelta(days=a.days):
        return False
    if a.since and row["ts"] and row["ts"] < datetime.strptime(a.since, "%Y-%m-%d"):
        return False
    if a.before and row["ts"] and row["ts"] >= datetime.strptime(a.before, "%Y-%m-%d"):
        return False
    return True


def local_scan(client: ReadonlySearchClient, a) -> List[Dict[str, Any]]:
    uids = client.all_uids()
    if a.scan_limit and len(uids) > a.scan_limit:
        name = decode_imap_utf7(a._folder)
        sys.stderr.write(
            "⚠️ 文件夹「%s」共 %d 封，只扫描最新 %d 封。要全部扫描请加 --scan-limit 0\n"
            % (name, len(uids), a.scan_limit)
        )
        client.truncated.append({"folder": name, "total": len(uids), "scanned": a.scan_limit})
        uids = uids[-a.scan_limit:]
    chunk = getattr(a, "batch_size", None) or client.DEFAULT_BATCH_SIZE
    rows: List[Dict[str, Any]] = []
    for i in range(0, len(uids), chunk):
        got = client.fetch_many(uids[i:i + chunk], chunk=chunk)
        for uid, item in got.items():
            msg = message_from_bytes(item["body"])
            date_disp, ts = parse_date(decode_str(msg.get("Date", "")))
            base = {
                "folder": a._folder,
                "uid": uid,
                "date": date_disp,
                "ts": ts,
                "sender": decode_str(msg.get("From", "")),
                "subject": decode_str(msg.get("Subject", "")) or "(无主题)",
                "flags": item["flags"],
                "message_id": header_message_id(msg),
                "server": False,
            }
            if not header_matches(base, a):
                continue
            if a.keyword:
                kw = a.keyword.lower()
                hit = False
                if a.where in ("any", "subject") and kw in base["subject"].lower():
                    hit = True
                if not hit and a.where in ("any", "body"):
                    hit = kw in client.fetch_body_text(uid).lower()
                if not hit:
                    continue
            rows.append(base)
        if client.rate_limited:
            rem = uids[i + chunk:]
            for u in rem:
                u_str = u.decode() if isinstance(u, bytes) else str(u)
                self_failed_pair = (a._folder, u_str)
                if self_failed_pair not in client.failed:
                    client.failed.append(self_failed_pair)
            break
    return rows


def needs_local_match(a) -> bool:
    """非 ASCII 的关键词/发件人一律本地匹配。

    国内邮箱对中文 SEARCH 常见的不是报 BADCHARSET，而是回 OK 但结果为空或不全；
    这种情况无法和「真的没有」区分，所以不信任服务端结果。
    """
    return any(v and not v.isascii() for v in (a.keyword, a.sender))


def server_scan(client: ReadonlySearchClient, a) -> Optional[List[Dict[str, Any]]]:
    if needs_local_match(a):
        return None
    crit = build_criteria(a)
    if not crit:
        return None
    chunk_days = getattr(a, "chunk_days", 30) or 0
    batch_size = getattr(a, "batch_size", None) or client.DEFAULT_BATCH_SIZE
    uids: List[bytes] = []
    did_chunk = False
    if chunk_days > 0 and (a.days or a.since):
        if a.since:
            start_dt = datetime.strptime(a.since, "%Y-%m-%d")
        else:
            start_dt = (datetime.now() - timedelta(days=a.days)).replace(hour=0, minute=0, second=0, microsecond=0)
        if a.before:
            end_dt = datetime.strptime(a.before, "%Y-%m-%d")
        else:
            end_dt = (datetime.now() + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
        if (end_dt - start_dt).days > chunk_days:
            did_chunk = True
            seen_u = set()
            folder_name = decode_imap_utf7(a._folder)
            for c_start, c_end in iter_date_chunks(start_dt, end_dt, chunk_days):
                c_crit = build_criteria(a, since_override=c_start, before_override=c_end)
                ok, c_uids = client.try_search(c_crit or [])
                if not ok:
                    return None
                sys.stderr.write("  · [%s] 分片 %s ~ %s → 命中 %d 封\n" % (
                    folder_name, c_start.strftime("%Y-%m-%d"), c_end.strftime("%Y-%m-%d"), len(c_uids)))
                for u in c_uids:
                    if u not in seen_u:
                        seen_u.add(u)
                        uids.append(u)
    if not did_chunk:
        ok, uids = client.try_search(crit)
        if not ok:
            return None
    got = client.fetch_many(uids, chunk=batch_size)
    rows: List[Dict[str, Any]] = []
    for uid, item in got.items():
        msg = message_from_bytes(item["body"])
        date_disp, ts = parse_date(decode_str(msg.get("Date", "")))
        row = {
            "folder": a._folder,
            "uid": uid,
            "date": date_disp,
            "ts": ts,
            "sender": decode_str(msg.get("From", "")),
            "subject": decode_str(msg.get("Subject", "")) or "(无主题)",
            "flags": item["flags"],
            "message_id": header_message_id(msg),
            "server": True,
        }
        if header_matches(row, a):
            rows.append(row)
    return rows


def search_folder(client: ReadonlySearchClient, folder: str, a) -> Tuple[List[Dict[str, Any]], str]:
    a._folder = folder
    client._select(folder, readonly=True)
    rows = server_scan(client, a)
    method = "服务端搜索"
    if rows is None:
        rows = local_scan(client, a)
        method = "本地扫描回退"
    rows.sort(key=lambda r: (r["ts"] or datetime.min, int(r["uid"])), reverse=True)
    return rows, method


# ============================================================
# 6. Manifest / 断点续传读写
# ============================================================
def result_record(r: Dict[str, Any], account_name: str) -> Dict[str, Any]:
    return {
        "account": account_name,
        "folder": decode_imap_utf7(r["folder"]),
        "uid": str(r["uid"]),
        "date": r["date"],
        "sender": r["sender"],
        "subject": r["subject"],
        "message_id": r.get("message_id") or None,
        "also_in": r.get("also_in") or [],
        "body_path": r.get("body_path"),
        "attachments": [
            {
                "filename": t["filename"],
                "kind": t["kind"],
                "bytes": t["bytes"],
                "sha256": t["sha256"],
                "saved_to": t.get("saved_to"),
                "saved_name": t.get("saved_name"),
                "duplicate_of": t.get("duplicate_of"),
                "skipped": t.get("skipped"),
                "warning": t.get("warning"),
            }
            for t in r.get("attachments", [])
        ],
    }


def append_partial(path: str, entry: Dict[str, Any]) -> None:
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(entry, ensure_ascii=False) + "\n")


def load_partial(path: str) -> Tuple[Dict[Tuple[str, str], Dict[str, Any]], Dict[str, str]]:
    done: Dict[Tuple[str, str], Dict[str, Any]] = {}
    seen_hashes: Dict[str, str] = {}
    if os.path.exists(path):
        with open(path, "r", encoding="utf-8") as f:
            for line in f:
                if not line.strip():
                    continue
                obj = json.loads(line)
                if obj.get("_type") == "dedupe":
                    seen_hashes[obj["sha256"]] = obj["path"]
                    continue
                rec = obj.get("record", obj)
                done[(rec["folder"], str(rec["uid"]))] = rec
                for att in rec.get("attachments", []):
                    if att.get("sha256") and att.get("saved_to") and not att.get("duplicate_of"):
                        seen_hashes.setdefault(att["sha256"], att["saved_to"])
    return done, seen_hashes


def write_json_atomic(path: str, data: Dict[str, Any]) -> None:
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def human_size(n: int) -> str:
    if n < 1024:
        return "%d B" % n
    if n < 1048576:
        return "%.1f KB" % (n / 1024.0)
    return "%.1f MB" % (n / 1048576.0)


def report_text(rows: List[Dict[str, Any]], a) -> None:
    w = sys.stdout
    if not rows:
        w.write("📭 没有匹配到邮件。\n")
        return
    w.write("📂 命中 %d 封：\n\n" % len(rows))
    for i, r in enumerate(rows, 1):
        w.write("%d. [%s] %s\n" % (i, decode_imap_utf7(r["folder"]), r["date"] or "无日期"))
        w.write("   发件人: %s\n" % r["sender"])
        w.write("   主题  : %s\n" % r["subject"])
        atts = r.get("attachments") or []
        if atts:
            w.write("   📎 附件 %d 个:\n" % len(atts))
            for att in atts:
                size = human_size(att["bytes"]) if att.get("sha256") else "约 " + human_size(att["bytes"])
                line = "      - [%s] %s (%s)" % (att["kind"], att["filename"], size)
                if att.get("duplicate_of"):
                    line += "  ♻️ 去重复用 → %s" % att["duplicate_of"]
                elif att.get("saved_to"):
                    line += "  ✅ 已保存 → %s" % att["saved_to"]
                if att.get("skipped"):
                    line += "  ⏭ %s" % att["skipped"]
                if att.get("warning"):
                    line += "  ⚠️ %s" % att["warning"]
                w.write(line + "\n")
        if r.get("body_path"):
            w.write("   📝 正文已导出 → %s\n" % r["body_path"])
        w.write("\n")
    w.write("提示：本次为只读检索，邮件未被标记已读，服务端零改动。\n")


# ============================================================
# 7. 子命令实现
# ============================================================
def cmd_diagnose(a) -> None:
    info = diagnose_email(a.email)
    if a.json:
        print(json.dumps(info, ensure_ascii=False, indent=2))
        return
    print("邮箱地址：%s" % info["email"])
    print("服务商  ：%s" % info["provider"])
    if info["mx_records"]:
        print("MX 记录 ：%s" % ", ".join(info["mx_records"]))
    print("推荐路线：%s" % info["route"])
    print("IMAP主机：%s（端口 %s，%s）" % (
        info["imap_host"] or "需手动确认或走软件导出",
        info["imap_port"],
        "必须手动填写" if info["manual_host_required"] else "可自动推断",
    ))
    print("参考卡片：%s" % info["card"])
    print("说明    ：%s" % info["notes"])


def _stdin_is_console() -> bool:
    """Windows 上 NUL 设备的 isatty() 也是 True，getpass 会一直卡住，所以再用 GetConsoleMode 确认。"""
    if not sys.stdin or not sys.stdin.isatty():
        return False
    if os.name != "nt":
        return True
    try:
        import ctypes
        import msvcrt
        mode = ctypes.c_uint32()
        handle = msvcrt.get_osfhandle(sys.stdin.fileno())
        return bool(ctypes.windll.kernel32.GetConsoleMode(handle, ctypes.byref(mode)))
    except Exception:
        return False


def _read_password_winforms(prompt_text: str) -> Optional[str]:
    """Windows 原生 WinForms 密码框兜底（无需 tkinter，不进命令行历史）。"""
    ps = shutil.which("powershell") or shutil.which("powershell.exe")
    if not ps:
        return None
    script = (
        "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8; "
        "Add-Type -AssemblyName System.Windows.Forms; "
        "Add-Type -AssemblyName System.Drawing; "
        "$f = New-Object System.Windows.Forms.Form; "
        "$f.Text = '输入邮箱授权码'; "
        "$f.Width = 460; $f.Height = 200; "
        "$f.StartPosition = 'CenterScreen'; "
        "$f.FormBorderStyle = 'FixedDialog'; "
        "$f.MaximizeBox = $false; $f.MinimizeBox = $false; "
        "$f.TopMost = $true; "
        "$lbl = New-Object System.Windows.Forms.Label; "
        "$lbl.Left = 16; $lbl.Top = 16; $lbl.Width = 415; $lbl.Height = 48; "
        "$lbl.Text = $env:EC_GUI_PROMPT; "
        "$tb = New-Object System.Windows.Forms.TextBox; "
        "$tb.Left = 16; $tb.Top = 70; $tb.Width = 410; "
        "$tb.UseSystemPasswordChar = $true; "
        "$ok = New-Object System.Windows.Forms.Button; "
        "$ok.Text = '确定'; $ok.Left = 260; $ok.Top = 112; $ok.Width = 78; "
        "$ok.DialogResult = [System.Windows.Forms.DialogResult]::OK; "
        "$cancel = New-Object System.Windows.Forms.Button; "
        "$cancel.Text = '取消'; $cancel.Left = 348; $cancel.Top = 112; $cancel.Width = 78; "
        "$cancel.DialogResult = [System.Windows.Forms.DialogResult]::Cancel; "
        "$f.AcceptButton = $ok; $f.CancelButton = $cancel; "
        "$f.Controls.AddRange(@($lbl, $tb, $ok, $cancel)); "
        "$f.Add_Shown({ $tb.Focus() }); "
        "if ($f.ShowDialog() -eq [System.Windows.Forms.DialogResult]::OK) { "
        "[Console]::Out.Write($tb.Text) "
        "} else { exit 1 }"
    )
    env = os.environ.copy()
    env["EC_GUI_PROMPT"] = prompt_text
    proc = subprocess.run(
        [ps, "-NoProfile", "-STA", "-Command", script],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="ignore",
        env=env,
        shell=False,
    )
    if proc.returncode != 0:
        return ""
    return proc.stdout.strip()


def read_password_gui(a) -> str:
    """弹出原生系统密码框（优先 tkinter，Windows 缺少 tkinter 时自动用 WinForms 兜底）。"""
    prompt_text = (
        "请粘贴「%s」（%s）的授权码 / 客户端安全密码：\n（输入时不显示，点确定保存，不会进入聊天记录）"
        % (getattr(a, "name", ""), getattr(a, "email", ""))
    )
    try:
        import tkinter as tk
        from tkinter import simpledialog
        root = tk.Tk()
        try:
            root.withdraw()
            try:
                root.attributes("-topmost", True)
            except Exception:
                pass
            pw = simpledialog.askstring("输入邮箱授权码", prompt_text, show="*", parent=root)
        finally:
            try:
                root.destroy()
            except Exception:
                pass
    except Exception as e:
        if os.name == "nt":
            pw = _read_password_winforms(prompt_text)
            if pw is None:
                sys.stderr.write("无法弹出图形密码框（%s 且缺少 PowerShell WinForms），请把授权码直接发给助手代配。\n" % e)
                sys.exit(2)
        else:
            sys.stderr.write("无法弹出图形密码框（%s），请把授权码直接发给助手代配，或使用 --password-stdin。\n" % e)
            sys.exit(2)
    if pw is None or not pw.strip():
        sys.stderr.write("已取消或授权码为空。\n")
        sys.exit(2)
    return pw.strip()


def read_password(a) -> str:
    """优先级：--password-stdin > --gui > --password > 终端交互输入。都没有时拒绝执行。"""
    if a.password_stdin:
        pw = sys.stdin.readline().strip()
    elif getattr(a, "gui", False):
        pw = read_password_gui(a)
    elif a.password:
        sys.stderr.write("提示：--password 会留在命令历史里，建议改用 --password-stdin 或 --gui。\n")
        pw = a.password
    elif _stdin_is_console():
        pw = getpass("请输入授权码（输入时不显示）：").strip()
    else:
        sys.stderr.write("拒绝添加：没有拿到授权码。可用 --password-stdin、--gui 弹窗，或在终端里交互输入。\n")
        sys.exit(2)
    if not pw:
        sys.stderr.write("拒绝添加：授权码为空。\n")
        sys.exit(2)
    return pw


def oldest_visible_date(client: "ReadonlySearchClient") -> Optional[datetime]:
    """读 INBOX 中 UID 最小的一封的 Date 头，用来发现「收取范围仍是近 30 天」。"""
    uids = client.all_uids()
    if not uids:
        return None
    got = client.fetch_many([uids[0]])
    item = got.get(uids[0].decode() if isinstance(uids[0], bytes) else str(uids[0]))
    if not item:
        return None
    _, ts = parse_date(decode_str(message_from_bytes(item["body"]).get("Date", "")))
    return ts


RECENT_WINDOW_WARN_DAYS = 35


def cmd_config(a) -> None:
    cfg_path = getattr(a, "config", None)
    data = load_accounts(cfg_path)

    if a.config_action == "add":
        diag = diagnose_email(a.email, mx_lookup_fn=None)
        host = a.imap_host or diag.get("imap_host")
        if not host:
            sys.stderr.write(
                "拒绝添加：无法从域名自动确认 IMAP 服务器地址，请用 --imap-host 手动指定（如 imap.exmail.qq.com）。\n"
            )
            sys.exit(2)
        port = int(a.imap_port or diag.get("imap_port") or 993)
        password = read_password(a)
        data["accounts"][a.name] = {
            "email": a.email.strip(),
            "password": password,
            "imap_host": host,
            "imap_port": port,
            "added_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        }
        if not data.get("default") or a.default:
            data["default"] = a.name
        saved_path = save_accounts(data, cfg_path)
        out = {
            "status": "saved",
            "name": a.name,
            "email": a.email.strip(),
            "imap_host": host,
            "imap_port": port,
            "default": data["default"] == a.name,
            "config_path": saved_path,
        }
        if a.json:
            print(json.dumps(out, ensure_ascii=False, indent=2))
        else:
            print("✅ 已保存账号「%s」（%s → %s:%d），授权码已妥善隐去。" % (
                a.name, a.email.strip(), host, port))
        return

    if a.config_action == "list":
        rows = [
            {
                "name": name,
                "email": acc.get("email"),
                "imap_host": acc.get("imap_host"),
                "imap_port": acc.get("imap_port"),
                "is_default": name == data.get("default"),
            }
            for name, acc in (data.get("accounts") or {}).items()
        ]
        if a.json:
            print(json.dumps({"accounts": rows}, ensure_ascii=False, indent=2))
        elif not rows:
            print("当前没有保存任何邮箱账号。")
        else:
            for r in rows:
                mark = " [默认]" if r["is_default"] else ""
                print("- %s%s: %s (%s:%s)" % (r["name"], mark, r["email"], r["imap_host"], r["imap_port"]))
        return

    if a.config_action == "remove":
        if a.name not in data.get("accounts", {}):
            sys.stderr.write("找不到账号：%s\n" % a.name)
            sys.exit(2)
        del data["accounts"][a.name]
        if data.get("default") == a.name:
            data["default"] = next(iter(data["accounts"]), None)
        save_accounts(data, cfg_path)
        print("已移除账号：%s" % a.name)
        return

    if a.config_action == "clear-all":
        if not a.yes:
            sys.stderr.write("拒绝执行：清空全部本地凭据需显式加上 --yes。\n")
            sys.exit(2)
        path = cfg_path or default_config_path()
        if os.path.exists(path):
            os.remove(path)
        print("✅ 已清空本机保存的所有客户邮箱账号与授权码。")
        return

    if a.config_action == "test":
        acc = resolve_account(data, a.account)
        client = ReadonlySearchClient(acc)
        try:
            client.connect_imap()
            client._select("INBOX", readonly=True)
            typ, res = client.imap.uid("SEARCH", None, "UNSEEN")
            unseen = len((res[0] or b"").split()) if typ == "OK" and res else 0
            oldest = oldest_visible_date(client)
            warning = None
            if oldest and oldest > datetime.now() - timedelta(days=RECENT_WINDOW_WARN_DAYS):
                warning = (
                    "INBOX 里能看到的最早一封是 %s，不到 %d 天。如果这个邮箱用了更久，"
                    "多半是服务端「IMAP 收取邮件范围」还是近 30 天（阿里/钉钉邮箱默认如此），"
                    "请让客户改成「全部」后再取。" % (oldest.strftime("%Y-%m-%d"), RECENT_WINDOW_WARN_DAYS)
                )
            out = {
                "status": "ok",
                "name": acc["name"],
                "email": acc["email"],
                "imap_host": acc["imap_host"],
                "unseen_inbox": unseen,
                "oldest_inbox_date": oldest.strftime("%Y-%m-%d") if oldest else None,
                "warning": warning,
                "readonly": True,
            }
            if a.json:
                print(json.dumps(out, ensure_ascii=False, indent=2))
            else:
                print("✅ 只读连接成功 [%s] %s（INBOX 未读 %d 封，最早可见 %s，未改动任何邮件状态）" % (
                    acc["name"], acc["email"], unseen, out["oldest_inbox_date"] or "无邮件"))
            if warning:
                sys.stderr.write("⚠️ %s\n" % warning)
        finally:
            client.close()


def pick_folders(client: ReadonlySearchClient, a) -> List[str]:
    if a.all_folders:
        out: List[str] = []
        for raw, readable in client.folders():
            if not a.include_junk and any(k in readable.lower() for k in JUNK_HINT):
                continue
            out.append(raw)
        return out or ["INBOX"]
    return a.folder or ["INBOX"]


_AGGREGATE_FLAGS = ("\\all", "\\flagged", "\\important")


def dedupe_by_message_id(rows: List[Dict[str, Any]], folder_flags: Dict[str, str]
                         ) -> Tuple[List[Dict[str, Any]], int]:
    """同一封信出现在多个文件夹（Gmail 的「所有邮件」「已加星标」等）时只保留一份。

    优先保留 INBOX，其次普通文件夹，最后才是 \\All / \\Flagged / \\Important 这类汇总视图；
    其他位置记在 also_in。没有 Message-ID 的信不合并。
    """
    order = {f: i for i, f in enumerate(dict.fromkeys(r["folder"] for r in rows))}

    def rank(r: Dict[str, Any]) -> Tuple[int, int]:
        flags = (folder_flags.get(r["folder"]) or "").lower()
        if r["folder"].upper() == "INBOX":
            tier = 0
        elif any(f in flags for f in _AGGREGATE_FLAGS):
            tier = 2
        else:
            tier = 1
        return tier, order[r["folder"]]

    kept: Dict[str, Dict[str, Any]] = {}
    out: List[Dict[str, Any]] = []
    dup = 0
    for r in sorted(rows, key=rank):
        mid = r.get("message_id")
        if not mid:
            out.append(r)
            continue
        if mid in kept:
            kept[mid].setdefault("also_in", []).append(decode_imap_utf7(r["folder"]))
            dup += 1
            continue
        kept[mid] = r
        out.append(r)
    return out, dup


def analyze_list_health(results: List[Dict[str, Any]]) -> Dict[str, Any]:
    """对清单做轻量体检：统计垃圾/单据/技术文档占比，并给出 A/B/C 档推荐。"""
    total_emails = len(results)
    by_folder: Dict[str, int] = {}
    emails_with_doc = 0
    suspected_auto = 0
    total_atts = 0
    inline_atts = 0
    doc_atts = 0
    suspected_tx_docs = 0
    high_conf_tech = 0
    sample_tx: List[str] = []
    sample_useful: List[str] = []
    seen_tx = set()
    seen_useful = set()

    for r in results:
        fld = r.get("folder") or "未知"
        by_folder[fld] = by_folder.get(fld, 0) + 1
        sender_subj = "%s %s" % (r.get("sender") or "", r.get("subject") or "")
        if AUTO_NOTICE_RE.search(sender_subj):
            suspected_auto += 1
        has_doc = False
        for att in r.get("attachments") or []:
            kind = att.get("kind") or "attachment"
            if kind == "inline":
                inline_atts += 1
                continue
            total_atts += 1
            fname = att.get("filename") or ""
            ext = os.path.splitext(fname)[1].lower()
            if ext in DOC_EXTS:
                doc_atts += 1
                has_doc = True
                if TRANSACTION_FILENAME_RE.search(fname):
                    suspected_tx_docs += 1
                    if fname not in seen_tx and len(sample_tx) < 5:
                        seen_tx.add(fname)
                        sample_tx.append(fname)
                else:
                    if TECH_DOC_HINT_RE.search(fname):
                        high_conf_tech += 1
                    if fname not in seen_useful and len(sample_useful) < 5:
                        seen_useful.add(fname)
                        sample_useful.append(fname)
        if has_doc:
            emails_with_doc += 1

    emails_without_doc = total_emails - emails_with_doc
    non_doc_atts = total_atts - doc_atts
    likely_useful_docs = doc_atts - suspected_tx_docs
    sorted_folders = dict(sorted(by_folder.items(), key=lambda kv: (-kv[1], kv[0])))

    if total_emails >= 300 and (
        emails_without_doc >= total_emails * 0.6
        or suspected_tx_docs >= 10
        or non_doc_atts >= 50
    ):
        tier = "A"
        label = "A 档（极简纯资料）"
        reason = (
            "命中 %d 封邮件中约 %d 封（%.0f%%）没有文档附件，且识别到 %d 个疑似单据/%d 个非文档杂项；"
            "强烈建议只下载非单据文档附件，不存正文。"
            % (total_emails, emails_without_doc,
               (emails_without_doc * 100.0 / total_emails) if total_emails else 0.0,
               suspected_tx_docs, non_doc_atts)
        )
    elif suspected_tx_docs >= 5 or non_doc_atts >= 20 or suspected_auto >= 15:
        tier = "B"
        label = "B 档（标准去噪）"
        reason = (
            "识别到 %d 个疑似财务/订单/物流单据、%d 个非文档附件及 %d 封疑似系统通知；"
            "建议保留正文与文档附件，同时自动跳过单据和图片杂项。"
            % (suspected_tx_docs, non_doc_atts, suspected_auto)
        )
    else:
        tier = "C"
        label = "C 档（全量原样）"
        reason = "邮件总量较小（%d 封）且单据/杂项占比不高，可直接全量落盘以免遗漏。" % total_emails

    return {
        "total_emails": total_emails,
        "by_folder": sorted_folders,
        "emails_with_doc_attachment": emails_with_doc,
        "emails_without_doc_attachment": emails_without_doc,
        "suspected_auto_notifications": suspected_auto,
        "total_attachments": total_atts,
        "inline_attachments": inline_atts,
        "doc_attachments": doc_atts,
        "non_doc_attachments": non_doc_atts,
        "suspected_transaction_docs": suspected_tx_docs,
        "likely_useful_docs": likely_useful_docs,
        "high_confidence_tech_docs": high_conf_tech,
        "sample_transaction_docs": sample_tx,
        "sample_useful_docs": sample_useful,
        "recommended_tier": tier,
        "recommendation_label": label,
        "recommendation_reason": reason,
    }


def format_health_check_lines(health: Dict[str, Any]) -> List[str]:
    tier = health.get("recommended_tier", "C")
    folders_str = "，".join("%s(%d)" % (k, v) for k, v in list((health.get("by_folder") or {}).items())[:6]) or "无"
    lines = [
        "## 清单智能体检与过滤建议",
        "",
        "- 文件夹分布：%s" % folders_str,
        "- 邮件构成：共 **%d** 封，其中带文档附件 **%d** 封、无文档附件（纯正文/小图）**%d** 封、疑似自动通知 **%d** 封"
        % (health["total_emails"], health["emails_with_doc_attachment"],
           health["emails_without_doc_attachment"], health["suspected_auto_notifications"]),
        "- 附件构成：共 **%d** 个真附件 + %d 个内嵌图；其中文档类（PDF/Office）**%d** 个，非文档类 **%d** 个"
        % (health["total_attachments"], health["inline_attachments"],
           health["doc_attachments"], health["non_doc_attachments"]),
        "- 文档细看：疑似财务/订单/物流单据 **%d** 个；其余待取技术/产品/业务文档 **%d** 个（高确定性技术关键词 %d 个）"
        % (health["suspected_transaction_docs"], health["likely_useful_docs"], health["high_confidence_tech_docs"]),
    ]
    if health.get("sample_useful_docs"):
        lines.append("- 保留样例：%s" % "；".join(health["sample_useful_docs"]))
    if health.get("sample_transaction_docs"):
        lines.append("- 疑似单据样例：%s" % "；".join(health["sample_transaction_docs"]))
    lines += [
        "",
        "- **推荐方案：%s** —— %s" % (health["recommendation_label"], health["recommendation_reason"]),
        "  - %s**A 档（极简纯资料，只要非单据文档附件，不存正文）**：`--has-attachment --only-docs --skip-transaction-docs`"
        % ("👉 [推荐] " if tier == "A" else ""),
        "  - %s**B 档（标准去噪，保留正文 + 仅下非单据文档附件）**：`--only-docs --skip-transaction-docs`"
        % ("👉 [推荐] " if tier == "B" else ""),
        "  - %s**C 档（全量原样，不做后缀与单据过滤）**：不额外加过滤参数"
        % ("👉 [推荐] " if tier == "C" else ""),
        "- 说明：即使选 A 档或 B 档，被跳过的附件文件名仍会完整记在清单和 manifest 里，事后需要可随时补拉。",
        "",
    ]
    return lines


def write_list_md(path: str, results: List[Dict[str, Any]], summary: Dict[str, Any]) -> None:
    """取料清单：每封一行，附件名用「；」分隔；落盘模式下附带实际保存的文件名。"""
    lines = [
        "# 取料清单 · %s" % summary.get("account", ""),
        "",
        "- 生成时间：%s" % summary.get("run_at", ""),
        "- 模式：%s" % ("只列清单（附件大小为估算）" if summary.get("mode") == "list" else "已落盘"),
        "- 命中：%d 封；没取到：%d 封；截断文件夹：%d 个"
        % (summary.get("count", 0), len(summary.get("failed") or []), len(summary.get("truncated") or [])),
        "",
    ]
    health = summary.get("health_check")
    if health:
        lines.extend(format_health_check_lines(health))
    lines += [
        "| 日期 | 文件夹 | 发件人 | 主题 | 附件 |",
        "|---|---|---|---|---|",
    ]

    def cell(v: Any) -> str:
        return str(v or "").replace("|", "\\|").replace("\n", " ")

    for r in results:
        names = []
        for t in r.get("attachments") or []:
            if t.get("skipped") in ("inline_small", "inline_skipped"):
                continue
            label = t["filename"]
            if t.get("saved_name") and t["saved_name"] != t["filename"]:
                label += " → " + t["saved_name"]
            if t.get("kind") == "inline":
                label = "[内嵌] " + label
            if t.get("skipped"):
                label += " [已跳过:%s]" % t["skipped"]
            names.append(label)
        lines.append("| %s | %s | %s | %s | %s |" % (
            cell(r.get("date")), cell(r.get("folder")), cell(r.get("sender")),
            cell(r.get("subject")), cell("；".join(names))))
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")


def cmd_search(a) -> None:
    if not (a.keyword or a.sender or a.days or a.since or a.before or a.unread or a.all):
        sys.stderr.write(
            "拒绝执行：未给出任何检索条件（--has-attachment 和 --folder 不算检索条件）。\n"
            "请至少指定 --keyword / --sender / --days / --since / --before / --unread / --all 之一。\n"
        )
        sys.exit(2)
    if a.list_attachments and (a.save_attachments or a.save_bodies or a.save_manifest or a.resume):
        sys.stderr.write(
            "拒绝执行：--list-attachments 是只列清单，不能同时给 --save-attachments / --save-bodies / "
            "--save-manifest / --resume（manifest 只记录真正落盘的结果）。清单可用 --save-list 保存。"
            "确认清单后去掉 --list-attachments 再落盘。\n"
        )
        sys.exit(2)
    if a.resume and not a.save_manifest:
        sys.stderr.write("拒绝执行：--resume 必须配合 --save-manifest 使用。\n")
        sys.exit(2)

    partial_path = a.save_manifest + ".partial.jsonl" if a.save_manifest else None
    if partial_path and not a.resume and os.path.exists(partial_path):
        os.remove(partial_path)

    cfg = load_accounts(getattr(a, "config", None))
    acc = resolve_account(cfg, a.account)
    client = ReadonlySearchClient(acc)

    resumed: Dict[Tuple[str, str], Dict[str, Any]] = {}
    seen_hashes: Dict[str, str] = {}
    if a.resume and partial_path:
        resumed, seen_hashes = load_partial(partial_path)

    allowed_exts = parse_ext_list(getattr(a, "ext", None)) or (DOC_EXTS if getattr(a, "only_docs", False) else None)
    skip_tx = bool(getattr(a, "skip_transaction_docs", False))
    exclude_kws = parse_keyword_list(getattr(a, "exclude_filename", None))
    inline_mode = getattr(a, "inline_images", None) or ("skip" if getattr(a, "only_docs", False) else "filter")
    batch_size = getattr(a, "batch_size", None) or client.DEFAULT_BATCH_SIZE

    saver = AttachmentSaver(
        a.save_attachments,
        max_mb=a.max_mb,
        inline_mode=inline_mode,
        min_inline_kb=a.min_inline_kb,
        seen_hashes=seen_hashes,
        allowed_exts=allowed_exts,
        skip_transaction_docs=skip_tx,
        exclude_keywords=exclude_kws,
    )

    try:
        client.connect_imap()
        folders = pick_folders(client, a)
        all_rows: List[Dict[str, Any]] = []
        for folder in folders:
            try:
                rows, method = search_folder(client, folder, a)
            except Exception as e:
                sys.stderr.write("⚠️ 跳过文件夹「%s」：%s\n" % (decode_imap_utf7(folder), e))
                continue
            sys.stderr.write("  · %s → %d 封（%s）\n" % (decode_imap_utf7(folder), len(rows), method))
            all_rows += rows

        all_rows, dup_count = dedupe_by_message_id(all_rows, client.folder_flags)
        if dup_count:
            sys.stderr.write("  · 跨文件夹重复 %d 封（同一 Message-ID），只取一次，其余记在 also_in\n" % dup_count)
        all_rows.sort(key=lambda r: (r["ts"] or datetime.min, int(r["uid"])), reverse=True)
        limit = 10 ** 9 if a.limit <= 0 else a.limit
        budget = limit * 5 if a.has_attachment else limit
        results: List[Dict[str, Any]] = []
        picked: List[Dict[str, Any]] = []
        examined = 0
        current_folder: Optional[str] = None

        want_filter = bool(a.has_attachment or allowed_exts is not None or skip_tx or exclude_kws)
        use_pre_struct = bool(a.list_attachments or (not a.save_bodies and a.save_attachments and want_filter))
        structures: Dict[Tuple[str, str], Any] = {}
        if use_pre_struct:
            by_folder: Dict[str, List[str]] = {}
            for r in all_rows[:budget]:
                readable_folder = decode_imap_utf7(r["folder"])
                if not a.list_attachments and (readable_folder, str(r["uid"])) in resumed:
                    continue
                by_folder.setdefault(r["folder"], []).append(str(r["uid"]))
            for folder, uids in by_folder.items():
                try:
                    client._select(folder, readonly=True)
                    current_folder = folder
                except Exception as e:
                    sys.stderr.write("⚠️ 读取附件结构时打不开文件夹「%s」：%s\n" % (decode_imap_utf7(folder), e))
                    client.failed.extend((folder, u) for u in uids)
                    continue
                for uid, node in client.fetch_structures(uids, chunk=batch_size).items():
                    structures[(folder, uid)] = node

        total_candidates = min(len(all_rows), budget)
        for r in all_rows:
            if len(results) >= limit or examined >= budget:
                break
            examined += 1
            if total_candidates > 50 and (examined == 1 or examined % 50 == 0 or examined == total_candidates):
                sys.stderr.write("  · 处理进度 %d/%d 封（已入清单 %d 封）…\n" % (examined, total_candidates, len(results)))
            readable_folder = decode_imap_utf7(r["folder"])
            key = (readable_folder, str(r["uid"]))

            if a.list_attachments:
                node = structures.get((r["folder"], str(r["uid"])))
                if node is None:
                    continue
                atts = structure_to_attachments(node)
                if a.has_attachment and not any(t["kind"] == "attachment" for t in atts):
                    continue
                for t in atts:
                    t["skipped"] = classify_attachment_skip(
                        t["filename"], t["kind"],
                        allowed_exts=allowed_exts,
                        skip_transaction_docs=skip_tx,
                        exclude_keywords=exclude_kws,
                        subject=r.get("subject", ""),
                        sender=r.get("from", ""),
                    )
                r["attachments"] = atts
                results.append(result_record(r, acc["name"]))
                picked.append(r)
                continue

            if key in resumed:
                results.append(resumed.pop(key))
                continue

            if not a.save_bodies and a.save_attachments and want_filter and (r["folder"], str(r["uid"])) in structures:
                atts_meta = structure_to_attachments(structures[(r["folder"], str(r["uid"]))])
                if a.has_attachment and not any(t["kind"] == "attachment" for t in atts_meta):
                    continue
                needs_download = False
                for t in atts_meta:
                    if t["kind"] == "attachment":
                        if classify_attachment_skip(
                            t["filename"], "attachment",
                            allowed_exts=allowed_exts,
                            skip_transaction_docs=skip_tx,
                            exclude_keywords=exclude_kws,
                            subject=r.get("subject", ""),
                            sender=r.get("from", ""),
                        ) is None:
                            needs_download = True
                            break
                    elif t["kind"] == "inline":
                        if inline_mode == "keep" or (
                            inline_mode == "filter" and t["bytes"] >= int(a.min_inline_kb * 1024 * 0.5)
                        ):
                            needs_download = True
                            break
                if not needs_download:
                    saver.process(atts_meta, subject=r.get("subject", ""), sender=r.get("from", ""))
                    r["attachments"] = atts_meta
                    rec = result_record(r, acc["name"])
                    results.append(rec)
                    picked.append(r)
                    if partial_path:
                        append_partial(partial_path, {"_type": "mail", "record": rec})
                    continue

            try:
                if r["folder"] != current_folder:
                    client._select(r["folder"], readonly=True)
                    current_folder = r["folder"]
                raw = client.fetch_full(r["uid"])
            except Exception as e:
                sys.stderr.write("⚠️ 取信失败 %s#%s：%s\n" % (readable_folder, r["uid"], e))
                client.failed.append((r["folder"], str(r["uid"])))
                continue
            if not raw:
                sys.stderr.write("⚠️ 没取到 %s#%s：%s\n" % (readable_folder, r["uid"], r["subject"]))
                continue

            msg = message_from_bytes(raw)
            del raw
            snippet, atts = extract_parts(msg)
            r["snippet"] = snippet
            r["body_text"], r["body_kind"] = extract_body(msg)
            del msg

            if a.has_attachment and not any(t["kind"] == "attachment" for t in atts):
                continue

            saver.process(atts, subject=r.get("subject", ""), sender=r.get("from", ""))
            r["attachments"] = atts
            if a.save_bodies:
                save_body_md(a.save_bodies, r)

            for att in atts:
                att.pop("payload", None)
            r.pop("body_text", None)

            rec = result_record(r, acc["name"])
            results.append(rec)
            picked.append(r)

            if partial_path:
                append_partial(partial_path, {"_type": "mail", "record": rec})
                for att in rec["attachments"]:
                    if att.get("saved_to") and not att.get("duplicate_of"):
                        append_partial(partial_path, {
                            "_type": "dedupe",
                            "sha256": att["sha256"],
                            "path": att["saved_to"],
                        })

        failed = [
            {"folder": decode_imap_utf7(f or ""), "uid": str(u)}
            for f, u in sorted(set(client.failed), key=str)
        ]
        health = analyze_list_health(results)
        summary = {
            "tool_version": VERSION,
            "account": acc["name"],
            "email": acc["email"],
            "run_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "query": {
                "keyword": a.keyword,
                "where": a.where,
                "sender": a.sender,
                "days": a.days,
                "since": a.since,
                "before": a.before,
                "unread": a.unread,
                "all": a.all,
                "folders": [decode_imap_utf7(f) for f in folders],
                "only_docs": bool(getattr(a, "only_docs", False)),
                "ext": getattr(a, "ext", None),
                "skip_transaction_docs": skip_tx,
                "exclude_filename": getattr(a, "exclude_filename", None),
            },
            "mode": "list" if a.list_attachments else "fetch",
            "count": len(results),
            "cross_folder_duplicates": dup_count,
            "failed": failed,
            "truncated": client.truncated,
            "attachment_summary": saver.stats,
            "health_check": health,
            "results": results,
        }
        if a.save_list:
            write_list_md(a.save_list, results, summary)
        if a.save_manifest:
            write_json_atomic(a.save_manifest, summary)
            if partial_path and os.path.exists(partial_path) and not failed:
                os.remove(partial_path)
        if a.json:
            print(json.dumps(summary, ensure_ascii=False, indent=2))
        else:
            report_text(picked, a)
            if a.list_attachments:
                print("\n" + "\n".join(format_health_check_lines(health)))
    finally:
        client.close()

    if failed or client.truncated:
        sys.stderr.write(
            "⚠️ 本次未完整：%d 封没取到，%d 个文件夹被截断。不要当作已完成。\n"
            % (len(failed), len(client.truncated))
        )
        sys.exit(3)


def _iter_local_messages(input_path: str):
    """递归读取本地 .eml 文件、.mbox 文件、Apple Mail .mbox 文件夹包及含 .eml 的 .zip 包，逐封产出 (folder_label, uid, raw_bytes)。

    逐封读取，Google Takeout 这类几 GB 的 mbox 也不会一次性读进内存。
    """
    p = os.path.abspath(input_path)

    def from_mbox(path: str, label: str, prefix: str):
        mbox = mailbox.mbox(path, create=False)
        try:
            for idx, key in enumerate(mbox.iterkeys(), 1):
                yield label, "%s%d" % (prefix, idx), mbox.get_bytes(key)
        finally:
            mbox.close()

    def from_zip(path: str, label: str, prefix: str):
        try:
            with zipfile.ZipFile(path, "r") as zf:
                idx = 0
                for info in sorted(zf.infolist(), key=lambda item: item.filename):
                    if info.is_dir():
                        continue
                    norm = info.filename.replace("\\", "/")
                    parts = [part for part in norm.split("/") if part]
                    if not parts or "__MACOSX" in parts or parts[-1].startswith("._") or parts[-1] == ".DS_Store":
                        continue
                    if norm.lower().endswith(".eml"):
                        idx += 1
                        yield label, "%s%d" % (prefix, idx), zf.read(info)
        except zipfile.BadZipFile:
            sys.stderr.write("⚠️ 跳过损坏的 ZIP：%s\n" % os.path.basename(path))

    if os.path.isfile(p):
        low_p = p.lower()
        if low_p.endswith(".mbox"):
            yield from from_mbox(p, os.path.basename(p), "mbox-")
        elif low_p.endswith(".zip"):
            yield from from_zip(p, os.path.basename(p), "zip-")
        else:
            with open(p, "rb") as f:
                yield "local", "eml-1", f.read()
        return

    if not os.path.isdir(p):
        raise ValueError("本地路径不存在：%s" % input_path)

    if os.path.basename(p).lower().endswith(".mbox") and os.path.isfile(os.path.join(p, "mbox")):
        yield from from_mbox(os.path.join(p, "mbox"), os.path.basename(p), "mbox-1-")
        return

    seq = 0
    for root, dirs, files in os.walk(p):
        dirs[:] = sorted(d for d in dirs if d != "__MACOSX")
        for name in sorted(files):
            if name.startswith("._") or name == ".DS_Store":
                continue
            full = os.path.join(root, name)
            rel_dir = os.path.relpath(root, p)
            folder_label = "local" if rel_dir == "." else rel_dir.replace("\\", "/")
            low = name.lower()
            if low.endswith(".eml"):
                seq += 1
                with open(full, "rb") as f:
                    yield folder_label, "eml-%d" % seq, f.read()
            elif low.endswith(".mbox") and os.path.isfile(full):
                seq += 1
                yield from from_mbox(full, folder_label + "/" + name, "mbox-%d-" % seq)
            elif low.endswith(".zip") and os.path.isfile(full):
                seq += 1
                label = name if folder_label == "local" else (folder_label + "/" + name)
                yield from from_zip(full, label, "zip-%d-" % seq)
            elif low == "mbox" and os.path.basename(root).lower().endswith(".mbox"):
                seq += 1
                yield from from_mbox(full, folder_label, "mbox-%d-" % seq)


def cmd_import_local(a) -> None:
    """离线导入本地导出的 .eml 目录或 .mbox 文件（不读凭据、不联网）。"""
    account_name = a.account or "local-export"
    raw_items = _iter_local_messages(a.input)
    allowed_exts = parse_ext_list(getattr(a, "ext", None)) or (DOC_EXTS if getattr(a, "only_docs", False) else None)
    skip_tx = bool(getattr(a, "skip_transaction_docs", False))
    exclude_kws = parse_keyword_list(getattr(a, "exclude_filename", None))
    inline_mode = getattr(a, "inline_images", None) or ("skip" if getattr(a, "only_docs", False) else "filter")
    has_att_only = bool(getattr(a, "has_attachment", False))

    saver = AttachmentSaver(
        a.save_attachments,
        max_mb=a.max_mb,
        inline_mode=inline_mode,
        min_inline_kb=a.min_inline_kb,
        allowed_exts=allowed_exts,
        skip_transaction_docs=skip_tx,
        exclude_keywords=exclude_kws,
    )
    results: List[Dict[str, Any]] = []
    picked: List[Dict[str, Any]] = []
    failed: List[Dict[str, Any]] = []

    seen_ids: Dict[str, Dict[str, Any]] = {}
    dup_count = 0
    for folder_label, uid, raw in raw_items:
        try:
            msg = message_from_bytes(raw)
            del raw
            mid = header_message_id(msg)
            if mid and mid in seen_ids:
                seen_ids[mid]["also_in"].append(folder_label)
                dup_count += 1
                continue
            date_disp, _ = parse_date(decode_str(msg.get("Date", "")))
            sender = decode_str(msg.get("From", ""))
            subject = decode_str(msg.get("Subject", "")) or "(无主题)"
            snippet, atts = extract_parts(msg)
            if has_att_only and not any(t["kind"] == "attachment" for t in atts):
                continue
            body_text, body_kind = extract_body(msg)
            row: Dict[str, Any] = {
                "folder": folder_label,
                "uid": uid,
                "date": date_disp,
                "sender": sender,
                "subject": subject,
                "snippet": snippet,
                "body_text": body_text,
                "body_kind": body_kind,
                "attachments": atts,
                "message_id": mid,
            }
            saver.process(atts, subject=row.get("subject", ""), sender=row.get("from", ""))
            if a.save_bodies:
                save_body_md(a.save_bodies, row)
            for att in atts:
                att.pop("payload", None)
            row.pop("body_text", None)
            rec = result_record(row, account_name)
            if mid:
                seen_ids[mid] = rec
            results.append(rec)
            picked.append(row)
        except Exception as e:
            failed.append({"folder": folder_label, "uid": uid, "error": str(e)})

    health = analyze_list_health(results)
    summary = {
        "tool_version": VERSION,
        "account": account_name,
        "run_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "query": {"mode": "import-local", "input": os.path.abspath(a.input)},
        "count": len(results),
        "cross_folder_duplicates": dup_count,
        "failed": failed,
        "truncated": [],
        "attachment_summary": saver.stats,
        "health_check": health,
        "results": results,
    }
    if a.save_list:
        write_list_md(a.save_list, results, summary)
    if a.save_manifest:
        write_json_atomic(a.save_manifest, summary)
    if a.json:
        print(json.dumps(summary, ensure_ascii=False, indent=2))
    else:
        report_text(picked, a)
    if failed:
        sys.exit(3)


def cmd_merge_manifests(a) -> None:
    """把多个邮箱的 manifest JSON 合并成单一 manifest 供下游统一关联。"""
    files: List[str] = []
    for pattern in a.input:
        matched = sorted(glob.glob(pattern))
        if matched:
            files.extend(matched)
        elif os.path.exists(pattern):
            files.append(pattern)
    files = list(dict.fromkeys(os.path.abspath(f) for f in files))
    if not files:
        sys.stderr.write("拒绝执行：未找到任何可合并的 manifest 文件。\n")
        sys.exit(2)

    merged_results: List[Dict[str, Any]] = []
    merged_failed: List[Dict[str, Any]] = []
    merged_truncated: List[Dict[str, Any]] = []
    accounts: List[str] = []
    queries: List[Any] = []
    stats = {
        "saved_count": 0,
        "filtered_count": 0,
        "deduped_count": 0,
        "saved_bytes_eliminated": 0,
    }

    for path in files:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        acc = data.get("account") or os.path.basename(path)
        if acc not in accounts:
            accounts.append(acc)
        queries.append({"account": acc, "query": data.get("query")})
        for r in data.get("results", []):
            item = dict(r)
            if not item.get("account"):
                item["account"] = acc
            merged_results.append(item)
        for fail in data.get("failed", []):
            merged_failed.append({"account": acc, **fail})
        for trunc in data.get("truncated", []):
            merged_truncated.append({"account": acc, **trunc})
        att_sum = data.get("attachment_summary") or {}
        for k in stats:
            stats[k] += int(att_sum.get(k, 0))

    out = {
        "tool_version": VERSION,
        "account": ",".join(accounts),
        "accounts": accounts,
        "run_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "query": {"mode": "merge-manifests", "sources": files, "queries": queries},
        "count": len(merged_results),
        "failed": merged_failed,
        "truncated": merged_truncated,
        "attachment_summary": stats,
        "results": merged_results,
    }
    write_json_atomic(a.output, out)
    if a.json:
        print(json.dumps(out, ensure_ascii=False, indent=2))
    else:
        print("✅ 已合并 %d 份清单（账号：%s），共 %d 封邮件 → %s" % (
            len(files), "、".join(accounts), len(merged_results), os.path.abspath(a.output)))


# ============================================================
# 8. CLI 参数定义
# ============================================================
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="client-email-collector（只读客户邮箱取料工具）")
    parser.add_argument("--version", action="version", version=VERSION)
    sub = parser.add_subparsers(dest="command", required=True)

    p_diag = sub.add_parser("diagnose", help="根据邮箱地址和 MX 记录识别服务商与开通路线")
    p_diag.add_argument("email", help="客户邮箱地址")
    p_diag.add_argument("--json", action="store_true", help="输出 JSON")

    p_cfg = sub.add_parser("config", help="本地多账号只读配置管理")
    p_cfg.add_argument("--config", help="指定配置文件路径")
    cfg_sub = p_cfg.add_subparsers(dest="config_action", required=True)

    p_add = cfg_sub.add_parser("add", help="添加或更新账号")
    p_add.add_argument("--name", required=True, help="账号中文短代号，如 老板QQ")
    p_add.add_argument("--email", required=True, help="完整邮箱地址")
    pw_group = p_add.add_mutually_exclusive_group()
    pw_group.add_argument("--password", help="授权码（会留在命令历史；建议改用 --password-stdin 或 --gui）")
    pw_group.add_argument("--password-stdin", action="store_true", help="从标准输入读一行作为授权码")
    pw_group.add_argument("--gui", action="store_true", help="弹出本机图形密码框输入（不用敲命令，也不进聊天记录）")
    p_add.add_argument("--imap-host", help="IMAP 服务器地址（企业邮必填）")
    p_add.add_argument("--imap-port", type=int, default=993, help="IMAP SSL 端口，默认 993")
    p_add.add_argument("--default", action="store_true", help="设为默认账号")
    p_add.add_argument("--json", action="store_true", help="输出 JSON")

    p_list = cfg_sub.add_parser("list", help="列出已配置账号（不显示授权码）")
    p_list.add_argument("--json", action="store_true", help="输出 JSON")

    p_test = cfg_sub.add_parser("test", help="只读测试账号连接并查 INBOX 未读数")
    p_test.add_argument("--account", help="指定代号")
    p_test.add_argument("--json", action="store_true", help="输出 JSON")

    p_rm = cfg_sub.add_parser("remove", help="移除单个账号")
    p_rm.add_argument("--name", required=True, help="账号代号")

    p_clr = cfg_sub.add_parser("clear-all", help="一键清空本机保存的所有客户授权码")
    p_clr.add_argument("--yes", action="store_true", help="确认清空")

    p_search = sub.add_parser("search", help="只读检索邮箱并落盘正文与附件")
    p_search.add_argument("--config", help="指定配置文件路径")
    p_search.add_argument("--account", help="指定账号代号或邮箱")
    p_search.add_argument("--keyword", help="关键词（单值；中文自动回退本地扫描）")
    p_search.add_argument("--where", choices=["any", "subject", "body"], default="any", help="关键词范围")
    p_search.add_argument("--sender", help="发件人过滤")
    p_search.add_argument("--days", type=int, help="最近 N 天")
    p_search.add_argument("--since", help="起始日期 YYYY-MM-DD")
    p_search.add_argument("--before", help="截止日期 YYYY-MM-DD")
    p_search.add_argument("--unread", action="store_true", help="仅未读")
    p_search.add_argument("--has-attachment", action="store_true", help="仅含真附件的邮件")
    p_search.add_argument("--folder", action="append", help="指定文件夹（可重复，默认 INBOX）")
    p_search.add_argument("--all-folders", action="store_true", help="遍历所有文件夹")
    p_search.add_argument("--include-junk", action="store_true", help="遍历时包含垃圾箱/已删除")
    p_search.add_argument("--limit", type=int, default=20, help="最多导出封数（0 不限）")
    p_search.add_argument("--scan-limit", type=int, default=500, help="本地扫描上限（0 不限）")
    p_search.add_argument("--list-attachments", action="store_true",
                          help="只列清单：用 BODYSTRUCTURE 读附件名和估算大小，不下载正文和附件")
    p_search.add_argument("--save-list", metavar="FILE", help="把清单写成 Markdown 表格（取料清单.md）")
    p_search.add_argument("--save-attachments", metavar="DIR", help="附件落盘目录")
    p_search.add_argument("--save-bodies", metavar="DIR", help="正文 .md 落盘目录")
    p_search.add_argument("--max-mb", type=float, default=50.0, help="单附件最大 MB，默认 50")
    p_search.add_argument("--inline-images", choices=["filter", "keep", "skip"], default=None,
                          help="内嵌图处理策略（默认 filter；传 --only-docs 时默认 skip）")
    p_search.add_argument("--min-inline-kb", type=float, default=15.0, help="filter 模式下内嵌图最小 KB，默认 15")
    p_search.add_argument("--only-docs", action="store_true",
                          help="仅保留文档类附件（PDF/Word/Excel/PPT/CSV 等），跳过图片和杂项")
    p_search.add_argument("--ext", help="仅保留指定后缀的附件，逗号分隔，如 .pdf,.docx,.xlsx")
    p_search.add_argument("--skip-transaction-docs", action="store_true",
                          help="跳过疑似财务/订单/物流单据附件（PI/SPI/PO/Invoice/Payment/报价/水单/报关/提单等）")
    p_search.add_argument("--exclude-filename", help="按文件名关键词排除附件（逗号分隔）")
    p_search.add_argument("--batch-size", type=int, default=20, help="每次 FETCH 的邮件数（默认 20，大邮箱建议 15~25）")
    p_search.add_argument("--chunk-days", type=int, default=30,
                          help="时间范围超过此天数时自动按段切片检索（默认 30 天，设 0 关闭）")
    p_search.add_argument("--all", action="store_true", help="显式遍历全箱")
    p_search.add_argument("--json", action="store_true", help="输出 JSON")
    p_search.add_argument("--save-manifest", metavar="FILE", help="输出 manifest JSON 路径")
    p_search.add_argument("--resume", action="store_true", help="断点续传")

    p_loc = sub.add_parser("import-local", help="离线导入 .eml 目录、.mbox 文件/Apple Mail 包或含 .eml 的 .zip")
    p_loc.add_argument("--input", required=True, help="本地 .eml 目录、.mbox 文件、.mbox 文件夹包或含 .eml 的 .zip")
    p_loc.add_argument("--account", default="local-export", help="邮箱代号")
    p_loc.add_argument("--save-attachments", metavar="DIR", help="附件落盘目录")
    p_loc.add_argument("--save-bodies", metavar="DIR", help="正文 .md 落盘目录")
    p_loc.add_argument("--save-manifest", metavar="FILE", help="输出 manifest JSON 路径")
    p_loc.add_argument("--save-list", metavar="FILE", help="把清单写成 Markdown 表格（取料清单.md）")
    p_loc.add_argument("--has-attachment", action="store_true", help="仅处理含真附件的邮件")
    p_loc.add_argument("--only-docs", action="store_true", help="仅保留文档类附件")
    p_loc.add_argument("--ext", help="仅保留指定后缀的附件，逗号分隔")
    p_loc.add_argument("--skip-transaction-docs", action="store_true", help="跳过疑似财务/订单/物流单据附件")
    p_loc.add_argument("--exclude-filename", help="按文件名关键词排除附件（逗号分隔）")
    p_loc.add_argument("--max-mb", type=float, default=50.0, help="单附件最大 MB")
    p_loc.add_argument("--inline-images", choices=["filter", "keep", "skip"], default=None, help="内嵌图处理策略")
    p_loc.add_argument("--min-inline-kb", type=float, default=15.0, help="filter 模式下内嵌图最小 KB")
    p_loc.add_argument("--json", action="store_true", help="输出 JSON")

    p_merge = sub.add_parser("merge-manifests", help="合并多个邮箱的 manifest JSON")
    p_merge.add_argument("--input", action="append", required=True, help="输入 manifest 路径或通配符（可重复）")
    p_merge.add_argument("--output", required=True, help="合并输出路径")
    p_merge.add_argument("--json", action="store_true", help="输出 JSON")

    return parser


def main() -> None:
    args = build_parser().parse_args()
    if args.command == "diagnose":
        cmd_diagnose(args)
    elif args.command == "config":
        cmd_config(args)
    elif args.command == "search":
        cmd_search(args)
    elif args.command == "import-local":
        cmd_import_local(args)
    elif args.command == "merge-manifests":
        cmd_merge_manifests(args)


if __name__ == "__main__":
    main()
