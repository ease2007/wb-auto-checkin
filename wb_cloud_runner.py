#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""WorkBuddy 云端沙箱执行器（签到 / 宠物旅行）。

由本地 wb_cloud.py 上传到 WorkBuddy 资料库，再由云上定时任务的提示词下载并运行。
只使用 Python 标准库；不依赖桌面客户端、不依赖 crontab/systemd。

安全：状态文件中的 token 只用于调用 WorkBuddy 官方接口，不打印、不写入日志。
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

DEFAULT_ENDPOINT = "https://copilot.tencent.com"
DEFAULT_DOMAIN = "www.workbuddy.cn"
STATE_PREFIX = "WBCS1:"
STATE_KEY = b"wb-cloud-state-v1"
REFRESH_BEFORE_SECONDS = 2 * 24 * 3600
HTTP_TIMEOUT = 30


class RunnerError(RuntimeError):
    pass


class AuthError(RunnerError):
    pass


def log(message: str) -> None:
    print(message, file=sys.stderr, flush=True)


def encode_state(state: dict) -> bytes:
    payload = json.dumps(state, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    key = STATE_KEY
    xored = bytes(b ^ key[i % len(key)] for i, b in enumerate(payload))
    return (STATE_PREFIX + base64.b64encode(xored).decode("ascii")).encode("ascii")


def decode_state(raw: bytes) -> dict:
    text = raw.decode("ascii", "replace").strip()
    if not text.startswith(STATE_PREFIX):
        raise RunnerError("状态文件格式不正确（缺少 WBCS1: 前缀）")
    try:
        data = base64.b64decode(text[len(STATE_PREFIX):], validate=True)
    except Exception as exc:
        raise RunnerError("状态文件 base64 解码失败") from exc
    key = STATE_KEY
    payload = bytes(b ^ key[i % len(key)] for i, b in enumerate(data))
    try:
        state = json.loads(payload.decode("utf-8"))
    except Exception as exc:
        raise RunnerError("状态文件 JSON 解析失败") from exc
    if not isinstance(state, dict) or not state.get("uid") or not state.get("at"):
        raise RunnerError("状态文件缺少 uid/at")
    return state


def jwt_claims(token: str) -> dict:
    try:
        segment = token.split(".")[1]
        segment += "=" * (-len(segment) % 4)
        data = json.loads(base64.urlsafe_b64decode(segment.encode("ascii")))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def refresh_state(state: dict) -> dict:
    url = state.get("endpoint", DEFAULT_ENDPOINT).rstrip("/") + "/v2/plugin/auth/token/refresh"
    headers = {
        "Content-Type": "application/json",
        "X-Refresh-Token": state.get("rt", ""),
        "X-Auth-Refresh-Source": "plugin",
        "X-Domain": state.get("domain", DEFAULT_DOMAIN),
        "User-Agent": "WorkBuddy/5.13.1",
    }
    req = urllib.request.Request(url, data=b"{}", headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as resp:
            raw = resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", "replace")
        raise AuthError(f"刷新令牌失败（HTTP {exc.code}）：{body[:200]}") from exc
    except Exception as exc:
        raise RunnerError(f"刷新令牌网络错误：{exc}") from exc
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise RunnerError("刷新令牌返回非 JSON") from exc
    inner = data.get("data") or {}
    at = inner.get("accessToken")
    if data.get("code") != 0 or not at:
        raise AuthError(f"刷新令牌失败：code={data.get('code')} msg={data.get('msg')}")
    new_state = dict(state)
    new_state["at"] = at
    if inner.get("refreshToken"):
        new_state["rt"] = inner["refreshToken"]
    new_state["at_exp"] = int(jwt_claims(new_state["at"]).get("exp") or 0)
    new_state["rt_exp"] = int(jwt_claims(new_state.get("rt", "")).get("exp") or 0)
    new_state["updated_at"] = int(time.time())
    return new_state


class Api:
    def __init__(self, state: dict):
        self.state = state
        self.endpoint = state.get("endpoint", DEFAULT_ENDPOINT).rstrip("/")

    def headers(self) -> dict:
        return {
            "Accept": "application/json",
            "Authorization": "Bearer " + self.state["at"],
            "Content-Type": "application/json",
            "X-User-Id": self.state["uid"],
            "X-Domain": self.state.get("domain", DEFAULT_DOMAIN),
            "User-Agent": "WorkBuddy",
        }

    def call(self, method: str, path: str, body=None, timeout: int = HTTP_TIMEOUT):
        url = path if path.startswith("http") else self.endpoint + path
        data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
        req = urllib.request.Request(url, data=data, headers=self.headers(), method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8", "replace")
                status = resp.status
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", "replace")
            status = exc.code
        try:
            parsed = json.loads(raw) if raw else {}
        except json.JSONDecodeError:
            parsed = {"_raw": raw[:500]}
        return status, parsed

    def ok(self, status: int, body: dict) -> bool:
        if not (200 <= status < 300):
            return False
        if isinstance(body, dict) and "code" in body:
            return body.get("code") in (0, "0")
        return True

    def ensure_auth(self, status: int, body: dict, step: str) -> None:
        if status in (401, 403):
            raise AuthError(f"{step}认证被拒（HTTP {status}）")
        if isinstance(body, dict) and "code" in body and body.get("code") not in (0, "0"):
            msg = str(body.get("msg") or "")
            if "token" in msg.lower() or "auth" in msg.lower() or "登录" in msg:
                raise AuthError(f"{step}认证失败：{msg[:120]}")


def _extract_data(body: dict) -> dict:
    if not isinstance(body, dict):
        return {}
    data = body.get("data")
    return data if isinstance(data, dict) else {}


def _signin_report(status_data: dict) -> str:
    today = status_data.get("today_credit") or status_data.get("daily_credit")
    streak = status_data.get("streak_days")
    total = status_data.get("total_credits")
    parts = []
    if today is not None:
        parts.append(f"今日 +{today}")
    if streak is not None:
        parts.append(f"连续 {streak} 天")
    if total is not None:
        parts.append(f"累计 {total} 积分")
    return "今日已签过（" + "，".join(parts) + "）" if parts else "今日已签过"


def action_signin(api: Api) -> dict:
    status, body = api.call("POST", "/v2/billing/meter/checkin-activity-status", {})
    api.ensure_auth(status, body, "查询签到状态")
    if not api.ok(status, body):
        return {"ok": False, "action": "signin", "result": "ERROR",
                "report": f"查询签到状态失败：HTTP {status} {str(body.get('msg') or '')[:120]}"}
    data = _extract_data(body)
    if data.get("active") is False:
        return {"ok": True, "action": "signin", "result": "INACTIVE", "report": "签到活动未开启"}
    if data.get("today_checked_in") is True:
        return {"ok": True, "action": "signin", "result": "ALREADY", "report": _signin_report(data)}
    claim_status, claim_body = api.call("POST", "/v2/billing/meter/daily-checkin", {})
    api.ensure_auth(claim_status, claim_body, "领取签到")
    code = claim_body.get("code") if isinstance(claim_body, dict) else None
    msg = str(claim_body.get("msg") or "") if isinstance(claim_body, dict) else ""
    if code in (10001, "10001") or "已签" in msg:
        s2, b2 = api.call("POST", "/v2/billing/meter/checkin-activity-status", {})
        d2 = _extract_data(b2) if api.ok(s2, b2) else {}
        return {"ok": True, "action": "signin", "result": "ALREADY", "report": _signin_report(d2)}
    if not api.ok(claim_status, claim_body):
        return {"ok": False, "action": "signin", "result": "ERROR",
                "report": f"签到失败：HTTP {claim_status} {msg[:120]}"}
    s2, b2 = api.call("POST", "/v2/billing/meter/checkin-activity-status", {})
    d2 = _extract_data(b2) if api.ok(s2, b2) else {}
    credit = _extract_data(claim_body).get("credit") or d2.get("today_credit") or d2.get("daily_credit")
    streak = d2.get("streak_days")
    total = d2.get("total_credits")
    tail = []
    if streak is not None:
        tail.append(f"连续 {streak} 天")
    if total is not None:
        tail.append(f"累计 {total} 积分")
    report = "签到成功"
    if credit is not None:
        report = f"成功领取 {credit} 积分"
    if tail:
        report += "（" + "，".join(tail) + "）"
    return {"ok": True, "action": "signin", "result": "CLAIMED", "report": report}


def _travel_state(api: Api) -> tuple[int, dict, dict]:
    status, body = api.call("GET", "/v2/activity/growth/buddy/travel/status")
    api.ensure_auth(status, body, "查询旅行状态")
    data = _extract_data(body)
    return status, body, data


def action_travel(api: Api) -> dict:
    # 先确认是否领养了 Buddy；没有 Buddy 时不要尝试派出。
    vstatus, vbody = api.call("GET", "/v2/activity/growth/buddy/visible")
    api.ensure_auth(vstatus, vbody, "查询 Buddy 状态")
    if api.ok(vstatus, vbody):
        vdata = _extract_data(vbody)
        if vdata.get("has_buddy") is False:
            return {"ok": True, "action": "travel", "result": "NO_BUDDY",
                    "report": "尚未领养 Buddy，跳过派宠物旅行"}
    status, body, data = _travel_state(api)
    if not api.ok(status, body):
        return {"ok": False, "action": "travel", "result": "ERROR",
                "report": f"查询旅行状态失败：HTTP {status} {str(body.get('msg') or '')[:120]}"}
    state = str(data.get("state") or "").lower()
    limit = bool(data.get("daily_limit_reached"))
    notes = []
    if state == "arrived":
        record_id = data.get("record_id")
        if record_id in (None, "", 0):
            return {"ok": False, "action": "travel", "result": "ERROR",
                    "report": "旅行已到达，但状态缺少 record_id，无法领奖"}
        cstatus, cbody = api.call("POST", "/v2/activity/growth/buddy/travel/claim",
                                  {"record_id": record_id})
        api.ensure_auth(cstatus, cbody, "领取旅行礼物")
        if not api.ok(cstatus, cbody):
            return {"ok": False, "action": "travel", "result": "ERROR",
                    "report": f"领取旅行礼物失败：HTTP {cstatus} {str(cbody.get('msg') or '')[:120]}"}
        reward = _extract_data(cbody).get("reward_credit")
        notes.append(f"领取旅行礼物 +{reward} 积分" if reward is not None else "领取旅行礼物成功")
        status, body, data = _travel_state(api)
        if not api.ok(status, body):
            return {"ok": True, "action": "travel", "result": "CLAIMED",
                    "report": "；".join(notes) + "（回读状态失败，下轮再检查）"}
        state = str(data.get("state") or "").lower()
        limit = bool(data.get("daily_limit_reached"))
    if state == "traveling":
        arrive_at = data.get("arrive_at") or 0
        server_now = data.get("server_now") or 0
        left = max(0, int(arrive_at) - int(server_now)) // 60
        notes.append(f"旅行中，约 {left} 分钟后到达" if left else "旅行中")
        return {"ok": True, "action": "travel", "result": "IN_TRIP", "report": "；".join(notes)}
    if state == "idle":
        if limit:
            notes.append("今日旅行名额已用完")
            return {"ok": True, "action": "travel", "result": "LIMIT_REACHED", "report": "；".join(notes)}
        cfg_status, cfg_body = api.call("GET", "/v2/activity/growth/buddy/travel/config")
        api.ensure_auth(cfg_status, cfg_body, "查询旅行目的地")
        locations = _extract_data(cfg_body).get("locations") or []
        if not locations:
            return {"ok": False, "action": "travel", "result": "ERROR",
                    "report": "旅行目的地列表为空"}
        loc = locations[0]
        dstatus, dbody = api.call("POST", "/v2/activity/growth/buddy/travel/depart",
                                  {"location_id": loc.get("id")})
        api.ensure_auth(dstatus, dbody, "派出旅行")
        if not api.ok(dstatus, dbody):
            msg = str(dbody.get("msg") or "")
            if "limit" in msg.lower() or dstatus == 429:
                return {"ok": True, "action": "travel", "result": "LIMIT_REACHED",
                        "report": "今日旅行名额已用完"}
            return {"ok": False, "action": "travel", "result": "ERROR",
                    "report": f"派出旅行失败：HTTP {dstatus} {msg[:120]}"}
        ddata = _extract_data(dbody)
        arrive_at = ddata.get("arrive_at") or 0
        server_now = ddata.get("server_now") or 0
        hours = max(0, int(arrive_at) - int(server_now)) / 3600 if arrive_at and server_now else 0
        name = loc.get("name") or "目的地"
        notes.append(f"已派 Buddy 去{name}" + (f"，约 {hours:.1f} 小时后到达" if hours else ""))
        return {"ok": True, "action": "travel", "result": "DEPARTED", "report": "；".join(notes)}
    return {"ok": True, "action": "travel", "result": "UNKNOWN_STATE",
            "report": f"未识别的旅行状态：{state or '空'}"}


def action_status(api: Api) -> dict:
    s1, b1 = api.call("POST", "/v2/billing/meter/checkin-activity-status", {})
    api.ensure_auth(s1, b1, "查询签到状态")
    d1 = _extract_data(b1) if api.ok(s1, b1) else {}
    s2, b2 = api.call("GET", "/v2/activity/growth/buddy/visible")
    api.ensure_auth(s2, b2, "查询 Buddy 状态")
    d2 = _extract_data(b2) if api.ok(s2, b2) else {}
    s3, b3, d3 = _travel_state(api)
    travel_state = d3.get("state") if api.ok(s3, b3) else "unknown"
    return {
        "ok": True, "action": "status", "result": "OK",
        "report": (
            f"签到：{'今日已签' if d1.get('today_checked_in') else '今日未签'}"
            f"（连续 {d1.get('streak_days', '?')} 天，累计 {d1.get('total_credits', '?')} 积分）；"
            f"Buddy：{'已领养' if d2.get('has_buddy') else '未领养'}；"
            f"旅行：{travel_state}"
        ),
    }


def upload_state(api: Api, state: dict, state_name: str, state_node_id: str) -> dict:
    """用 agent API 原地更新资料库里的状态文件（保持 shouldHide）。"""
    if not state_node_id:
        raise RunnerError("缺少 state_node_id，无法写回资料库")
    content = encode_state(state)
    title = state_name.rsplit(".", 1)[0] if "." in state_name else state_name
    cred_body = {
        "fileName": state_name,
        "fileSize": len(content),
        "nodeBlockId": state_node_id,
    }
    status, body = api.call("POST", "/space/api/agent/v1/get-upload-credential", cred_body)
    if not api.ok(status, body):
        raise RunnerError(f"获取上传凭据失败：HTTP {status} {str(body.get('msg') or '')[:160]}")
    cred = _extract_data(body)
    upload_url = cred.get("uploadUrl")
    headers = cred.get("headers") or {}
    confirm_key = cred.get("confirmKey")
    task_id = cred.get("taskId")
    if not upload_url or not headers or not confirm_key:
        raise RunnerError("上传凭据不完整")
    put_req = urllib.request.Request(upload_url, data=content, headers=headers, method="PUT")
    try:
        with urllib.request.urlopen(put_req, timeout=60) as resp:
            if not (200 <= resp.status < 300):
                raise RunnerError(f"上传存储失败：HTTP {resp.status}")
    except urllib.error.HTTPError as exc:
        raise RunnerError(f"上传存储失败：HTTP {exc.code}") from exc
    import_body = {
        "confirmKey": confirm_key,
        "fileName": state_name,
        "fileSize": len(content),
        "asFile": True,
        "title": title,
        "nodeBlockId": state_node_id,
    }
    if task_id:
        import_body["taskId"] = task_id
    status, body = api.call("POST", "/space/api/agent/v1/import-local-file", import_body)
    if not api.ok(status, body):
        raise RunnerError(f"写回资料库失败：HTTP {status} {str(body.get('msg') or '')[:160]}")
    data = _extract_data(body)
    if data.get("nodeBlockId") and data.get("nodeBlockId") != state_node_id:
        raise RunnerError("写回资料库返回了不同的 nodeBlockId")
    return {"state_uploaded": True, "state_node_id": state_node_id, "state_version": data.get("version")}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="WorkBuddy 云端签到/旅行执行器")
    parser.add_argument("action", choices=["signin", "travel", "status"])
    parser.add_argument("--state", required=True, help="状态文件路径")
    parser.add_argument("--state-node-id", default="", help="资料库状态文件 nodeId")
    parser.add_argument("--state-name", default="wb-cloud-state.txt", help="资料库状态文件名")
    parser.add_argument("--no-refresh", action="store_true", help="不刷新 token")
    parser.add_argument("--force-refresh", action="store_true", help="强制刷新 token")
    parser.add_argument("--no-upload", action="store_true", help="不写回资料库（调试）")
    args = parser.parse_args(argv)

    try:
        state_path = Path(args.state)
        state = decode_state(state_path.read_bytes())
        now = time.time()
        at_exp = int(state.get("at_exp") or jwt_claims(state.get("at", "")).get("exp") or 0)
        need_refresh = args.force_refresh or (not args.no_refresh and at_exp and at_exp - now < REFRESH_BEFORE_SECONDS)
        refreshed = False
        if need_refresh:
            if not state.get("rt"):
                raise AuthError("accessToken 即将过期，但状态里没有 refreshToken；请在电脑上运行 wb_cloud.cmd sync")
            state = refresh_state(state)
            refreshed = True
            state_path.write_bytes(encode_state(state))
        api = Api(state)
        if args.action == "signin":
            result = action_signin(api)
        elif args.action == "travel":
            result = action_travel(api)
        else:
            result = action_status(api)
        result["token_refreshed"] = refreshed
        result["access_token_expires_in_days"] = round((int(state.get("at_exp") or 0) - time.time()) / 86400, 1)
        if not args.no_upload and args.state_node_id and (refreshed or args.force_refresh):
            try:
                result.update(upload_state(api, state, args.state_name, args.state_node_id))
            except Exception as exc:
                result["state_uploaded"] = False
                result["state_upload_warning"] = str(exc)[:240]
        print(json.dumps(result, ensure_ascii=False))
        return 0 if result.get("ok") else 1
    except AuthError as exc:
        print(json.dumps({"ok": False, "result": "AUTH_ERROR", "report": str(exc),
                          "needs_attention": True}, ensure_ascii=False))
        return 2
    except Exception as exc:
        print(json.dumps({"ok": False, "result": "ERROR", "report": f"执行器异常：{type(exc).__name__}: {exc}",
                          "needs_attention": True}, ensure_ascii=False))
        return 1


if __name__ == "__main__":
    sys.exit(main())
