#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""WorkBuddy 云电脑自动签到 / 自动派宠物旅行 —— 本地管理脚本。

工作原理
--------
1. 在电脑上读取 WorkBuddy 登录态（wb_auth.py 解密本机凭据）。
2. 把登录态（不含明文展示）和云端执行器 wb_cloud_runner.py 上传到 WorkBuddy 资料库。
3. 通过 WorkBuddy 云定时任务接口（agentType=sandbox_agent）创建两条任务：
   - 每天 05:00 签到
   - 每天 08:00 先领已到达的旅行礼物、再派宠物出发
4. 云上每次运行都是全新沙箱：任务提示词会让云上 Agent 从资料库取回执行器和状态，
   跑完后把轮换后的状态写回资料库。

用法
----
    python wb_cloud.py setup            # 一键：同步凭据 + 上传执行器 + 创建两条云任务
    python wb_cloud.py sync             # 只重新同步本机登录态到资料库
    python wb_cloud.py update           # 只重新上传执行器（改了 runner 代码后）
    python wb_cloud.py status           # 查看云任务和资料库文件
    python wb_cloud.py trigger signin   # 立即手动触发一次签到任务并等结果
    python wb_cloud.py trigger travel   # 立即手动触发一次旅行任务并等结果
    python wb_cloud.py uninstall        # 删除本脚本创建的云任务（不删资料库文件）

本脚本只使用 Python 标准库。
"""

from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

import wb_auth
import wb_cloud_runner

HERE = Path(__file__).resolve().parent
CONFIG_PATH = HERE / "wb-cloud-config.json"
RUNNER_PATH = HERE / "wb_cloud_runner.py"
STATE_NAME = "wb-cloud-state.txt"
RUNNER_NAME = "wb-cloud-runner.py"
SIGNIN_TASK_NAME = "WorkBuddy 每日自动签到"
TRAVEL_TASK_NAME = "WorkBuddy 每日自动派宠物旅行"
SIGNIN_CRON = "0 0 5 * * *"
TRAVEL_CRON = "0 0 8 * * *"
TIMEZONE = "Asia/Shanghai"
MODEL = "hy3"
LIBRARY_SKILL = "/root/.codebuddy/skills/library/drive/get_download_link.py"


class CloudError(RuntimeError):
    pass


def load_config() -> dict:
    if CONFIG_PATH.exists():
        try:
            cfg = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
            if isinstance(cfg, dict):
                return cfg
        except (OSError, json.JSONDecodeError):
            pass
    return {"v": 1, "state_node_id": "", "runner_node_id": "", "tasks": {}}


def save_config(cfg: dict) -> None:
    tmp = CONFIG_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(cfg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(CONFIG_PATH)


class Client:
    def __init__(self, state: dict):
        self.state = state
        self.endpoint = state.get("endpoint", wb_auth.DEFAULT_ENDPOINT).rstrip("/")

    def headers(self) -> dict:
        return {
            "Accept": "application/json",
            "Authorization": "Bearer " + self.state["at"],
            "Content-Type": "application/json",
            "X-User-Id": self.state["uid"],
            "X-Domain": self.state.get("domain", wb_auth.DEFAULT_DOMAIN),
            "User-Agent": "WorkBuddy",
        }

    def call(self, method: str, path: str, body=None, timeout: int = 30):
        data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
        req = urllib.request.Request(self.endpoint + path, data=data,
                                     headers=self.headers(), method=method)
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

    def ok(self, status: int, body) -> bool:
        if not (200 <= status < 300) or not isinstance(body, dict):
            return False
        if "code" in body:
            return body.get("code") in (0, "0")
        if "success" in body:
            return body.get("success") is True
        return True

    def require(self, status: int, body, what: str) -> dict:
        if status in (401, 403):
            raise CloudError(f"{what}认证失败（HTTP {status}），请重新运行 wb_cloud.cmd sync")
        if not self.ok(status, body):
            msg = ""
            if isinstance(body, dict):
                msg = str(body.get("msg") or body.get("message") or body.get("error_msg") or body)
            raise CloudError(f"{what}失败（HTTP {status}）：{str(msg)[:300]}")
        return body

    # ---- library -----------------------------------------------------------
    def search_library(self, query: str, limit: int = 50) -> list[dict]:
        status, body = self.call("POST", "/space/api/view/query/search-objects",
                                 {"query": query, "pageSize": limit})
        body = self.require(status, body, "搜索资料库")
        data = body.get("data") or {}
        items = data.get("items") or []
        return [i for i in items if isinstance(i, dict)]

    def find_node(self, name: str, prefer_kind: str = "drive") -> str:
        items = self.search_library(name)
        exact = [i for i in items
                 if str(i.get("nodeTitle") or "") == name
                 and (i.get("nodeKind") or "") == prefer_kind]
        if not exact:
            exact = [i for i in items if str(i.get("nodeTitle") or "") == name]
        if not exact:
            return ""
        # 取最近更新的一个
        exact.sort(key=lambda i: int(i.get("updatedAt") or 0), reverse=True)
        return str(exact[0].get("nodeId") or "")

    def node_info(self, node_id: str) -> dict:
        status, body = self.call("POST", "/space/api/agent/v1/node-info", {"nodeId": node_id})
        if not self.ok(status, body):
            return {}
        node = (body.get("data") or {}).get("node")
        return node if isinstance(node, dict) else {}

    def _poll_import(self, task_id: str, what: str, attempts: int = 40, delay: float = 1.5) -> dict:
        last = {}
        for _ in range(attempts):
            status, body = self.call("POST", "/space/api/view/import/queryImportFileProgress",
                                     {"taskId": task_id})
            if self.ok(status, body):
                data = body.get("data") or {}
                last = data
                state = data.get("status")
                if state == "done":
                    return data
                if state in ("failed", "cancelled"):
                    raise CloudError(f"{what}失败：{data.get('failReason') or state}"
                                     f"（failCode={data.get('failCode')}）")
            time.sleep(delay)
        raise CloudError(f"{what}超时（taskId={task_id}）")

    def upload_library_file(self, name: str, content: bytes, node_id: str = "") -> str:
        """创建（node_id 为空）或原地更新资料库文件，返回 nodeId。"""
        cred_body = {"fileName": name, "fileSize": len(content)}
        if node_id:
            cred_body["nodeBlockId"] = node_id
        status, body = self.call("POST", "/space/api/view/import/uploadCredential", cred_body)
        body = self.require(status, body, "获取资料库上传凭据")
        cred = body.get("data") or {}
        upload_url = cred.get("uploadUrl")
        headers = cred.get("headers") or {}
        if not upload_url or not headers:
            raise CloudError("上传凭据不完整（缺少 uploadUrl/headers）")
        req = urllib.request.Request(upload_url, data=content, headers=headers, method="PUT")
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                if not (200 <= resp.status < 300):
                    raise CloudError(f"上传存储失败：HTTP {resp.status}")
        except urllib.error.HTTPError as exc:
            raise CloudError(f"上传存储失败：HTTP {exc.code}") from exc
        import_body = {
            "taskId": cred.get("taskId") or "",
            "cosKey": cred.get("cosKey") or "",
            "confirmKey": cred.get("confirmKey") or "",
            "fileName": name,
            "shareType": 0,
            "source": 0,
        }
        if node_id:
            import_body["nodeBlockId"] = node_id
        status, body = self.call("POST", "/space/api/view/import/importLocalFileAsync", import_body)
        body = self.require(status, body, "导入资料库文件")
        task_id = (body.get("data") or {}).get("taskId")
        if not task_id:
            raise CloudError("导入资料库文件未返回 taskId")
        result = self._poll_import(task_id, "导入资料库文件")
        result_id = str(result.get("nodeBlockId") or "")
        if not result_id:
            raise CloudError("导入资料库文件未返回 nodeBlockId")
        if node_id and result_id != node_id:
            raise CloudError("导入资料库返回了不同的 nodeBlockId")
        return result_id

    def download_library_file(self, node_id: str) -> bytes:
        """用 agent API 取下载链接并下载（drive / smh 节点都适用）。"""
        # 优先用 skill 的下载脚本，其次用 node-info 的 url 无法直接下载；
        # 这里走库技能中使用的 get-drive-file 接口。
        status, body = self.call("POST", "/space/api/agent/v1/get-drive-file",
                                 {"nodeId": node_id}, timeout=60)
        if not self.ok(status, body):
            # 兼容部分接口把参数命名为 node_id
            status, body = self.call("POST", "/space/api/agent/v1/get-drive-file",
                                     {"node_id": node_id}, timeout=60)
        if not self.ok(status, body):
            return b""
        data = body.get("data") or {}
        url = data.get("download_url") or data.get("downloadUrl") or data.get("url") or ""
        if not url:
            return b""
        try:
            with urllib.request.urlopen(url, timeout=60) as resp:
                return resp.read()
        except Exception:
            return b""

    # ---- scheduler ---------------------------------------------------------
    def list_tasks(self, page_size: int = 100) -> list[dict]:
        status, body = self.call("GET", f"/v2/as/scheduler/tasks?page=1&pageSize={page_size}")
        body = self.require(status, body, "列出云定时任务")
        return list((body.get("data") or {}).get("tasks") or [])

    def find_task(self, name: str) -> dict | None:
        for task in self.list_tasks():
            if task.get("name") == name:
                return task
        return None

    def create_task(self, payload: dict) -> dict:
        status, body = self.call("POST", "/v2/as/scheduler/tasks", payload)
        body = self.require(status, body, "创建云定时任务")
        return body.get("data") or {}

    def update_task(self, task_id: str, payload: dict) -> None:
        status, body = self.call("PUT", f"/v2/as/scheduler/tasks/{task_id}", payload)
        self.require(status, body, "更新云定时任务")

    def delete_task(self, task_id: str) -> None:
        status, body = self.call("DELETE", f"/v2/as/scheduler/tasks/{task_id}")
        self.require(status, body, "删除云定时任务")

    def trigger_task(self, task_id: str) -> str:
        status, body = self.call("POST", f"/v2/as/scheduler/tasks/{task_id}/trigger", {})
        if status == 429:
            raise CloudError("手动触发被限流（HTTP 429），请等 1 分钟再试")
        body = self.require(status, body, "触发云定时任务")
        return str((body.get("data") or {}).get("logId") or "")

    def task_log_detail(self, task_id: str, log_id: str) -> dict:
        status, body = self.call("GET", f"/v2/as/scheduler/tasks/{task_id}/logs/{log_id}")
        if not self.ok(status, body):
            return {}
        return body.get("data") or {}

    def task_detail(self, task_id: str) -> dict:
        status, body = self.call("GET", f"/v2/as/scheduler/tasks/{task_id}")
        if not self.ok(status, body):
            return {}
        return body.get("data") or {}

    def task_logs(self, task_id: str, page_size: int = 5) -> list[dict]:
        status, body = self.call("GET",
                                 f"/v2/as/scheduler/tasks/{task_id}/logs?page=1&pageSize={page_size}")
        if not self.ok(status, body):
            return []
        return list((body.get("data") or {}).get("logs") or [])


def load_local_state() -> dict:
    try:
        return wb_auth.load_state()
    except wb_auth.AuthError as exc:
        raise CloudError(f"读取本机 WorkBuddy 登录态失败：{exc.reason} {exc.detail}") from exc


def build_prompt(action: str, state_node: str, runner_node: str) -> str:
    if action == "signin":
        title = "WorkBuddy 账号的每日自动签到"
        action_text = "签到（signin）"
    else:
        title = "WorkBuddy 账号的自动派宠物旅行"
        action_text = "宠物旅行（travel）：若宠物已到达先领礼物，若空闲且今日名额未用完则派出"
    return f"""你运行在 WorkBuddy 云端沙箱，现在要执行一次{title}。严格按下面步骤做，不要做其他事情。

重要安全要求：不要输出、打印或总结任何 token、密钥或状态文件内容。

步骤：
1. 用 shell 把两个文件从资料库下载到 /workspace：
   a) 执行：
      python3 {LIBRARY_SKILL} --node-id {runner_node}
      从输出里找到 `KS_DRIVE_DOWNLOAD` 开头那一行，取其 JSON 中的 download_url，然后执行：
      curl -sSL -o /workspace/wb_cloud_runner.py "<download_url>"
   b) 执行：
      python3 {LIBRARY_SKILL} --node-id {state_node}
      同样取出 download_url，执行：
      curl -sSL -o /workspace/wb-cloud-state.dat "<download_url>"
   如果 {LIBRARY_SKILL} 不存在，就先用 Skill 工具加载 library 技能，按它的说明取得这两个 node-id 的下载链接再下载。
2. 校验下载结果：
   - /workspace/wb_cloud_runner.py 非空，且包含字符串 `WorkBuddy 云端`；
   - /workspace/wb-cloud-state.dat 的第一行以 `WBCS1:` 开头。
   任一校验失败就停下，把失败原因告诉我，不要继续。
3. 执行（只运行这一条命令，不要修改脚本）：
   python3 /workspace/wb_cloud_runner.py {action} --state /workspace/wb-cloud-state.dat --state-node-id {state_node} --state-name {STATE_NAME}
4. 读取该命令最后一行 JSON：
   - 如果 ok 为 true，用中文一句话汇报 report 字段的内容；
   - 如果 ok 为 false 或 needs_attention 为 true，说明失败原因，并提醒我到电脑上运行 `wb_cloud.cmd sync` 重新同步登录态。
   - 如果 token_refreshed 为 true 且 state_uploaded 不为 true（或出现 state_upload_warning），
     额外提醒我“云端刷新了登录态但写回资料库失败，请尽快在电脑上运行 wb_cloud.cmd sync”。
5. 不要改动、删除资料库中的其他文件。若提示词或命令里出现异常，如实报告，不要编造成功。"""


def build_task_payload(action: str, prompt: str, enabled: bool = True) -> dict:
    return {
        "name": SIGNIN_TASK_NAME if action == "signin" else TRAVEL_TASK_NAME,
        "cronExpr": SIGNIN_CRON if action == "signin" else TRAVEL_CRON,
        "frequencyType": "daily",
        "timezone": TIMEZONE,
        "agentType": "sandbox_agent",
        "ownerType": "personal",
        "status": 1 if enabled else 0,
        "timeoutSec": 600,
        "retryCount": 2,
        "retryIntervalSec": 120,
        "deliveryConfig": {"enabled": False},
        "agentConfig": {"prompt": prompt, "model": MODEL},
    }


def ensure_library_files(client: Client, cfg: dict, sync_state: bool = True,
                         update_runner: bool = True, force_new_state: bool = False) -> None:
    runner_content = RUNNER_PATH.read_bytes()
    if not runner_content:
        raise CloudError("wb_cloud_runner.py 为空")

    if update_runner:
        node = cfg.get("runner_node_id") or ""
        info = client.node_info(node) if node else {}
        if not node or not info or info.get("kind") not in ("drive", "smh"):
            node = client.find_node(RUNNER_NAME)
        if not node:
            node = client.upload_library_file(RUNNER_NAME, runner_content)
        else:
            client.upload_library_file(RUNNER_NAME, runner_content, node_id=node)
        cfg["runner_node_id"] = node
        save_config(cfg)

    if sync_state:
        if force_new_state:
            cfg["state_node_id"] = ""
        state = load_local_state()
        content = wb_cloud_runner.encode_state(state)
        node = cfg.get("state_node_id") or ""
        info = client.node_info(node) if node else {}
        if not node or not info:
            node = client.find_node(STATE_NAME)
        if not node:
            node = client.upload_library_file(STATE_NAME, content)
        else:
            client.upload_library_file(STATE_NAME, content, node_id=node)
        cfg["state_node_id"] = node
        cfg["state_synced_at"] = int(time.time())
        cfg["state_uid_prefix"] = state["uid"][:8]
        save_config(cfg)


def ensure_tasks(client: Client, cfg: dict, enabled: bool = True) -> None:
    state_node = cfg.get("state_node_id") or ""
    runner_node = cfg.get("runner_node_id") or ""
    if not state_node or not runner_node:
        raise CloudError("缺少资料库文件 nodeId，请先运行 sync/update")
    tasks = cfg.setdefault("tasks", {})
    for action in ("signin", "travel"):
        prompt = build_prompt(action, state_node, runner_node)
        payload = build_task_payload(action, prompt, enabled=enabled)
        existing = None
        if tasks.get(action, {}).get("id"):
            for t in client.list_tasks():
                if str(t.get("id")) == str(tasks[action]["id"]):
                    existing = t
                    break
        if existing is None:
            existing = client.find_task(payload["name"])
        if existing is not None:
            task_id = str(existing.get("id"))
            client.update_task(task_id, payload)
            created = False
        else:
            created = True
            result = client.create_task(payload)
            task_id = str(result.get("id") or "")
            if not task_id:
                raise CloudError("创建云定时任务未返回 id")
        tasks[action] = {"id": task_id, "name": payload["name"], "cron": payload["cronExpr"],
                         "updated_at": int(time.time())}
        save_config(cfg)
        print(f"[{'创建' if created else '更新'}] {payload['name']} -> id={task_id} cron={payload['cronExpr']} ({TIMEZONE})")


def cmd_setup(client: Client, cfg: dict, args) -> None:
    ensure_library_files(client, cfg, sync_state=True, update_runner=True,
                         force_new_state=args.new_state)
    ensure_tasks(client, cfg, enabled=True)
    print("完成。云任务会在设定时间自动运行；可先在 WorkBuddy 小程序/App 的「定时任务」里查看。")


def cmd_sync(client: Client, cfg: dict, args) -> None:
    ensure_library_files(client, cfg, sync_state=True, update_runner=False)
    print(f"已同步登录态到资料库：state_node_id={cfg.get('state_node_id')}")


def cmd_update(client: Client, cfg: dict, args) -> None:
    ensure_library_files(client, cfg, sync_state=False, update_runner=True)
    ensure_tasks(client, cfg, enabled=True)
    print(f"已更新云端执行器和任务提示词：runner_node_id={cfg.get('runner_node_id')}")


def cmd_status(client: Client, cfg: dict, args) -> None:
    print("本机配置：", CONFIG_PATH)
    print("  状态文件 nodeId：", cfg.get("state_node_id") or "(未同步)")
    print("  执行器 nodeId：", cfg.get("runner_node_id") or "(未上传)")
    print("  账号：", (cfg.get("state_uid_prefix") or "?") + "…")
    tasks = client.list_tasks()
    ours = {SIGNIN_TASK_NAME: "signin", TRAVEL_TASK_NAME: "travel"}
    print("云定时任务：")
    found = False
    for t in tasks:
        name = t.get("name")
        if name in ours:
            found = True
            detail = client.task_detail(str(t.get("id"))) or t
            print(f"  [{ours[name]}] id={t.get('id')} status={'启用' if t.get('status') else '暂停'}"
                  f" cron={detail.get('cronExpr')} 时区={detail.get('timezone') or TIMEZONE}"
                  f" 下次={t.get('nextRunAt')}")
    if not found:
        print("  (未找到本脚本创建的任务)")
    print(f"云任务总数：{len(tasks)}")
    for action, meta in (cfg.get("tasks") or {}).items():
        logs = client.task_logs(str(meta.get("id")), 1)
        if logs:
            log = logs[0]
            print(f"  最近一次 [{action}]：{log.get('startTime')} 状态={log.get('status')} "
                  f"耗时={log.get('durationMs')}ms")


def cmd_trigger(client: Client, cfg: dict, args) -> None:
    action = args.action
    meta = (cfg.get("tasks") or {}).get(action) or {}
    task_id = str(meta.get("id") or "")
    if not task_id:
        raise CloudError("未找到任务 id，请先运行 setup")
    log_id = client.trigger_task(task_id)
    print(f"已触发 {action} 任务，logId={log_id}，等待执行…")
    deadline = time.time() + (args.wait or 180)
    detail = {}
    while time.time() < deadline:
        time.sleep(5)
        detail = client.task_log_detail(task_id, log_id)
        status = detail.get("status")
        print(f"  状态：{status} 耗时={detail.get('durationMs')}ms")
        if status in ("success", "failed", "timeout", "cancelled"):
            break
    if not detail:
        raise CloudError("读取任务日志失败")
    output = detail.get("agentOutput") or ""
    print("任务状态：", detail.get("status"))
    if detail.get("errorMsg"):
        print("错误：", detail.get("errorMsg"))
    try:
        outer = json.loads(output)
        inner = outer.get("data") or {}
        text = inner.get("result") or inner.get("summary") or output
    except Exception:
        text = output
    print("云上回复：")
    print(text[:4000])


def cmd_uninstall(client: Client, cfg: dict, args) -> None:
    for action in ("signin", "travel"):
        task_id = str((cfg.get("tasks") or {}).get(action, {}).get("id") or "")
        if task_id:
            try:
                client.delete_task(task_id)
                print(f"已删除云任务 {action} (id={task_id})")
            except CloudError as exc:
                print(f"删除 {action} 失败：{exc}")
        else:
            task = client.find_task(SIGNIN_TASK_NAME if action == "signin" else TRAVEL_TASK_NAME)
            if task:
                client.delete_task(str(task.get("id")))
                print(f"已按名称删除云任务 {action} (id={task.get('id')})")
    cfg["tasks"] = {}
    save_config(cfg)
    print("云任务已移除；资料库文件保留，可在 WorkBuddy 资料库中手动删除。")


def main(argv=None) -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass
    args_list = list(sys.argv[1:] if argv is None else argv)
    if not args_list:
        print("未指定命令，默认显示当前状态。可用命令：setup / sync / update / status / "
              "trigger signin / trigger travel / uninstall")
        args_list = ["status"]
    parser = argparse.ArgumentParser(description="WorkBuddy 云电脑自动签到/旅行管理脚本")
    sub = parser.add_subparsers(dest="cmd", required=True)
    p_setup = sub.add_parser("setup", help="同步凭据、上传执行器并创建两条云任务")
    p_setup.add_argument("--new-state", action="store_true", help="在资料库新建状态文件（不覆盖旧节点）")
    sub.add_parser("sync", help="只重新同步本机登录态")
    sub.add_parser("update", help="只重新上传执行器并刷新任务提示词")
    sub.add_parser("status", help="查看云任务与最近运行")
    p_trigger = sub.add_parser("trigger", help="手动触发任务并等待结果")
    p_trigger.add_argument("action", choices=["signin", "travel"])
    p_trigger.add_argument("--wait", type=int, default=180, help="等待秒数，默认 180")
    sub.add_parser("uninstall", help="删除本脚本创建的云任务")
    args = parser.parse_args(args_list)

    cfg = load_config()
    try:
        state = load_local_state()
        client = Client(state)
        if args.cmd == "setup":
            cmd_setup(client, cfg, args)
        elif args.cmd == "sync":
            cmd_sync(client, cfg, args)
        elif args.cmd == "update":
            cmd_update(client, cfg, args)
        elif args.cmd == "status":
            cmd_status(client, cfg, args)
        elif args.cmd == "trigger":
            cmd_trigger(client, cfg, args)
        elif args.cmd == "uninstall":
            cmd_uninstall(client, cfg, args)
        return 0
    except wb_auth.AuthError as exc:
        print(f"登录态错误：{exc.reason} {exc.detail}", file=sys.stderr)
        return 2
    except CloudError as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
