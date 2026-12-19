# WorkBuddy 云电脑自动签到 + 自动派宠物旅行

不依赖本机计划任务：在电脑上一次性配置后，由 **WorkBuddy 云电脑（云端沙箱）** 每天定时执行：

| 云任务 | 时间（Asia/Shanghai） | 做什么 |
|---|---|---|
| WorkBuddy 每日自动签到 | 每天 05:00 | 查签到状态，未签才领（幂等） |
| WorkBuddy 每日自动派宠物旅行 | 每天 08:00 | 已到达先领礼物；空闲且今日名额未用完则派出 |

本机只在**配置、更新、重新同步登录态**时需要运行脚本；日常签到和旅行完全在云端。

## 为什么这样设计

- WorkBuddy 云电脑的定时任务（`agentType=sandbox_agent`）由平台调度，电脑关机也能跑；
- 云端每次运行都是**全新沙箱**，文件不跨次保留，所以把「执行器脚本」和「登录态状态文件」放在**资料库**里，每次运行时下载、运行、把轮换后的状态写回；
- 云端沙箱里没有桌面端登录态，也没有 `crontab`/`systemd`，因此登录态由电脑上解密后同步到资料库；
- 签到和旅行使用官方接口，先查状态再写、重复运行不重复领取。

## 文件

| 文件 | 作用 |
|---|---|
| `wb_cloud.py` | 本地管理脚本：同步登录态、上传执行器、创建/更新/删除云任务、查看状态、手动触发 |
| `wb_cloud.cmd` | Windows 双击/命令行入口（自动找 Python） |
| `wb_auth.py` | 读取并解密本机 WorkBuddy 登录态（Windows；不修改凭据、不打印 token） |
| `wb_cloud_runner.py` | 在云端沙箱运行的实际执行器（仅标准库） |
| `wb-cloud-config.json` | 本机配置（nodeId、任务 id；**不含 token**，已 gitignore） |

## 快速开始

前提：Windows 已安装并登录 WorkBuddy 桌面端（本脚本在 WorkBuddy 5.13.1 上验证）。

```bat
cd /d D:\WorkBuddy\wb-auto-checkin
wb_cloud.cmd setup
```

`setup` 会：

1. 解密本机登录态，上传到资料库（`wb-cloud-state.txt`）；
2. 上传云端执行器（`wb-cloud-runner.py`）；
3. 创建/更新两条云任务（每天 05:00 签到、每天 08:00 旅行）。

之后在 WorkBuddy 桌面端/小程序/App 的「定时任务」里可以看到这两条带云端标识的任务。

### 常用命令

```bat
wb_cloud.cmd                   不带参数时默认显示当前状态
wb_cloud.cmd status            查看云任务、下次运行时间和最近一次运行
wb_cloud.cmd trigger signin    立即手动触发签到（验证用）
wb_cloud.cmd trigger travel    立即手动触发旅行（验证用）
wb_cloud.cmd sync              重新把本机登录态同步到资料库
wb_cloud.cmd update            改了 wb_cloud_runner.py 后重新上传并刷新任务提示词
wb_cloud.cmd uninstall         删除本脚本创建的两条云任务（保留资料库文件）
```

## 登录态如何保持有效

- 电脑上 WorkBuddy 登录态（accessToken 约 28 天、refreshToken 约 30 天）会被解密成状态文件同步到资料库；
- 云上执行器发现 accessToken 剩余不足 2 天时，会用 refreshToken 换新，并把**轮换后的新状态写回资料库**；
- 如果写回失败或 refreshToken 失效，任务结果里会有提醒，此时在电脑上重新登录 WorkBuddy 后运行 `wb_cloud.cmd sync`；
- 建议每隔一两周（或桌面端重新登录后）运行一次 `wb_cloud.cmd sync`，保证资料库里的状态是最新的。

## 安全说明

- `wb_auth.py` 只读取当前用户自己的 `%USERPROFILE%\.workbuddy\auth\workbuddy-desktop.info`，不修改、不上传第三方；
- 状态文件里的 token 只是做了 base64 + 固定密钥异或，**不是强加密**，等同于登录凭据，请保持资料库「仅自己可见」，不要分享；
- 脚本不会打印 token；云端提示词明确要求不输出任何 token 或状态文件内容；
- 请勿把 `wb-cloud-config.json` 之外的状态文件提交到公开仓库。

## 已知限制

- 云任务接口属于 WorkBuddy 内部接口，客户端升级后可能变化；届时需要按 `wb_cloud.py` 里的接口调整；
- 云端资料库文件**删除**目前没有可用的 API/工具（库技能也说明不支持节点删除），`uninstall` 只删除云任务，资料库里的 `wb-cloud-runner.py` 和 `wb-cloud-state.txt` 需要在界面里手动处理；
- 定时触发由平台调度，极端情况下可能排队延迟；如某天没跑成，可用 `wb_cloud.cmd trigger signin` / `trigger travel` 手动补跑（脚本本身幂等）。

