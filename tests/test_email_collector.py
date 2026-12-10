#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
client-email-collector 离线回归测试（含真实 TCP socket 假 IMAP 服务器，不联网、不碰真实邮箱）
覆盖全部 22 项核心契约与安全边界。
"""

import contextlib
import email
import hashlib
import imaplib
import io
import json
import mailbox
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from email.header import Header, decode_header
from email.mime.application import MIMEApplication
from email.mime.image import MIMEImage
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.utils import formataddr, formatdate
from urllib.parse import quote

SKILL_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPT_PATH = os.path.join(SKILL_ROOT, "scripts", "email_collector.py")
sys.path.insert(0, os.path.join(SKILL_ROOT, "scripts"))

import email_collector as ec  # noqa: E402


def crlf(b: bytes) -> bytes:
    return b.replace(b"\r\n", b"\n").replace(b"\n", b"\r\n")


def decode_rfc2047(raw: str) -> str:
    if not raw:
        return ""
    out = []
    for txt, enc in decode_header(raw):
        if isinstance(txt, bytes):
            out.append(txt.decode(enc or "utf-8", "ignore"))
        else:
            out.append(txt)
    return "".join(out)


def build_mail(subject: str, sender_name: str, sender_addr: str, body_plain: str = "",
               body_html: str = "", attachments=None, inlines=None, ts: int = 1760000000,
               msgid: str = None) -> bytes:
    msg = MIMEMultipart("related") if inlines else MIMEMultipart("mixed")
    if msgid:
        msg["Message-ID"] = "<%s>" % msgid
    msg["From"] = formataddr((str(Header(sender_name, "utf-8")), sender_addr))
    msg["To"] = "client@example.com"
    msg["Subject"] = Header(subject, "utf-8")
    msg["Date"] = formatdate(ts, localtime=False, usegmt=True)

    alt = MIMEMultipart("alternative")
    if body_plain:
        alt.attach(MIMEText(body_plain, "plain", "utf-8"))
    if body_html:
        alt.attach(MIMEText(body_html, "html", "utf-8"))
    msg.attach(alt)

    for att in (attachments or []):
        part = MIMEApplication(att["data"], _subtype=att.get("subtype", "pdf"))
        if att.get("filename") is None:
            part.add_header("Content-Disposition", "attachment")
        else:
            part.add_header("Content-Disposition", "attachment", filename=("utf-8", "", att["filename"]))
        msg.attach(part)

    for inl in (inlines or []):
        img = MIMEImage(inl["data"], _subtype=inl.get("subtype", "png"))
        if inl.get("cid"):
            img.add_header("Content-ID", "<%s>" % inl["cid"])
        disp = inl.get("disp", "inline")
        if inl.get("filename"):
            img.add_header("Content-Disposition", disp, filename=("utf-8", "", inl["filename"]))
        else:
            img.add_header("Content-Disposition", disp)
        msg.attach(img)

    return crlf(msg.as_bytes())


def _q(value, literal_ok=False):
    """IMAP 字符串：ASCII 用引号；非 ASCII 且允许时用字面量 {n}。"""
    if value is None:
        return b"NIL"
    b = str(value).encode("utf-8")
    if literal_ok and not str(value).isascii():
        return b"{%d}\r\n" % len(b) + b
    return b'"' + b.replace(b"\\", b"\\\\").replace(b'"', b'\\"') + b'"'


def _params(part, header, literal_names):
    items = []
    for k, v in (part.get_params(header=header, unquote=True) or [])[1:]:
        if isinstance(v, tuple):
            charset = v[0]
            val = email.utils.collapse_rfc2231_value(v)
            if literal_names:
                items += [_q(k), _q(val, True)]
            else:
                items += [_q(k + "*"), _q("%s''%s" % (charset or "utf-8", quote(val, safe="")))]
        else:
            items += [_q(k), _q(v)]
    return b"(" + b" ".join(items) + b")" if items else b"NIL"


def body_structure(part, literal_names=False) -> bytes:
    """按 RFC 3501 从 email.message 生成 BODYSTRUCTURE，供假服务器返回。"""
    if part.is_multipart():
        kids = b"".join(body_structure(p, literal_names) for p in part.get_payload())
        return b"(" + kids + b" " + _q(part.get_content_subtype().upper()) + b")"
    payload = part.get_payload()
    size = len(payload.encode("utf-8") if isinstance(payload, str) else payload)
    fields = [
        _q(part.get_content_maintype().upper()), _q(part.get_content_subtype().upper()),
        _params(part, "content-type", literal_names),
        _q(part.get("Content-ID")), b"NIL",
        _q((part.get("Content-Transfer-Encoding") or "7BIT").upper()), str(size).encode(),
    ]
    if part.get_content_maintype() == "text":
        fields.append(str(payload.count("\n")).encode())
    disp = part.get_content_disposition()
    fields.append(b"NIL")
    fields.append(b"(" + _q(disp.upper()) + b" " + _params(part, "content-disposition", literal_names) + b")"
                  if disp else b"NIL")
    fields.append(b"NIL")
    return b"(" + b" ".join(fields) + b")"


class FakeImapServer:
    """支持多文件夹、带缺口 UID、三种 FETCH 响应顺序、ID 命令、按需断线的本地假 IMAP 服务器。"""

    def __init__(self, folders_data, *, badcharset_on_nonascii=True, support_id=True,
                 drop_once_on_fetch=False, always_drop_on_fetch=False,
                 always_drop_header_fetch=False,
                 omit_uid_in_multi=False, silent_empty_on_nonascii=False, literal_names=False):
        self.folders_data = folders_data
        self.badcharset_on_nonascii = badcharset_on_nonascii
        self.silent_empty_on_nonascii = silent_empty_on_nonascii
        self.literal_names = literal_names
        self.support_id = support_id
        self.drop_once_on_fetch = drop_once_on_fetch
        self.always_drop_on_fetch = always_drop_on_fetch
        self.always_drop_header_fetch = always_drop_header_fetch
        self.omit_uid_in_multi = omit_uid_in_multi

        self.commands_log = []
        self.fetch_full_calls = []
        self.id_commands = []
        self._drop_count = 0
        self._stop = False
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.bind(("127.0.0.1", 0))
        self._sock.listen(8)
        self.port = self._sock.getsockname()[1]
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def close(self):
        self._stop = True
        try:
            self._sock.close()
        except Exception:
            pass

    def _serve(self):
        while not self._stop:
            try:
                conn, _ = self._sock.accept()
            except OSError:
                break
            t = threading.Thread(target=self._handle_conn, args=(conn,), daemon=True)
            t.start()

    def _handle_conn(self, conn: socket.socket):
        conn.settimeout(5)
        f = conn.makefile("rb")
        selected = None
        try:
            conn.sendall(b"* OK Fake IMAP Ready\r\n")
            while not self._stop:
                line = f.readline()
                if not line:
                    break
                text = line.decode("utf-8", errors="ignore").rstrip("\r\n")
                self.commands_log.append(text)
                parts = text.split(" ", 2)
                if len(parts) < 2:
                    continue
                tag, cmd = parts[0], parts[1].upper()
                rest = parts[2] if len(parts) > 2 else ""

                if cmd == "CAPABILITY":
                    caps = "IMAP4rev1 AUTH=PLAIN" + (" ID" if self.support_id else "")
                    conn.sendall(("* CAPABILITY %s\r\n" % caps).encode())
                    conn.sendall(("%s OK CAPABILITY completed\r\n" % tag).encode())
                elif cmd == "LOGIN":
                    conn.sendall(("%s OK LOGIN completed\r\n" % tag).encode())
                elif cmd == "ID":
                    self.id_commands.append((selected, text))
                    if self.support_id:
                        conn.sendall(b'* ID ("name" "fake-imap")\r\n')
                        conn.sendall(("%s OK ID completed\r\n" % tag).encode())
                    else:
                        conn.sendall(("%s BAD ID unsupported\r\n" % tag).encode())
                elif cmd == "LIST":
                    for fname, info in self.folders_data.items():
                        flags = info.get("flags", "")
                        if info.get("literal_list"):
                            bname = fname.encode("utf-8")
                            conn.sendall(('* LIST (%s) "/" {%d}\r\n' % (flags, len(bname))).encode() + bname + b"\r\n")
                        elif info.get("unquoted_list"):
                            conn.sendall(('* LIST (%s) "." %s\r\n' % (flags, fname)).encode("utf-8"))
                        else:
                            conn.sendall(('* LIST (%s) "/" "%s"\r\n' % (flags, fname)).encode("utf-8"))
                    conn.sendall(("%s OK LIST completed\r\n" % tag).encode())
                elif cmd in ("SELECT", "EXAMINE"):
                    target = rest.strip()
                    if target.startswith('"') and target.endswith('"'):
                        target = target[1:-1]
                    if target not in self.folders_data:
                        conn.sendall(("%s NO No such folder\r\n" % tag).encode())
                    else:
                        selected = target
                        n = len(self.folders_data[selected]["msgs"])
                        conn.sendall(("* %d EXISTS\r\n%s OK [READ-ONLY] SELECT completed\r\n" % (n, tag)).encode())
                elif cmd == "UID":
                    self._handle_uid(conn, tag, rest, selected)
                elif cmd == "LOGOUT":
                    conn.sendall(b"* BYE\r\n" + ("%s OK LOGOUT\r\n" % tag).encode())
                    break
                else:
                    conn.sendall(("%s BAD Unknown command %s\r\n" % (tag, cmd)).encode())
        except Exception:
            pass
        finally:
            try:
                conn.close()
            except Exception:
                pass

    def _handle_uid(self, conn: socket.socket, tag: str, rest: str, selected: str):
        if selected is None or selected not in self.folders_data:
            conn.sendall(("%s NO No folder selected\r\n" % tag).encode())
            return
        msgs = self.folders_data[selected]["msgs"]
        upper = rest.upper()
        if upper.startswith("SEARCH "):
            crit = rest[7:]
            if self.silent_empty_on_nonascii and not crit.isascii():
                conn.sendall(b"* SEARCH\r\n")
                conn.sendall(("%s OK SEARCH completed\r\n" % tag).encode())
                return
            if self.badcharset_on_nonascii and not crit.isascii():
                conn.sendall(("%s NO [BADCHARSET] UTF-8 not supported\r\n" % tag).encode())
                return
            matched = self._match_search(msgs, crit)
            conn.sendall(b"* SEARCH " + b" ".join(str(m["uid"]).encode() for m in matched) + b"\r\n")
            conn.sendall(("%s OK SEARCH completed\r\n" % tag).encode())
            return

        if upper.startswith("FETCH "):
            m = re.match(r"FETCH\s+(\S+)\s+(.+)$", rest, re.I)
            if not m:
                conn.sendall(("%s BAD invalid FETCH\r\n" % tag).encode())
                return
            uid_set = set(m.group(1).split(","))
            what = m.group(2).upper()
            if "BODYSTRUCTURE" in what:
                for seq, item in enumerate(msgs, 1):
                    if str(item["uid"]) in uid_set:
                        bs = body_structure(email.message_from_bytes(item["raw"]), self.literal_names)
                        conn.sendall(("* %d FETCH (UID %s BODYSTRUCTURE " % (seq, item["uid"])).encode()
                                     + bs + b")\r\n")
                conn.sendall(("%s OK FETCH completed\r\n" % tag).encode())
                return
            is_full = "BODY.PEEK[]" in what
            if self.always_drop_header_fetch and not is_full:
                try:
                    conn.shutdown(socket.SHUT_RDWR)
                except Exception:
                    pass
                conn.close()
                return
            if is_full:
                for u in uid_set:
                    self.fetch_full_calls.append((selected, u))
                if self.always_drop_on_fetch:
                    try:
                        conn.shutdown(socket.SHUT_RDWR)
                    except Exception:
                        pass
                    conn.close()
                    return
                if self.drop_once_on_fetch and self._drop_count == 0:
                    self._drop_count += 1
                    try:
                        conn.shutdown(socket.SHUT_RDWR)
                    except Exception:
                        pass
                    conn.close()
                    return

            for seq, item in enumerate(msgs, 1):
                uid_str = str(item["uid"])
                if uid_str not in uid_set:
                    continue
                raw = item["raw"]
                header = raw.split(b"\r\n\r\n", 1)[0] + b"\r\n\r\n"
                payload = header if "HEADER" in what else raw
                body_label = b"BODY[HEADER]" if "HEADER" in what else b"BODY[]"
                style = item.get("style", "uid_first")
                flags = item.get("flags", "").encode()

                if self.omit_uid_in_multi and len(uid_set) > 1:
                    conn.sendall(("* %d FETCH (FLAGS (%s) %s {%d}\r\n" % (
                        seq, flags.decode(), body_label.decode(), len(payload))).encode())
                    conn.sendall(payload + b")\r\n")
                elif style == "flags_first":
                    conn.sendall(("* %d FETCH (FLAGS (%s) UID %s %s {%d}\r\n" % (
                        seq, flags.decode(), uid_str, body_label.decode(), len(payload))).encode())
                    conn.sendall(payload + b")\r\n")
                elif style == "uid_after":
                    conn.sendall(("* %d FETCH (%s {%d}\r\n" % (
                        seq, body_label.decode(), len(payload))).encode())
                    conn.sendall(payload + (" UID %s FLAGS (%s))\r\n" % (uid_str, flags.decode())).encode())
                else:
                    conn.sendall(("* %d FETCH (UID %s FLAGS (%s) %s {%d}\r\n" % (
                        seq, uid_str, flags.decode(), body_label.decode(), len(payload))).encode())
                    conn.sendall(payload + b")\r\n")
            conn.sendall(("%s OK FETCH completed\r\n" % tag).encode())

    def _match_search(self, msgs, crit: str):
        up = crit.upper().strip()
        if up == "ALL":
            return msgs
        pool = list(msgs)
        if "UNSEEN" in up.split():
            pool = [m for m in pool if "\\Seen" not in m.get("flags", "")]
        m_since = re.search(r"\bSINCE\s+(\d{1,2}-[A-Za-z]{3}-\d{4})", crit, re.I)
        m_before = re.search(r"\bBEFORE\s+(\d{1,2}-[A-Za-z]{3}-\d{4})", crit, re.I)
        if m_since or m_before:
            from datetime import datetime as _dt
            s_dt = _dt.strptime(m_since.group(1), "%d-%b-%Y") if m_since else None
            b_dt = _dt.strptime(m_before.group(1), "%d-%b-%Y") if m_before else None
            filtered = []
            for m in pool:
                msg_obj = email.message_from_bytes(m["raw"])
                _, ts = ec.parse_date(msg_obj.get("Date", ""))
                if ts is None:
                    continue
                if s_dt and ts < s_dt:
                    continue
                if b_dt and ts >= b_dt:
                    continue
                filtered.append(m)
            pool = filtered
        # 提取引号里的关键词（支持 SUBJECT / BODY / OR）
        quoted = re.findall(r'"([^"]+)"', crit)
        if quoted:
            kw = quoted[-1].lower()
            hits = []
            for m in pool:
                raw_text = m["raw"].decode("utf-8", errors="ignore")
                subj_m = re.search(r"(?im)^Subject:\s*(.+)$", raw_text)
                subj = decode_rfc2047(subj_m.group(1)) if subj_m else ""
                if kw in subj.lower() or kw in raw_text.lower():
                    hits.append(m)
            return hits
        return pool


@contextlib.contextmanager
def patch_imap_ssl(port: int, recorded_timeouts=None):
    orig = ec.imaplib.IMAP4_SSL

    class PlainMock(imaplib.IMAP4):
        def __init__(self, host, _port=993, timeout=None):
            if recorded_timeouts is not None:
                recorded_timeouts.append(timeout)
            super().__init__("127.0.0.1", port)

    ec.imaplib.IMAP4_SSL = PlainMock
    try:
        yield
    finally:
        ec.imaplib.IMAP4_SSL = orig


def make_cfg(tmp_dir: str, email_addr: str = "test@qq.com", host: str = "127.0.0.1",
             port: int = 993, name: str = "测试箱") -> str:
    cfg_path = os.path.join(tmp_dir, "accounts.json")
    ec.save_accounts({
        "default": name,
        "accounts": {
            name: {
                "name": name,
                "email": email_addr,
                "password": "secret-auth-code-never-print",
                "imap_host": host,
                "imap_port": port,
            }
        },
    }, cfg_path)
    return cfg_path


def run_cli(argv, env=None):
    merged_env = os.environ.copy()
    merged_env["PYTHONUTF8"] = "1"
    if env:
        merged_env.update(env)
    return subprocess.run(
        [sys.executable, SCRIPT_PATH, *argv],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=merged_env,
    )


class TestEmailCollector(unittest.TestCase):

    def test_01_uid_gaps_and_three_response_formats(self):
        """a. 三种 FETCH 响应格式 + 带缺口 UID，正文和附件完全对应，不串。"""
        m1 = build_mail("主题A", "张三", "a@x.com", body_plain="正文A",
                        attachments=[{"filename": "A.pdf", "data": b"AAA" * 20}])
        m2 = build_mail("主题B", "李四", "b@x.com", body_plain="正文B",
                        attachments=[{"filename": "B.pdf", "data": b"BBB" * 20}])
        m3 = build_mail("主题C", "王五", "c@x.com", body_plain="正文C",
                        attachments=[{"filename": "C.pdf", "data": b"CCC" * 20}])
        srv = FakeImapServer({
            "INBOX": {"msgs": [
                {"uid": 7, "raw": m1, "style": "uid_first"},
                {"uid": 15, "raw": m2, "style": "flags_first"},
                {"uid": 29, "raw": m3, "style": "uid_after"},
            ]}
        })
        with tempfile.TemporaryDirectory() as tmp:
            cfg = make_cfg(tmp, port=srv.port)
            bodies = os.path.join(tmp, "正文")
            atts = os.path.join(tmp, "附件")
            manifest = os.path.join(tmp, "m.json")
            with patch_imap_ssl(srv.port):
                args = ec.build_parser().parse_args([
                    "search", "--config", cfg, "--all",
                    "--save-bodies", bodies, "--save-attachments", atts, "--save-manifest", manifest,
                ])
                ec.cmd_search(args)
            data = json.load(open(manifest, encoding="utf-8"))
            by_uid = {r["uid"]: r for r in data["results"]}
            self.assertEqual(set(by_uid.keys()), {"7", "15", "29"})
            self.assertIn("正文A", open(by_uid["7"]["body_path"], encoding="utf-8").read())
            self.assertIn("正文B", open(by_uid["15"]["body_path"], encoding="utf-8").read())
            self.assertIn("正文C", open(by_uid["29"]["body_path"], encoding="utf-8").read())
            self.assertEqual(open(by_uid["7"]["attachments"][0]["saved_to"], "rb").read(), b"AAA" * 20)
            self.assertEqual(open(by_uid["29"]["attachments"][0]["saved_to"], "rb").read(), b"CCC" * 20)
        srv.close()

    def test_02_missing_uid_never_uses_seq(self):
        """b. 批量响应缺失 UID 时，不用序号顶替，记入 failed。"""
        m1 = build_mail("主题1", "A", "a@x.com", body_plain="P1")
        m2 = build_mail("主题2", "B", "b@x.com", body_plain="P2")
        srv = FakeImapServer({
            "INBOX": {"msgs": [{"uid": 7, "raw": m1}, {"uid": 20, "raw": m2}]},
        }, omit_uid_in_multi=True)
        with tempfile.TemporaryDirectory() as tmp:
            cfg = make_cfg(tmp, port=srv.port)
            with patch_imap_ssl(srv.port):
                client = ec.ReadonlySearchClient(ec.resolve_account(ec.load_accounts(cfg), None))
                client.connect_imap()
                client._select("INBOX", readonly=True)
                got = client.fetch_many(["7", "20"])
                client.close()
            self.assertEqual(got, {})
            self.assertEqual(sorted(u for _, u in client.failed), ["20", "7"])
        srv.close()

    def test_03_reconnect_once_and_always_fail(self):
        """c & d. 断线一次确实重连且一封不少；一直断线不写空文件、退出码 3。"""
        m1 = build_mail("断线重连测试", "A", "a@x.com", body_plain="完整正文")
        srv1 = FakeImapServer({"INBOX": {"msgs": [{"uid": 9, "raw": m1}]}}, drop_once_on_fetch=True)
        with tempfile.TemporaryDirectory() as tmp:
            cfg = make_cfg(tmp, port=srv1.port)
            bodies = os.path.join(tmp, "正文")
            manifest = os.path.join(tmp, "m.json")
            with patch_imap_ssl(srv1.port):
                args = ec.build_parser().parse_args([
                    "search", "--config", cfg, "--all", "--save-bodies", bodies, "--save-manifest", manifest,
                ])
                ec.cmd_search(args)
            data = json.load(open(manifest, encoding="utf-8"))
            self.assertEqual(data["count"], 1)
            self.assertEqual(data["failed"], [])
            self.assertGreaterEqual(len([c for c in srv1.commands_log if "LOGIN" in c]), 2)
        srv1.close()

        srv2 = FakeImapServer({"INBOX": {"msgs": [{"uid": 9, "raw": m1}]}}, always_drop_on_fetch=True)
        with tempfile.TemporaryDirectory() as tmp:
            cfg = make_cfg(tmp, port=srv2.port)
            bodies = os.path.join(tmp, "正文")
            manifest = os.path.join(tmp, "m.json")
            with patch_imap_ssl(srv2.port):
                args = ec.build_parser().parse_args([
                    "search", "--config", cfg, "--all", "--save-bodies", bodies, "--save-manifest", manifest,
                ])
                ec.ReadonlySearchClient.RETRY_DELAY = 0
                with self.assertRaises(SystemExit) as cm:
                    ec.cmd_search(args)
                self.assertEqual(cm.exception.code, 3)
            self.assertFalse(os.path.exists(bodies) and os.listdir(bodies))
            data = json.load(open(manifest, encoding="utf-8"))
            self.assertEqual(len(data["failed"]), 1)
        srv2.close()

    def test_04_resume_dedupe_and_clear_old_partial(self):
        """e & q. --resume 补全且不重复写签名图，成功后删进度；不带 --resume 清旧进度。"""
        sig = b"S" * (20 * 1024)
        m1 = build_mail("第一封", "A", "a@x.com", body_plain="一",
                        body_html='<img src="cid:sig1">',
                        inlines=[{"data": sig, "cid": "sig1", "filename": "sig.png"}], ts=1760000100)
        m2 = build_mail("第二封", "B", "b@x.com", body_plain="二",
                        body_html='<img src="cid:sig1">',
                        inlines=[{"data": sig, "cid": "sig1", "filename": "sig.png"}], ts=1760000200)
        srv = FakeImapServer({"INBOX": {"msgs": [{"uid": 3, "raw": m1}, {"uid": 8, "raw": m2}]}})
        with tempfile.TemporaryDirectory() as tmp:
            cfg = make_cfg(tmp, port=srv.port)
            atts = os.path.join(tmp, "附件")
            manifest = os.path.join(tmp, "m.json")
            partial = manifest + ".partial.jsonl"
            # 先取一封写入 partial 模拟中断
            first_att = os.path.join(atts, "内嵌图", "sig.png")
            os.makedirs(os.path.dirname(first_att), exist_ok=True)
            open(first_att, "wb").write(sig)
            ec.append_partial(partial, {
                "_type": "mail",
                "record": {
                    "account": "测试箱", "folder": "INBOX", "uid": "8", "date": "",
                    "sender": "B", "subject": "第二封", "body_path": None,
                    "attachments": [{"filename": "sig.png", "kind": "inline", "bytes": len(sig),
                                     "sha256": ec.sha256_bytes(sig), "saved_to": os.path.abspath(first_att),
                                     "saved_name": "sig.png", "duplicate_of": None, "skipped": None, "warning": None}],
                },
            })
            with patch_imap_ssl(srv.port):
                args = ec.build_parser().parse_args([
                    "search", "--config", cfg, "--all", "--resume",
                    "--save-attachments", atts, "--save-manifest", manifest,
                ])
                ec.cmd_search(args)
            self.assertFalse(os.path.exists(partial))
            inline_files = os.listdir(os.path.join(atts, "内嵌图"))
            self.assertEqual(inline_files, ["sig.png"])
            data = json.load(open(manifest, encoding="utf-8"))
            rec3 = [r for r in data["results"] if r["uid"] == "3"][0]
            self.assertEqual(rec3["attachments"][0]["duplicate_of"], os.path.abspath(first_att))

            # 不带 --resume 时必须清掉旧进度文件，不被干扰
            ec.append_partial(partial, {
                "_type": "mail",
                "record": {"account": "测试箱", "folder": "INBOX", "uid": "999", "date": "",
                           "sender": "OLD", "subject": "旧进度幽灵", "body_path": None, "attachments": []},
            })
            with patch_imap_ssl(srv.port):
                args2 = ec.build_parser().parse_args([
                    "search", "--config", cfg, "--all", "--save-manifest", manifest,
                ])
                ec.cmd_search(args2)
            data2 = json.load(open(manifest, encoding="utf-8"))
            self.assertNotIn("999", [r["uid"] for r in data2["results"]])
        srv.close()

    def test_05_scan_limit_truncation_and_zero(self):
        """f. 超过 --scan-limit 警告并退出码 3；--scan-limit 0 全部取到。"""
        msgs = [{"uid": i * 3, "raw": build_mail("信 %d" % i, "A", "a@x.com", body_plain="内容 %d" % i)}
                for i in range(1, 6)]
        srv = FakeImapServer({"INBOX": {"msgs": msgs}})
        with tempfile.TemporaryDirectory() as tmp:
            cfg = make_cfg(tmp, port=srv.port)
            manifest = os.path.join(tmp, "m.json")
            with patch_imap_ssl(srv.port):
                args = ec.build_parser().parse_args([
                    "search", "--config", cfg, "--keyword", "内容", "--scan-limit", "2",
                    "--save-manifest", manifest,
                ])
                buf = io.StringIO()
                with contextlib.redirect_stderr(buf):
                    with self.assertRaises(SystemExit) as cm:
                        ec.cmd_search(args)
                self.assertEqual(cm.exception.code, 3)
                self.assertIn("只扫描最新 2 封", buf.getvalue())

                args_all = ec.build_parser().parse_args([
                    "search", "--config", cfg, "--keyword", "内容", "--scan-limit", "0",
                    "--limit", "0", "--save-manifest", manifest,
                ])
                ec.cmd_search(args_all)
                data = json.load(open(manifest, encoding="utf-8"))
                self.assertEqual(data["count"], 5)
        srv.close()

    def test_06_stream_to_disk_before_next_email(self):
        """g. 边取边存：取第二封信时，第一封信的附件已经在磁盘上。"""
        att1 = b"FIRST_PDF" * 20
        m1 = build_mail("第一", "A", "a@x.com", body_plain="1",
                        attachments=[{"filename": "first.pdf", "data": att1}], ts=1760000200)
        m2 = build_mail("第二", "B", "b@x.com", body_plain="2", ts=1760000100)
        srv = FakeImapServer({"INBOX": {"msgs": [{"uid": 2, "raw": m1}, {"uid": 1, "raw": m2}]}})
        with tempfile.TemporaryDirectory() as tmp:
            cfg = make_cfg(tmp, port=srv.port)
            atts = os.path.join(tmp, "附件")
            seen_on_disk_during_second = []
            orig_fetch_full = ec.ReadonlySearchClient.fetch_full

            def spy_fetch(self_client, uid, cache=False):
                if str(uid) == "1":
                    seen_on_disk_during_second.append(os.path.exists(os.path.join(atts, "first.pdf")))
                return orig_fetch_full(self_client, uid, cache=cache)

            ec.ReadonlySearchClient.fetch_full = spy_fetch
            try:
                with patch_imap_ssl(srv.port):
                    args = ec.build_parser().parse_args([
                        "search", "--config", cfg, "--all", "--save-attachments", atts,
                    ])
                    ec.cmd_search(args)
            finally:
                ec.ReadonlySearchClient.fetch_full = orig_fetch_full
            self.assertEqual(seen_on_disk_during_second, [True])
        srv.close()

    def test_07_unnamed_pdf_and_inline_filtering_and_skip(self):
        """h & o & p. 无文件名真附件 PDF 保存；大 cid 图存 内嵌图\\；小占位图记 inline_small；签名图去重；skip 模式。"""
        big_shot = b"B" * (20 * 1024)
        tiny_logo = b"T" * 512
        sig = b"G" * (18 * 1024)
        m1 = build_mail(
            "内嵌图测试1", "A", "a@x.com",
            body_html='<p>截图：<img src="cid:shot1"><img src="cid:tiny1"><img src="cid:sig1"></p>',
            attachments=[{"filename": None, "data": b"%PDF-unnamed", "subtype": "pdf"}],
            inlines=[
                {"data": big_shot, "cid": "shot1", "filename": "shot.png"},
                {"data": tiny_logo, "cid": "tiny1", "filename": "tiny.png"},
                {"data": sig, "cid": "sig1", "filename": "banner.png"},
            ],
            ts=1760000300,
        )
        m2 = build_mail("内嵌图测试2", "B", "b@x.com", body_html='<img src="cid:sig2">',
                        inlines=[{"data": sig, "cid": "sig2", "filename": "banner.png"}], ts=1760000200)
        m3 = build_mail("内嵌图测试3", "C", "c@x.com", body_html='<img src="cid:sig3">',
                        inlines=[{"data": sig, "cid": "sig3", "filename": "banner.png"}], ts=1760000100)
        srv = FakeImapServer({"INBOX": {"msgs": [{"uid": 1, "raw": m1}, {"uid": 2, "raw": m2}, {"uid": 3, "raw": m3}]}})
        with tempfile.TemporaryDirectory() as tmp:
            cfg = make_cfg(tmp, port=srv.port)
            atts = os.path.join(tmp, "附件")
            manifest = os.path.join(tmp, "m.json")
            with patch_imap_ssl(srv.port):
                args = ec.build_parser().parse_args([
                    "search", "--config", cfg, "--all", "--save-attachments", atts, "--save-manifest", manifest,
                ])
                ec.cmd_search(args)
            data = json.load(open(manifest, encoding="utf-8"))
            r1 = [r for r in data["results"] if r["uid"] == "1"][0]
            unnamed_att = [a for a in r1["attachments"] if a["filename"].startswith("unnamed-")][0]
            self.assertTrue(os.path.exists(unnamed_att["saved_to"]))
            self.assertTrue(os.path.exists(os.path.join(atts, "内嵌图", "shot.png")))
            self.assertFalse(os.path.exists(os.path.join(atts, "内嵌图", "tiny.png")))
            tiny_rec = [a for a in r1["attachments"] if a["filename"] == "tiny.png"][0]
            self.assertEqual(tiny_rec["skipped"], "inline_small")
            self.assertEqual(data["attachment_summary"]["deduped_count"], 2)

            # skip 模式
            atts_skip = os.path.join(tmp, "附件skip")
            m_skip = os.path.join(tmp, "mskip.json")
            with patch_imap_ssl(srv.port):
                args_skip = ec.build_parser().parse_args([
                    "search", "--config", cfg, "--all", "--inline-images", "skip",
                    "--save-attachments", atts_skip, "--save-manifest", m_skip,
                ])
                ec.cmd_search(args_skip)
            self.assertFalse(os.path.exists(os.path.join(atts_skip, "内嵌图")))
            skip_data = json.load(open(m_skip, encoding="utf-8"))
            self.assertTrue(any(a["skipped"] == "inline_skipped" for a in skip_data["results"][0]["attachments"]))
        srv.close()

    def test_08_folders_parsing_quoting_and_cross_folder_uid(self):
        """i & j. 不带引号/字面量文件夹名解析、带空格 SELECT 加引号、多文件夹同 UID=1 不串。"""
        m_inbox = build_mail("收件箱信", "A", "a@x.com", body_plain="来自INBOX",
                             attachments=[{"filename": "same.pdf", "data": b"INBOX_FILE"}])
        m_sent = build_mail("已发送信", "B", "b@x.com", body_plain="来自Sent",
                            attachments=[{"filename": "same.pdf", "data": b"SENT_FILE"}])
        srv = FakeImapServer({
            "INBOX": {"msgs": [{"uid": 1, "raw": m_inbox}], "unquoted_list": True},
            "Sent Messages": {"msgs": [{"uid": 1, "raw": m_sent}], "literal_list": True},
            "Trash": {"msgs": [], "flags": "\\Noselect"},
        })
        with tempfile.TemporaryDirectory() as tmp:
            cfg = make_cfg(tmp, port=srv.port)
            atts = os.path.join(tmp, "附件")
            manifest = os.path.join(tmp, "m.json")
            with patch_imap_ssl(srv.port):
                args = ec.build_parser().parse_args([
                    "search", "--config", cfg, "--all", "--all-folders",
                    "--save-attachments", atts, "--save-manifest", manifest,
                ])
                ec.cmd_search(args)
            select_cmds = [c for c in srv.commands_log if "EXAMINE" in c or "SELECT" in c]
            self.assertTrue(any('"Sent Messages"' in c for c in select_cmds))
            data = json.load(open(manifest, encoding="utf-8"))
            self.assertEqual(data["count"], 2)
            by_folder = {r["folder"]: r for r in data["results"]}
            p1 = by_folder["INBOX"]["attachments"][0]["saved_to"]
            p2 = by_folder["Sent Messages"]["attachments"][0]["saved_to"]
            self.assertNotEqual(p1, p2)
            self.assertEqual(open(p1, "rb").read(), b"INBOX_FILE")
            self.assertEqual(open(p2, "rb").read(), b"SENT_FILE")
        srv.close()

    def test_09_chinese_fallback_two_stage_and_readonly_contract(self):
        """k & m & n. 中文两阶段回退，同一封信只下一次 BODY.PEEK[]，换行/表格保留，不含发件人邮箱，全程只读。"""
        m_a = build_mail("报价单汇总", "A", "secret_a@x.com", body_plain="不含词")
        m_b = build_mail("普通标题", "B", "secret_b@x.com",
                         body_html="<p>第一行</p><table><tr><td>型号</td><td>报价</td></tr></table>")
        m_c = build_mail("无关邮件", "C", "secret_c@x.com", body_plain="完全无关")
        srv = FakeImapServer({
            "INBOX": {"msgs": [
                {"uid": 1, "raw": m_a},
                {"uid": 2, "raw": m_b},
                {"uid": 3, "raw": m_c},
            ]}
        })
        with tempfile.TemporaryDirectory() as tmp:
            cfg = make_cfg(tmp, port=srv.port)
            with patch_imap_ssl(srv.port):
                for where, expected in [("subject", {"1"}), ("body", {"2"}), ("any", {"1", "2"})]:
                    bodies = os.path.join(tmp, "bodies_" + where)
                    manifest = os.path.join(tmp, "m_%s.json" % where)
                    srv.fetch_full_calls.clear()
                    args = ec.build_parser().parse_args([
                        "search", "--config", cfg, "--keyword", "报价", "--where", where,
                        "--limit", "0", "--save-bodies", bodies, "--save-manifest", manifest,
                    ])
                    ec.cmd_search(args)
                    data = json.load(open(manifest, encoding="utf-8"))
                    self.assertEqual({r["uid"] for r in data["results"]}, expected)
                    if where == "body":
                        md_text = open(data["results"][0]["body_path"], encoding="utf-8").read()
                        self.assertIn("型号\t报价", md_text)
                        self.assertNotIn("secret_b@x.com", md_text)
            for cmd in srv.commands_log:
                up = cmd.upper()
                self.assertNotIn("STORE", up)
                self.assertNotIn("EXPUNGE", up)
                self.assertNotIn("COPY", up)
                self.assertNotIn("APPEND", up)
                if "BODY[" in up:
                    self.assertIn("BODY.PEEK[", up)
        srv.close()

    def test_10_163_id_command_sent_and_unsupported_safe(self):
        """r. 163 账号登录后在 SELECT 前发 IMAP ID 命令；不支持 ID 的服务器也不挂。"""
        m1 = build_mail("测试163", "A", "a@163.com", body_plain="hi")
        srv1 = FakeImapServer({"INBOX": {"msgs": [{"uid": 5, "raw": m1}]}}, support_id=True)
        with tempfile.TemporaryDirectory() as tmp:
            cfg = make_cfg(tmp, email_addr="user@163.com", port=srv1.port, name="网易163")
            with patch_imap_ssl(srv1.port):
                args = ec.build_parser().parse_args(["search", "--config", cfg, "--all"])
                ec.cmd_search(args)
            self.assertTrue(len(srv1.id_commands) >= 1)
            self.assertIsNone(srv1.id_commands[0][0])  # 在 SELECT 之前发出
        srv1.close()

        srv2 = FakeImapServer({"INBOX": {"msgs": [{"uid": 5, "raw": m1}]}}, support_id=False)
        with tempfile.TemporaryDirectory() as tmp:
            cfg = make_cfg(tmp, email_addr="user@163.com", port=srv2.port, name="网易163")
            with patch_imap_ssl(srv2.port):
                args = ec.build_parser().parse_args(["search", "--config", cfg, "--all"])
                ec.cmd_search(args)
        srv2.close()

    def test_11_import_local_eml_mbox_and_merge_manifests(self):
        """s & t. import-local 离线导入 .eml 与 .mbox（子进程无凭据隔离），以及 merge-manifests 合并。"""
        with tempfile.TemporaryDirectory() as tmp:
            eml_dir = os.path.join(tmp, "foxmail_export", "收件箱")
            os.makedirs(eml_dir, exist_ok=True)
            sig = b"M" * (20 * 1024)
            m1 = build_mail("本地EML报价", "张三", "zs@x.com", body_plain="EML正文内容",
                            attachments=[{"filename": "产品册.pdf", "data": b"PDF1"}],
                            inlines=[{"data": sig, "cid": "s1", "filename": "s.png"}],
                            body_html='<img src="cid:s1">')
            open(os.path.join(eml_dir, "001.eml"), "wb").write(m1)

            mbox_path = os.path.join(tmp, "takeout.mbox")
            mb = mailbox.mbox(mbox_path)
            mb.add(build_mail("Takeout邮件", "李四", "ls@x.com", body_plain="MBOX正文",
                              attachments=[{"filename": "目录.pdf", "data": b"PDF2"}]))
            mb.flush()
            mb.close()

            # 无凭据隔离测试 import-local
            m_eml = os.path.join(tmp, "manifest-eml.json")
            res1 = run_cli([
                "import-local", "--input", os.path.join(tmp, "foxmail_export"),
                "--account", "老板Foxmail",
                "--save-bodies", os.path.join(tmp, "out1", "正文"),
                "--save-attachments", os.path.join(tmp, "out1", "附件"),
                "--save-manifest", m_eml,
            ], env={"EMAIL_COLLECTOR_CONFIG": os.path.join(tmp, "nonexistent.json")})
            self.assertEqual(res1.returncode, 0, res1.stderr)

            m_mbox = os.path.join(tmp, "manifest-mbox.json")
            res2 = run_cli([
                "import-local", "--input", mbox_path,
                "--account", "谷歌Takeout",
                "--save-bodies", os.path.join(tmp, "out2", "正文"),
                "--save-attachments", os.path.join(tmp, "out2", "附件"),
                "--save-manifest", m_mbox,
            ])
            self.assertEqual(res2.returncode, 0, res2.stderr)

            merged = os.path.join(tmp, "mail-manifest.json")
            res3 = run_cli([
                "merge-manifests",
                "--input", os.path.join(tmp, "manifest-*.json"),
                "--output", merged,
            ])
            self.assertEqual(res3.returncode, 0, res3.stderr)
            data = json.load(open(merged, encoding="utf-8"))
            self.assertEqual(data["count"], 2)
            self.assertEqual(set(data["accounts"]), {"老板Foxmail", "谷歌Takeout"})
            for r in data["results"]:
                self.assertTrue(os.path.exists(r["body_path"]))
                self.assertTrue(any(os.path.exists(a["saved_to"]) for a in r["attachments"] if a.get("saved_to")))

    def test_12_config_diagnose_and_validation_errors(self):
        """config 绝不回显密码、clear-all 生效、diagnose 识别准确、无检索条件退出码 2。"""
        with tempfile.TemporaryDirectory() as tmp:
            cfg = os.path.join(tmp, "cfg.json")
            res_add = run_cli([
                "config", "--config", cfg, "add",
                "--name", "老板QQ", "--email", "boss@qq.com", "--password", "SUPER_SECRET_1234",
            ])
            self.assertEqual(res_add.returncode, 0, res_add.stderr)
            self.assertNotIn("SUPER_SECRET_1234", res_add.stdout)

            res_list = run_cli(["config", "--config", cfg, "list"])
            self.assertIn("老板QQ", res_list.stdout)
            self.assertNotIn("SUPER_SECRET_1234", res_list.stdout)

            res_clr = run_cli(["config", "--config", cfg, "clear-all", "--yes"])
            self.assertEqual(res_clr.returncode, 0)
            self.assertFalse(os.path.exists(cfg))

            res_bad = run_cli(["search", "--has-attachment", "--folder", "INBOX"])
            self.assertEqual(res_bad.returncode, 2)

            d_outlook = ec.diagnose_email("a@outlook.com", mx_lookup_fn=lambda _: [])
            self.assertEqual(d_outlook["route"], "client_export")
            d_exmail = ec.diagnose_email("a@company.com", mx_lookup_fn=lambda _: ["mxbiz1.qq.com"])
            self.assertEqual(d_exmail["imap_host"], "imap.exmail.qq.com")
            d_ali = ec.diagnose_email("a@company.com", mx_lookup_fn=lambda _: ["mxn.mxhichina.com"])
            self.assertEqual(d_ali["imap_host"], "imap.qiye.aliyun.com")
            d_feishu = ec.diagnose_email("a@company.com", mx_lookup_fn=lambda _: ["mx1.feishu.cn"])
            self.assertEqual(d_feishu["imap_host"], "imap.feishu.cn")

    def test_13_chinese_keyword_ignores_silent_empty_server_search(self):
        """服务端对中文 SEARCH 回 OK 但结果为空时，仍要靠本地匹配找到邮件。"""
        m1 = build_mail("报价单", "A", "a@x.com", body_plain="正文")
        m2 = build_mail("无关", "B", "b@x.com", body_plain="正文里有报价")
        srv = FakeImapServer({"INBOX": {"msgs": [{"uid": 4, "raw": m1}, {"uid": 9, "raw": m2}]}},
                             badcharset_on_nonascii=False, silent_empty_on_nonascii=True)
        with tempfile.TemporaryDirectory() as tmp:
            cfg = make_cfg(tmp, port=srv.port)
            manifest = os.path.join(tmp, "m.json")
            with patch_imap_ssl(srv.port):
                args = ec.build_parser().parse_args([
                    "search", "--config", cfg, "--keyword", "报价", "--limit", "0",
                    "--save-manifest", manifest,
                ])
                ec.cmd_search(args)
            data = json.load(open(manifest, encoding="utf-8"))
            self.assertEqual({r["uid"] for r in data["results"]}, {"4", "9"})
        srv.close()

    def test_14_server_search_not_truncated_by_limit(self):
        """--limit 只限制导出封数，不能在服务端结果上先砍掉一截。"""
        msgs = [{"uid": i, "raw": build_mail("invoice %d" % i, "A", "a@x.com", body_plain="x",
                                              ts=1760000000 + i)} for i in range(1, 13)]
        srv = FakeImapServer({"INBOX": {"msgs": msgs}})
        with tempfile.TemporaryDirectory() as tmp:
            cfg = make_cfg(tmp, port=srv.port)
            manifest = os.path.join(tmp, "m.json")
            with patch_imap_ssl(srv.port):
                args = ec.build_parser().parse_args([
                    "search", "--config", cfg, "--keyword", "invoice", "--limit", "2",
                    "--save-manifest", manifest,
                ])
                client_rows = []
                orig = ec.search_folder

                def spy(client, folder, a):
                    rows, method = orig(client, folder, a)
                    client_rows.extend(rows)
                    return rows, method

                ec.search_folder = spy
                try:
                    ec.cmd_search(args)
                finally:
                    ec.search_folder = orig
            self.assertEqual(len(client_rows), 12)
            data = json.load(open(manifest, encoding="utf-8"))
            self.assertEqual({r["uid"] for r in data["results"]}, {"12", "11"})
        srv.close()

    def test_15_list_mode_guard_and_password_input(self):
        """--list-attachments 不能和落盘参数同用；授权码可走 stdin，非终端又没给时拒绝。"""
        with tempfile.TemporaryDirectory() as tmp:
            res_list = run_cli(["search", "--all", "--list-attachments",
                                "--save-attachments", os.path.join(tmp, "a")])
            self.assertEqual(res_list.returncode, 2)

            cfg = os.path.join(tmp, "cfg.json")
            res_stdin = subprocess.run(
                [sys.executable, SCRIPT_PATH, "config", "--config", cfg, "add",
                 "--name", "老板QQ", "--email", "boss@qq.com", "--password-stdin"],
                input="CODE_FROM_STDIN\n", capture_output=True, text=True, encoding="utf-8",
                env={**os.environ, "PYTHONUTF8": "1"},
            )
            self.assertEqual(res_stdin.returncode, 0, res_stdin.stderr)
            self.assertNotIn("CODE_FROM_STDIN", res_stdin.stdout + res_stdin.stderr)
            self.assertEqual(ec.load_accounts(cfg)["accounts"]["老板QQ"]["password"], "CODE_FROM_STDIN")

            res_none = subprocess.run(
                [sys.executable, SCRIPT_PATH, "config", "--config", cfg, "add",
                 "--name", "x", "--email", "x@qq.com"],
                stdin=subprocess.DEVNULL, capture_output=True, text=True, encoding="utf-8",
                env={**os.environ, "PYTHONUTF8": "1"},
            )
            self.assertEqual(res_none.returncode, 2)

    def test_16_config_test_warns_recent_window(self):
        """INBOX 最早只能看到近几天的信时，config test 要提示收取范围可能仍是近 30 天。"""
        recent = int(time.time()) - 3 * 86400
        m1 = build_mail("最近的信", "A", "a@x.com", body_plain="x", ts=recent)
        srv = FakeImapServer({"INBOX": {"msgs": [{"uid": 5, "raw": m1}]}})
        with tempfile.TemporaryDirectory() as tmp:
            cfg = make_cfg(tmp, port=srv.port)
            with patch_imap_ssl(srv.port):
                args = ec.build_parser().parse_args(["config", "--config", cfg, "test"])
                err = io.StringIO()
                with contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
                    ec.cmd_config(args)
            self.assertIn("近 30 天", err.getvalue())
        srv.close()

    def _list_mode_mails(self):
        big = b"P" * 30000
        m1 = build_mail("目录册", "A", "a@x.com", body_plain="见附件",
                        attachments=[{"filename": "产品目录 2026.pdf", "data": big},
                                     {"filename": None, "data": b"%PDF-1.4 unnamed", "subtype": "pdf"}],
                        ts=1760000200)
        m2 = build_mail("截图", "B", "b@x.com", body_html='<img src="cid:shot1">',
                        inlines=[{"data": b"I" * 20000, "cid": "shot1", "filename": "shot.png"}],
                        ts=1760000100)
        return [{"uid": 3, "raw": m1}, {"uid": 11, "raw": m2}], len(big)

    def test_18_list_mode_uses_bodystructure_only(self):
        """列清单只取 BODYSTRUCTURE：不发 BODY.PEEK[]，附件名（RFC 2231 与字面量两种）、无名 PDF、估算大小都对。"""
        for literal in (False, True):
            msgs, big_len = self._list_mode_mails()
            srv = FakeImapServer({"INBOX": {"msgs": msgs}}, literal_names=literal)
            with tempfile.TemporaryDirectory() as tmp:
                cfg = make_cfg(tmp, port=srv.port)
                list_md = os.path.join(tmp, "取料清单.md")
                with patch_imap_ssl(srv.port):
                    args = ec.build_parser().parse_args([
                        "search", "--config", cfg, "--all", "--limit", "0", "--list-attachments",
                        "--json", "--save-list", list_md,
                    ])
                    out = io.StringIO()
                    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
                        ec.cmd_search(args)
                data = json.loads(out.getvalue())
                self.assertEqual(srv.fetch_full_calls, [], "列清单不应下载整封信")
                self.assertEqual(data["mode"], "list")
                by_uid = {r["uid"]: r for r in data["results"]}
                names = {t["filename"]: t for t in by_uid["3"]["attachments"]}
                self.assertIn("产品目录 2026.pdf", names, literal)
                self.assertEqual(names["产品目录 2026.pdf"]["kind"], "attachment")
                self.assertLess(abs(names["产品目录 2026.pdf"]["bytes"] - big_len), big_len * 0.05)
                self.assertTrue(any(n.startswith("unnamed-") and n.endswith(".pdf") for n in names))
                self.assertEqual(by_uid["11"]["attachments"][0]["kind"], "inline")
                md = open(list_md, encoding="utf-8").read()
                self.assertIn("产品目录 2026.pdf", md)
                self.assertIn("只列清单", md)
            srv.close()

    def test_19_list_and_fetch_agree_on_attachment_names(self):
        """同一批信，列清单和真正落盘得到的附件名与类型一致。"""
        msgs, _ = self._list_mode_mails()
        srv = FakeImapServer({"INBOX": {"msgs": msgs}})
        with tempfile.TemporaryDirectory() as tmp:
            cfg = make_cfg(tmp, port=srv.port)
            outs = {}
            for mode in ("list", "fetch"):
                argv = ["search", "--config", cfg, "--all", "--limit", "0", "--json"]
                argv += ["--list-attachments"] if mode == "list" else ["--save-attachments", os.path.join(tmp, "a")]
                with patch_imap_ssl(srv.port):
                    buf = io.StringIO()
                    with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(io.StringIO()):
                        ec.cmd_search(ec.build_parser().parse_args(argv))
                outs[mode] = {r["uid"]: sorted((t["filename"], t["kind"]) for t in r["attachments"])
                              for r in json.loads(buf.getvalue())["results"]}
            self.assertEqual(outs["list"], outs["fetch"])
        srv.close()

    def test_20_cross_folder_duplicates_by_message_id(self):
        """Gmail 式「所有邮件」：同一 Message-ID 只取一次，优先保留 INBOX；只在所有邮件里的信不丢。"""
        same = build_mail("同一封", "A", "a@x.com", body_plain="x",
                          attachments=[{"filename": "q.pdf", "data": b"Q" * 50}], msgid="dup-1@x")
        archived = build_mail("已归档", "B", "b@x.com", body_plain="y", msgid="only-all@x")
        srv = FakeImapServer({
            "INBOX": {"msgs": [{"uid": 1, "raw": same}]},
            "[Gmail]/All Mail": {"msgs": [{"uid": 1, "raw": same}, {"uid": 2, "raw": archived}],
                                 "flags": "\\HasNoChildren \\All"},
            "[Gmail]/Starred": {"msgs": [{"uid": 5, "raw": same}], "flags": "\\HasNoChildren \\Flagged"},
        })
        with tempfile.TemporaryDirectory() as tmp:
            cfg = make_cfg(tmp, port=srv.port)
            manifest = os.path.join(tmp, "m.json")
            bodies = os.path.join(tmp, "正文")
            with patch_imap_ssl(srv.port):
                args = ec.build_parser().parse_args([
                    "search", "--config", cfg, "--all", "--all-folders", "--limit", "0",
                    "--save-bodies", bodies, "--save-manifest", manifest,
                ])
                with contextlib.redirect_stderr(io.StringIO()):
                    ec.cmd_search(args)
            data = json.load(open(manifest, encoding="utf-8"))
            self.assertEqual(data["count"], 2)
            self.assertEqual(data["cross_folder_duplicates"], 2)
            by_subject = {r["subject"]: r for r in data["results"]}
            self.assertEqual(by_subject["同一封"]["folder"], "INBOX")
            self.assertEqual(sorted(by_subject["同一封"]["also_in"]), ["[Gmail]/All Mail", "[Gmail]/Starred"])
            self.assertEqual(by_subject["已归档"]["folder"], "[Gmail]/All Mail")
            self.assertEqual(len(os.listdir(bodies)), 2)
        srv.close()

    def test_21_import_local_dedupes_and_streams(self):
        """import-local：两个导出文件夹里的同一封信只导一次；mbox 逐封读取。"""
        with tempfile.TemporaryDirectory() as tmp:
            src = os.path.join(tmp, "export")
            for sub in ("收件箱", "已发送"):
                os.makedirs(os.path.join(src, sub))
                open(os.path.join(src, sub, "1.eml"), "wb").write(
                    build_mail("同一封", "A", "a@x.com", body_plain="x", msgid="same@x"))
            mb = mailbox.mbox(os.path.join(src, "takeout.mbox"))
            for i in range(3):
                mb.add(build_mail("mbox %d" % i, "C", "c@x.com", body_plain="m", msgid="mb%d@x" % i))
            mb.flush()
            mb.close()
            gen = ec._iter_local_messages(src)
            self.assertFalse(isinstance(gen, list))
            manifest = os.path.join(tmp, "m.json")
            res = run_cli(["import-local", "--input", src, "--account", "导出",
                           "--save-bodies", os.path.join(tmp, "正文"), "--save-manifest", manifest,
                           "--save-list", os.path.join(tmp, "清单.md")])
            self.assertEqual(res.returncode, 0, res.stderr)
            data = json.load(open(manifest, encoding="utf-8"))
            self.assertEqual(data["count"], 4)
            self.assertEqual(data["cross_folder_duplicates"], 1)
            self.assertTrue(os.path.exists(os.path.join(tmp, "清单.md")))

    def test_22_provider_table_matches_official_docs(self):
        """识别表关键地址与官方文档一致。"""
        cases = {
            ("a@company.com", ("qiye163mx01.mxmail.netease.com",)): "imaphz.qiye.163.com",
            ("a@company.com", ("mx.ym.163.com",)): "imap.ym.163.com",
            ("a@vip.126.com", ()): "imap.vip.126.com",
            ("a@188.com", ()): "imap.188.com",
            ("a@company.com", ("mx1.qiye.aliyun.com",)): "imap.qiye.aliyun.com",
        }
        for (addr, mx), host in cases.items():
            self.assertEqual(ec.diagnose_email(addr, mx_lookup_fn=lambda _, mx=mx: list(mx))["imap_host"], host)
        res = run_cli(["search", "--all", "--list-attachments", "--save-manifest", "x.json"])
        self.assertEqual(res.returncode, 2)

    def test_17_gbk_console_does_not_crash(self):
        """中文 Windows 管道输出是 GBK 时，打印 emoji 不能让脚本崩掉。"""
        env = {k: v for k, v in os.environ.items() if k not in ("PYTHONUTF8",)}
        env["PYTHONIOENCODING"] = "gbk"
        env["PYTHONUTF8"] = "0"
        res = subprocess.run(
            [sys.executable, SCRIPT_PATH, "diagnose", "a@outlook.com"],
            capture_output=True, env=env,
        )
        self.assertEqual(res.returncode, 0, res.stderr.decode("gbk", "replace"))
        with tempfile.TemporaryDirectory() as tmp:
            res2 = subprocess.run(
                [sys.executable, SCRIPT_PATH, "config", "--config", os.path.join(tmp, "c.json"), "add",
                 "--name", "q", "--email", "q@qq.com", "--password-stdin"],
                input=b"x\n", capture_output=True, env=env,
            )
            self.assertEqual(res2.returncode, 0, res2.stderr.decode("gbk", "replace"))

    def test_23_mx_doh_fallback_and_gui_flag(self):
        """nslookup 失败时自动回退到 DoH 查 MX；--gui 参数存在且调用图形框读密码。"""
        fake_doh = json.dumps({
            "Status": 0,
            "Answer": [
                {"type": 15, "data": "10 mx2.qiye.aliyun.com."},
                {"type": 15, "data": "5 mx1.qiye.aliyun.com."},
            ],
        }).encode("utf-8")

        class FakeResp:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self):
                return fake_doh

        orig_which = ec.shutil.which
        orig_urlopen = ec.urllib.request.urlopen
        ec.shutil.which = lambda _: None
        ec.urllib.request.urlopen = lambda req, timeout=5: FakeResp()
        try:
            mx = ec.lookup_mx("example-corp.com")
            self.assertEqual(mx, ["mx1.qiye.aliyun.com", "mx2.qiye.aliyun.com"])
            diag = ec.diagnose_email("user@example-corp.com")
            self.assertEqual(diag["imap_host"], "imap.qiye.aliyun.com")
            self.assertEqual(diag["route"], "auth_code")
        finally:
            ec.shutil.which = orig_which
            ec.urllib.request.urlopen = orig_urlopen

        args = ec.build_parser().parse_args([
            "config", "add", "--name", "gui测试", "--email", "a@qq.com", "--gui",
        ])
        self.assertTrue(args.gui)
        orig_gui = ec.read_password_gui
        ec.read_password_gui = lambda _: "gui-secret-code"
        try:
            self.assertEqual(ec.read_password(args), "gui-secret-code")
        finally:
            ec.read_password_gui = orig_gui

    def test_24_gui_falls_back_to_winforms_without_tkinter(self):
        """精简版 Python 没有 tkinter 时，Windows 自动改用 WinForms 原生密码框。"""
        args = ec.build_parser().parse_args([
            "config", "add", "--name", "阿里测试", "--email", "u@company.com", "--gui",
        ])
        orig_winforms = ec._read_password_winforms
        orig_tk = sys.modules.get("tkinter")
        sys.modules["tkinter"] = None  # 让 import tkinter 触发 ModuleNotFoundError
        called = []

        def fake_winforms(prompt_text):
            called.append(prompt_text)
            return "winforms-secret"

        ec._read_password_winforms = fake_winforms
        try:
            if os.name == "nt":
                self.assertEqual(ec.read_password_gui(args), "winforms-secret")
                self.assertEqual(len(called), 1)
                self.assertIn("u@company.com", called[0])
        finally:
            ec._read_password_winforms = orig_winforms
            if orig_tk is None:
                sys.modules.pop("tkinter", None)
            else:
                sys.modules["tkinter"] = orig_tk

    def test_25_compact_headers_and_socket_timeout(self):
        """大邮箱优化：只拉 4 个核心头字段（HEADER.FIELDS），且 IMAP4_SSL 收到 60 秒超时。"""
        m1 = build_mail("紧凑头测试", "A", "a@x.com", body_plain="正文", msgid="h1@x")
        srv = FakeImapServer({"INBOX": {"msgs": [{"uid": 1, "raw": m1}]}})
        timeouts = []
        with tempfile.TemporaryDirectory() as tmp:
            cfg = make_cfg(tmp, port=srv.port)
            with patch_imap_ssl(srv.port, recorded_timeouts=timeouts):
                args = ec.build_parser().parse_args(["search", "--config", cfg, "--all", "--list-attachments"])
                with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                    ec.cmd_search(args)
            self.assertIn(60, timeouts)
            fetch_cmds = [c for c in srv.commands_log if "FETCH" in c and "HEADER.FIELDS" in c]
            self.assertTrue(len(fetch_cmds) >= 1)
        srv.close()

    def test_26_date_chunking_splits_large_range(self):
        """超过 --chunk-days 的日期范围自动按片分段检索并合并结果。"""
        base_ts = int(time.mktime(time.strptime("2026-03-15 12:00:00", "%Y-%m-%d %H:%M:%S")))
        msgs = [
            {"uid": 1, "raw": build_mail("1月信", "A", "a@x.com", ts=base_ts - 60 * 86400, msgid="jan@x")},
            {"uid": 2, "raw": build_mail("2月信", "B", "b@x.com", ts=base_ts - 30 * 86400, msgid="feb@x")},
            {"uid": 3, "raw": build_mail("3月信", "C", "c@x.com", ts=base_ts, msgid="mar@x")},
        ]
        srv = FakeImapServer({"INBOX": {"msgs": msgs}})
        with tempfile.TemporaryDirectory() as tmp:
            cfg = make_cfg(tmp, port=srv.port)
            manifest = os.path.join(tmp, "m.json")
            with patch_imap_ssl(srv.port):
                args = ec.build_parser().parse_args([
                    "search", "--config", cfg,
                    "--since", "2026-01-01", "--before", "2026-04-01",
                    "--chunk-days", "30", "--limit", "0", "--save-manifest", manifest,
                ])
                with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                    ec.cmd_search(args)
            search_cmds = [c for c in srv.commands_log if "SEARCH " in c and "SINCE" in c]
            self.assertGreaterEqual(len(search_cmds), 3)
            with open(manifest, encoding="utf-8") as f:
                data = json.load(f)
            self.assertEqual({r["uid"] for r in data["results"]}, {"1", "2", "3"})
        srv.close()

    def test_27_consecutive_failure_circuit_breaker(self):
        """连续多批失败时自动熔断止损，退出码 3 且其余 UID 记入 failed。"""
        msgs = [{"uid": i, "raw": build_mail("信 %d" % i, "A", "a@x.com")} for i in range(1, 16)]
        srv = FakeImapServer({"INBOX": {"msgs": msgs}}, always_drop_header_fetch=True)
        orig_delay = ec.ReadonlySearchClient.RETRY_DELAY
        ec.ReadonlySearchClient.RETRY_DELAY = 0
        try:
            with tempfile.TemporaryDirectory() as tmp:
                cfg = make_cfg(tmp, port=srv.port)
                manifest = os.path.join(tmp, "m.json")
                err = io.StringIO()
                with patch_imap_ssl(srv.port):
                    args = ec.build_parser().parse_args([
                        "search", "--config", cfg, "--all", "--batch-size", "1",
                        "--limit", "0", "--scan-limit", "0", "--save-manifest", manifest,
                    ])
                    with contextlib.redirect_stderr(err), self.assertRaises(SystemExit) as cm:
                        ec.cmd_search(args)
                self.assertEqual(cm.exception.code, 3)
                self.assertIn("限频", err.getvalue())
                with open(manifest, encoding="utf-8") as f:
                    data = json.load(f)
                self.assertEqual(len(data["failed"]), 15)
                login_count = sum(1 for c in srv.commands_log if "LOGIN" in c)
                # 5 批 × 2 次重连 = 10 次左右，远低于 15 批 × 2 = 30 次
                self.assertLess(login_count, 20)
        finally:
            ec.ReadonlySearchClient.RETRY_DELAY = orig_delay
            srv.close()

    def test_28_list_health_check_and_abc_recommendation(self):
        """列清单自动输出体检报告与 A/B/C 档推荐。"""
        big_results = []
        for i in range(320):
            atts = []
            if i < 15:
                atts = [{"filename": "PI_%d.pdf" % i, "kind": "attachment", "bytes": 1000}]
            elif i < 25:
                atts = [{"filename": "SPA-100 Datasheet.pdf", "kind": "attachment", "bytes": 50000}]
            elif i < 80:
                atts = [{"filename": "banner.jpg", "kind": "attachment", "bytes": 5000}]
            big_results.append({
                "folder": "INBOX", "sender": "no-reply@notify.com" if i < 30 else "sales@x.com",
                "subject": "DHL一次性验证码" if i < 30 else "Re: Inquiry", "attachments": atts,
            })
        h_a = ec.analyze_list_health(big_results)
        self.assertEqual(h_a["recommended_tier"], "A")
        self.assertEqual(h_a["suspected_transaction_docs"], 15)
        self.assertEqual(h_a["likely_useful_docs"], 10)
        md_lines = "\n".join(ec.format_health_check_lines(h_a))
        self.assertIn("👉 [推荐] **A 档", md_lines)

        h_c = ec.analyze_list_health([
            {"folder": "已发送", "sender": "sales@x.com", "subject": "Catalog",
             "attachments": [{"filename": "Catalog.pdf", "kind": "attachment", "bytes": 20000}]}
        ])
        self.assertEqual(h_c["recommended_tier"], "C")

    def test_29_attachment_filters_and_bodystructure_preskip(self):
        """--only-docs / --skip-transaction-docs 精准拦单据、不误杀型号，且附件模式下预跳过不发 BODY.PEEK[]。"""
        # 边界正则检查：绝不误杀常见技术文档词
        for keep_name in [
            "SPA-18-40-50.pdf", "Power Sensor Datasheet.pdf",
            "Cable Assembly Test Report.pdf", "API Guide.pdf", "6517B vs STB6690H.xlsx",
        ]:
            self.assertIsNone(ec.classify_attachment_skip(keep_name, "attachment",
                                                          allowed_exts=ec.DOC_EXTS, skip_transaction_docs=True), keep_name)
        for drop_name in [
            "2026-12-01 CUSTOMER PAYMENT TO COMPANY SPI20261130.pdf",
            "PO_26-27_013.pdf", "SPI20260930 (1).pdf", "Quotation_2026.xlsx",
            "代理报关委托书.pdf", "报价单.xlsx",
        ]:
            self.assertEqual(ec.classify_attachment_skip(drop_name, "attachment",
                                                           allowed_exts=ec.DOC_EXTS, skip_transaction_docs=True),
                             "transaction_doc", drop_name)

        m_tech = build_mail("技术资料", "A", "a@x.com", body_plain="看附件",
                            attachments=[{"filename": "SPA-18-40-50 Datasheet.pdf", "data": b"%PDF-tech"}])
        m_po = build_mail("订单", "B", "b@x.com", body_plain="PO",
                          attachments=[{"filename": "PO_26-27_013.pdf", "data": b"%PDF-po"}])
        m_img = build_mail("纯图片", "C", "c@x.com", body_plain="img",
                           attachments=[{"filename": "photo.jpg", "data": b"JPGDATA", "subtype": "jpeg"}])
        m_plain = build_mail("纯文本", "D", "d@x.com", body_plain="hello only text")

        srv = FakeImapServer({
            "INBOX": {"msgs": [
                {"uid": 1, "raw": m_tech},
                {"uid": 2, "raw": m_po},
                {"uid": 3, "raw": m_img},
                {"uid": 4, "raw": m_plain},
            ]}
        })
        with tempfile.TemporaryDirectory() as tmp:
            cfg = make_cfg(tmp, port=srv.port)
            atts_dir = os.path.join(tmp, "附件")
            manifest = os.path.join(tmp, "m.json")
            list_md = os.path.join(tmp, "清单.md")
            with patch_imap_ssl(srv.port):
                args = ec.build_parser().parse_args([
                    "search", "--config", cfg, "--all", "--limit", "0",
                    "--has-attachment", "--only-docs", "--skip-transaction-docs",
                    "--save-attachments", atts_dir, "--save-manifest", manifest, "--save-list", list_md,
                ])
                with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                    ec.cmd_search(args)
            # BODYSTRUCTURE 预过滤生效：只下载了 uid 1 的整封信，2/3/4 都没下载全文！
            self.assertEqual([u for _, u in srv.fetch_full_calls], ["1"])
            self.assertEqual(os.listdir(atts_dir), ["SPA-18-40-50 Datasheet.pdf"])
            with open(manifest, encoding="utf-8") as f:
                data = json.load(f)
            by_uid = {r["uid"]: r for r in data["results"]}
            self.assertNotIn("4", by_uid)
            self.assertEqual(by_uid["2"]["attachments"][0]["skipped"], "transaction_doc")
            self.assertEqual(by_uid["3"]["attachments"][0]["skipped"], "non_doc_ext")
            with open(list_md, encoding="utf-8") as f:
                md = f.read()
            self.assertIn("PO_26-27_013.pdf [已跳过:transaction_doc]", md)
        srv.close()

    def test_30_import_local_apple_mail_bundle_and_filters(self):
        """import-local 支持 Apple Mail .mbox 文件夹包、自动忽略 __MACOSX/._*，并支持过滤参数。"""
        with tempfile.TemporaryDirectory() as tmp:
            src = os.path.join(tmp, "mac_export")
            bundle = os.path.join(src, "已发送.mbox")
            os.makedirs(bundle, exist_ok=True)
            mb = mailbox.mbox(os.path.join(bundle, "mbox"))
            mb.add(build_mail("产品手册", "A", "a@x.com", body_plain="看附件",
                              attachments=[
                                  {"filename": "User Manual.pdf", "data": b"%PDF-manual"},
                                  {"filename": "SPI20261201.pdf", "data": b"%PDF-spi"},
                                  {"filename": "logo.png", "data": b"PNGDATA", "subtype": "png"},
                              ], msgid="apple1@x"))
            mb.flush()
            mb.close()
            # 模拟 macOS 压缩包垃圾目录与 ._ 文件
            os.makedirs(os.path.join(src, "__MACOSX", "已发送.mbox"), exist_ok=True)
            with open(os.path.join(src, "__MACOSX", "bad.eml"), "wb") as f:
                f.write(b"corrupt")
            with open(os.path.join(src, "._ghost.eml"), "wb") as f:
                f.write(b"appledouble")

            atts_dir = os.path.join(tmp, "附件")
            manifest = os.path.join(tmp, "m.json")
            res = run_cli([
                "import-local", "--input", src, "--account", "苹果导出",
                "--only-docs", "--skip-transaction-docs",
                "--save-attachments", atts_dir, "--save-manifest", manifest,
            ])
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertEqual(os.listdir(atts_dir), ["User Manual.pdf"])
            with open(manifest, encoding="utf-8") as f:
                data = json.load(f)
            self.assertEqual(data["count"], 1)
            self.assertEqual(data["failed"], [])

    def test_31_import_local_zip_eml(self):
        """import-local 支持直接读取网易网页端导出的含 .eml 的 .zip 包（并忽略非邮件 zip 与垃圾条目）。"""
        import zipfile
        with tempfile.TemporaryDirectory() as tmp:
            src = os.path.join(tmp, "exports")
            os.makedirs(src, exist_ok=True)
            with zipfile.ZipFile(os.path.join(src, "messages_package.zip"), "w") as zf:
                zf.writestr("m1.eml", build_mail("手册", "A", "a@x.com", body_plain="看附件",
                                                 attachments=[{"filename": "Manual.pdf", "data": b"%PDF-m1"}], msgid="z1@x"))
                zf.writestr("sub/m2.eml", build_mail("订单", "B", "b@x.com", body_plain="PO",
                                                     attachments=[{"filename": "PO_100.pdf", "data": b"%PDF-po"}], msgid="z2@x"))
                zf.writestr("__MACOSX/._m1.eml", b"junk")
            with zipfile.ZipFile(os.path.join(src, "other.zip"), "w") as zf:
                zf.writestr("readme.txt", "not an email")

            atts_dir = os.path.join(tmp, "附件")
            manifest = os.path.join(tmp, "m.json")
            res = run_cli([
                "import-local", "--input", src, "--account", "网页导出zip",
                "--only-docs", "--skip-transaction-docs",
                "--save-attachments", atts_dir, "--save-manifest", manifest,
            ])
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertEqual(os.listdir(atts_dir), ["Manual.pdf"])
            with open(manifest, encoding="utf-8") as f:
                data = json.load(f)
            self.assertEqual(data["count"], 2)
            self.assertEqual(data["failed"], [])

    def test_32_content_fingerprint_and_context_filter_block_arbitrary_filenames(self):
        """无视千奇百怪的文件名：内存内容指纹拦截报关单/发票，且不误杀产品规格表；同时支持邮件主题/发件人上下文拦截。"""
        import zipfile

        def make_xlsx(cells: list[str]) -> bytes:
            buf = io.BytesIO()
            with zipfile.ZipFile(buf, "w") as zf:
                shared = "".join(f"<si><t>{c}</t></si>" for c in cells)
                zf.writestr(
                    "xl/sharedStrings.xml",
                    f'<?xml version="1.0" encoding="UTF-8"?><sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">{shared}</sst>',
                )
                zf.writestr(
                    "xl/worksheets/sheet1.xml",
                    '<?xml version="1.0" encoding="UTF-8"?><worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData/></worksheet>',
                )
            return buf.getvalue()

        customs_xlsx = make_xlsx([
            "中华人民共和国海关出口货物报关单",
            "境内发货人",
            "境外收货人",
            "合同协议号",
            "RFX-2022-V17",
            "单价/总价/币制",
            "12.800",
        ])
        specs_xlsx = make_xlsx([
            "产品规格参数表",
            "洗衣凝珠",
            "单颗克重 15g",
            "包装方式 塑料桶",
        ])

        with tempfile.TemporaryDirectory() as tmp:
            src = os.path.join(tmp, "emls")
            os.makedirs(src, exist_ok=True)
            # 1. 文件名和邮件主题都完全看不出是报关单，全靠内容指纹拦截
            m1 = build_mail(
                "RFX-2022-V17 资料", "业务员", "sales@example.com", body_plain="见附件",
                attachments=[
                    {"filename": "RFX-2022-V17.xlsx", "data": customs_xlsx},
                    {"filename": "产品参数2026.xlsx", "data": specs_xlsx},
                ],
                msgid="fp1@x",
            )
            # 2. 邮件主题明确是清关资料，附件名是纯数字，靠上下文拦截；但同行技术手册不被误杀
            m2 = build_mail(
                "LA 清关资料请查收", "货代", "shipping@forwarder.com", body_plain="请核对",
                attachments=[
                    {"filename": "20261210.pdf", "data": b"%PDF-1.4 scanned"},
                    {"filename": "Product_Manual.pdf", "data": b"%PDF-1.4 manual"},
                ],
                msgid="fp2@x",
            )
            with open(os.path.join(src, "m1.eml"), "wb") as f:
                f.write(m1)
            with open(os.path.join(src, "m2.eml"), "wb") as f:
                f.write(m2)

            atts_dir = os.path.join(tmp, "附件")
            manifest = os.path.join(tmp, "m.json")
            res = run_cli([
                "import-local", "--input", src, "--account", "指纹测试",
                "--only-docs", "--skip-transaction-docs",
                "--save-attachments", atts_dir, "--save-manifest", manifest,
            ])
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertEqual(sorted(os.listdir(atts_dir)), ["Product_Manual.pdf", "产品参数2026.xlsx"])
            with open(manifest, encoding="utf-8") as f:
                data = json.load(f)
            skipped = {
                a["filename"]: a["skipped"]
                for r in data["results"]
                for a in r["attachments"]
                if a.get("skipped")
            }
            self.assertEqual(skipped.get("RFX-2022-V17.xlsx"), "content_transaction_doc")
            self.assertEqual(skipped.get("20261210.pdf"), "transaction_context")


if __name__ == "__main__":
    unittest.main()
