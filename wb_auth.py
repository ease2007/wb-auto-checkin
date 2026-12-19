#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""读取并解密本机 WorkBuddy 登录态（Windows）。

只读取当前用户自己的 WorkBuddy 登录文件，不修改它、不联网、不打印 token。
凭据格式与解密方式参考 88lin/workbuddy-auto-signin（MIT）的公开实现：
WorkBuddy 5.6+ 的 accessToken/refreshToken 可能是 ``$wbEncrypted`` 信封，
密钥由客户端自带的 Electron 运行时提供，这里通过 ``ELECTRON_RUN_AS_NODE=1``
启动 WorkBuddy 自己的可执行文件，在内存管道中完成解密。
"""

from __future__ import annotations

import base64
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

DEFAULT_ENDPOINT = "https://copilot.tencent.com"
DEFAULT_DOMAIN = "www.workbuddy.cn"

AUTH_HELPER_JS = r"""
'use strict';
const crypto = require('crypto');
const inputLimit = 65536;
const failure = reason => { throw { reason }; };
const object = x => x !== null && typeof x === 'object' && !Array.isArray(x);

function base64(value, length) {
  if (typeof value !== 'string' || value.length > inputLimit) failure('INVALID_FORMAT');
  const bytes = Buffer.from(value, 'base64');
  if (bytes.toString('base64') !== value || (length !== undefined && bytes.length !== length))
    failure('INVALID_FORMAT');
  return bytes;
}
function utf8(bytes) {
  const text = bytes.toString('utf8');
  if (!Buffer.from(text, 'utf8').equals(bytes)) failure('INVALID_FORMAT');
  return text;
}
function decode(value) {
  if (!object(value) || Object.keys(value).sort().join(',') !== '$wbEncrypted,envelope' || value.$wbEncrypted !== 1)
    failure('UNSUPPORTED_ENVELOPE');
  let envelope;
  try { envelope = JSON.parse(utf8(base64(value.envelope))); }
  catch (e) { failure(e.reason || 'INVALID_FORMAT'); }
  if (!object(envelope) || !Number.isInteger(envelope.suite)) failure('INVALID_FORMAT');
  if (envelope.suite !== 1) failure('UNSUPPORTED_ENVELOPE');
  if (Object.keys(envelope).sort().join(',') !== 'authTag,ciphertext,keyId,nonce,suite' ||
      typeof envelope.keyId !== 'string' || !/^[0-9a-f]{16}$/.test(envelope.keyId)) failure('INVALID_FORMAT');
  return { keyId: envelope.keyId, nonce: base64(envelope.nonce, 12),
    tag: base64(envelope.authTag, 16), ciphertext: base64(envelope.ciphertext) };
}
function nativeStorage() {
  try {
    const storage = process._linkedBinding('electron_browser_workbuddy_storage');
    if (typeof storage.loggerGet !== 'function') failure('RUNTIME_UNAVAILABLE');
    return storage;
  } catch (_) { failure('RUNTIME_UNAVAILABLE'); }
}
function decrypt(envelope) {
  let payload;
  try { payload = JSON.parse(nativeStorage().loggerGet()); }
  catch (_) { failure('RUNTIME_UNAVAILABLE'); }
  let key;
  let plaintext;
  try {
    if (!object(payload) || payload.version !== 1) failure('RUNTIME_UNAVAILABLE');
    let secret;
    try { secret = base64(payload.atRestSecretKey, 32); }
    catch (_) { failure('RUNTIME_UNAVAILABLE'); }
    const empty = secret.every(b => b === 0);
    secret.fill(0);
    if (empty) failure('RUNTIME_UNAVAILABLE');
    key = crypto.createHash('sha256').update(payload.atRestSecretKey, 'utf8').digest();
    payload = null;
    if (crypto.createHash('sha256').update(key).digest('hex').slice(0, 16) !== envelope.keyId)
      failure('KEY_MISMATCH');
    const lp = s => {
      const bytes = Buffer.from(s, 'utf8');
      const length = Buffer.alloc(4);
      length.writeUInt32BE(bytes.length);
      return Buffer.concat([length, bytes]);
    };
    const aad = Buffer.concat([Buffer.from('WB-AAD\0', 'ascii'), Buffer.from([1]),
      lp('WBEV1'), lp('sym-v1'), Buffer.from([0, 0, 0, 1]), lp(envelope.keyId), Buffer.from([2, 0, 0])]);
    try {
      const cipher = crypto.createDecipheriv('aes-256-gcm', key, envelope.nonce, { authTagLength: 16 });
      cipher.setAAD(aad);
      cipher.setAuthTag(envelope.tag);
      plaintext = Buffer.concat([cipher.update(envelope.ciphertext), cipher.final()]);
    } catch (_) { failure('DECRYPT_FAILED'); }
    const token = utf8(plaintext);
    if (!token.length || token.length > 32768 || !/^[A-Za-z0-9._~+\/-]+=*$/.test(token))
      failure('INVALID_FORMAT');
    return token;
  } finally {
    if (key) key.fill(0);
    if (plaintext) plaintext.fill(0);
  }
}

let chunks = [], size = 0;
function reply(value) {
  process.stdout.write(JSON.stringify({ version: 1, ...value }), () => process.exit(value.ok ? 0 : 1));
}
process.stdin.on('data', chunk => {
  size += chunk.length;
  if (size > inputLimit) reply({ ok: false, reason: 'INVALID_FORMAT' });
  else chunks.push(chunk);
});
process.stdin.on('error', () => reply({ ok: false, reason: 'HELPER_PROTOCOL' }));
process.stdin.on('end', () => {
  try {
    const request = JSON.parse(utf8(Buffer.concat(chunks)));
    chunks = [];
    if (!object(request) || request.version !== 1) failure('HELPER_PROTOCOL');
    if (request.operation === 'decrypt') reply({ ok: true, token: decrypt(decode(request.value)) });
    else failure('HELPER_PROTOCOL');
  } catch (e) {
    const reasons = ['INVALID_FORMAT', 'UNSUPPORTED_ENVELOPE', 'RUNTIME_UNAVAILABLE',
      'KEY_MISMATCH', 'DECRYPT_FAILED', 'HELPER_PROTOCOL'];
    reply({ ok: false, reason: reasons.includes(e.reason) ? e.reason : 'HELPER_PROTOCOL' });
  }
});
"""


class AuthError(RuntimeError):
    """固定错误码，不包含任何 token。"""

    def __init__(self, reason: str, detail: str = ""):
        self.reason = reason
        self.detail = detail
        super().__init__(f"{reason}: {detail}" if detail else reason)


def _candidates_for_auth() -> list[str]:
    home = Path.home()
    local = Path(os.environ.get("LOCALAPPDATA") or home / "AppData" / "Local")
    xdg = Path(os.environ.get("XDG_DATA_HOME") or home / ".local" / "share")
    base = Path("CodeBuddyExtension") / "Data" / "Public" / "auth"
    return [
        str(home / ".workbuddy" / "auth" / "workbuddy-desktop.info"),
        str(local / base / "workbuddy-desktop.info"),
        str(home / ".workbuddy" / "auth" / "workbuddy-desktop-ai.info"),
        str(local / base / "workbuddy-desktop-ai.info"),
        str(local / base / "Tencent-Cloud.coding-copilot.info"),
        str(xdg / base / "Tencent-Cloud.coding-copilot.info"),
        str(home / "Library" / "Application Support" / base / "workbuddy-desktop.info"),
    ]


def find_auth_file() -> tuple[Path | None, list[str]]:
    override = os.environ.get("WORKBUDDY_AUTH_FILE", "").strip()
    if override:
        p = Path(override).expanduser()
        return (p if p.exists() else None), [str(p)]
    candidates = _candidates_for_auth()
    for c in candidates:
        if Path(c).exists():
            return Path(c), candidates
    return None, candidates


def _runtime_from_activation(root: Path) -> Path | None:
    record = root / "activation.record"
    if not record.exists():
        return None
    try:
        lines = [x.strip() for x in record.read_text(encoding="utf-8", errors="replace").splitlines()]
    except OSError:
        return None
    for line in lines:
        if re.fullmatch(r"\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.-]+)?", line):
            candidate = root / "versions" / line / "WorkBuddy-app.exe"
            if candidate.exists():
                return candidate
    return None


def find_runtime() -> Path:
    override = os.environ.get("WORKBUDDY_EXE", "").strip()
    if override:
        p = Path(override).expanduser()
        if not p.exists():
            raise AuthError("INVALID_RUNTIME_PATH", str(p))
        if p.is_dir():
            p = p / "WorkBuddy-app.exe"
        if not p.exists():
            raise AuthError("INVALID_RUNTIME_PATH", str(p))
        return p

    roots = [
        Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "WorkBuddy",
        Path(os.environ.get("LOCALAPPDATA", str(Path.home() / "AppData" / "Local"))) / "Programs" / "WorkBuddy",
    ]
    for root in roots:
        candidate = _runtime_from_activation(root)
        if candidate:
            return candidate
        versions = root / "versions"
        if versions.is_dir():
            found = sorted(versions.glob("*/WorkBuddy-app.exe"),
                           key=lambda p: p.parent.name, reverse=True)
            if found:
                return found[0]
    raise AuthError(
        "RUNTIME_NOT_FOUND",
        "找不到 WorkBuddy 的 Electron 可执行文件；可用环境变量 WORKBUDDY_EXE 指向 "
        r"C:\Program Files\WorkBuddy\versions\<版本>\WorkBuddy-app.exe",
    )


def _parse_helper_reply(raw: bytes) -> dict:
    text = raw.decode("utf-8", "replace")
    for line in reversed(text.splitlines()):
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            reply = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(reply, dict) and reply.get("version") == 1:
            return reply
    raise AuthError("HELPER_PROTOCOL", "客户端凭据助手没有返回可解析的 JSON")


def decrypt_value(value, runtime: Path | None = None) -> str:
    if isinstance(value, str) and value:
        return value
    if not isinstance(value, dict):
        raise AuthError("INVALID_FORMAT", "凭据字段既不是字符串也不是加密信封")
    if value.get("$wbEncrypted") != 1 or "envelope" not in value:
        raise AuthError("UNSUPPORTED_ENVELOPE", "未知的凭据信封格式")
    runtime = runtime or find_runtime()
    env = os.environ.copy()
    env["ELECTRON_RUN_AS_NODE"] = "1"
    request = json.dumps({"version": 1, "operation": "decrypt", "value": value},
                         ensure_ascii=False).encode("utf-8")
    last_error: Exception | None = None
    for attempt in range(2):
        try:
            proc = subprocess.run(
                [str(runtime), "-e", AUTH_HELPER_JS],
                input=request, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                timeout=90, env=env, check=False,
            )
        except subprocess.TimeoutExpired:
            last_error = AuthError("HELPER_TIMEOUT", "WorkBuddy 运行时解密超时")
            continue
        except OSError as exc:
            raise AuthError("RUNTIME_UNAVAILABLE", str(exc)) from exc
        reply = _parse_helper_reply(proc.stdout or b"")
        if reply.get("ok") is not True:
            reason = reply.get("reason") or "HELPER_PROTOCOL"
            raise AuthError(str(reason), "客户端凭据助手拒绝解密")
        token = reply.get("token")
        if not isinstance(token, str) or not token:
            raise AuthError("HELPER_PROTOCOL", "凭据助手返回空 token")
        return token
    assert last_error is not None
    raise last_error


def jwt_claims(token: str) -> dict:
    try:
        segment = token.split(".")[1]
        segment += "=" * (-len(segment) % 4)
        data = json.loads(base64.urlsafe_b64decode(segment.encode("ascii")))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def load_state(auth_file: Path | None = None, runtime: Path | None = None) -> dict:
    """读取本机登录态，返回可直接用于云端的明文状态（不落盘）。"""
    if auth_file is None:
        auth_file, looked = find_auth_file()
        if auth_file is None:
            raise AuthError("NO_AUTH", "找不到登录凭据；检查过：" + ", ".join(looked))
    try:
        data = json.loads(Path(auth_file).read_text(encoding="utf-8"))
    except OSError as exc:
        raise AuthError("NO_AUTH", f"无法读取 {auth_file}: {exc}") from exc
    except json.JSONDecodeError as exc:
        raise AuthError("INVALID_FORMAT", f"{auth_file} 不是合法 JSON") from exc
    auth = data.get("auth") if isinstance(data, dict) else None
    account = data.get("account") if isinstance(data, dict) else None
    if not isinstance(auth, dict) or not isinstance(account, dict):
        raise AuthError("NO_SESSION", "凭据文件缺少 auth/account")
    at_raw = auth.get("accessToken")
    rt_raw = auth.get("refreshToken")
    if not at_raw:
        raise AuthError("NO_SESSION", "凭据文件缺少 accessToken")
    runtime = runtime or find_runtime()
    at = decrypt_value(at_raw, runtime)
    rt = decrypt_value(rt_raw, runtime) if rt_raw else ""
    at_claims = jwt_claims(at)
    rt_claims = jwt_claims(rt) if rt else {}
    uid = account.get("uid") or at_claims.get("sub") or ""
    if not uid:
        raise AuthError("NO_SESSION", "无法确定账号 uid")
    return {
        "v": 1,
        "uid": str(uid),
        "at": at,
        "rt": rt,
        "at_exp": int(at_claims.get("exp") or 0),
        "rt_exp": int(rt_claims.get("exp") or 0),
        "endpoint": (auth.get("endpoint") or DEFAULT_ENDPOINT).rstrip("/"),
        "domain": auth.get("domain") or DEFAULT_DOMAIN,
        "updated_at": int(time.time()),
    }


def refresh_state(state: dict) -> dict:
    """用 refreshToken 换新的 accessToken/refreshToken；仅在明确需要时调用。"""
    import urllib.error
    import urllib.request

    if not state.get("rt"):
        raise AuthError("NO_REFRESH_TOKEN", "状态里没有 refreshToken")
    url = state.get("endpoint", DEFAULT_ENDPOINT).rstrip("/") + "/v2/plugin/auth/token/refresh"
    headers = {
        "Content-Type": "application/json",
        "X-Refresh-Token": state["rt"],
        "X-Auth-Refresh-Source": "plugin",
        "X-Domain": state.get("domain", DEFAULT_DOMAIN),
        "User-Agent": "WorkBuddy/5.13.1",
    }
    req = urllib.request.Request(url, data=b"{}", headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=25) as resp:
            raw = resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", "replace")
        raise AuthError("REFRESH_FAILED", f"HTTP {exc.code}: {raw[:200]}") from exc
    except Exception as exc:
        raise AuthError("NETWORK", str(exc)) from exc
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise AuthError("REFRESH_FAILED", "刷新接口返回非 JSON") from exc
    inner = data.get("data") or {}
    at = inner.get("accessToken")
    if data.get("code") != 0 or not at:
        raise AuthError("REFRESH_FAILED", f"code={data.get('code')} msg={data.get('msg')}")
    new_state = dict(state)
    new_state["at"] = at
    if inner.get("refreshToken"):
        new_state["rt"] = inner["refreshToken"]
    at_claims = jwt_claims(new_state["at"])
    rt_claims = jwt_claims(new_state["rt"]) if new_state.get("rt") else {}
    new_state["at_exp"] = int(at_claims.get("exp") or 0)
    new_state["rt_exp"] = int(rt_claims.get("exp") or 0)
    new_state["updated_at"] = int(time.time())
    return new_state


def token_days_left(exp: int) -> float:
    return round((exp - time.time()) / 86400, 1) if exp else -1.0


if __name__ == "__main__":
    try:
        state = load_state()
    except AuthError as exc:
        print(json.dumps({"ok": False, "error": exc.reason, "detail": exc.detail}, ensure_ascii=False))
        sys.exit(1)
    print(json.dumps({
        "ok": True,
        "uid_prefix": state["uid"][:8],
        "access_token_expires_in_days": token_days_left(state["at_exp"]),
        "refresh_token_expires_in_days": token_days_left(state["rt_exp"]),
        "endpoint": state["endpoint"],
        "domain": state["domain"],
        "credential_file": str(find_auth_file()[0]),
        "runtime": str(find_runtime()),
    }, ensure_ascii=False))
