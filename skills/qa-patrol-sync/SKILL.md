---
name: qa-patrol-sync
description: Synchronize mobile QA patrol device online/offline status, heartbeats, patrol rounds, and discovered issues with screenshots to the Mac K1 QA Platform server. Use whenever starting, running, reporting findings from, or stopping a mobile QA patrol session.
---

# K1 真机跑测平台同步 Skill (`qa-patrol-sync`)

在任何跑测电脑上执行手游真机 QA 巡检时，使用本 Skill 将**设备在线态、巡检轮次、实机截图与发现的问题**实时同步到 Mac 打包机看板。

## 前置环境变量
- `QA_PLATFORM_URL`：Mac 打包机看板地址（例如 `http://192.168.1.100:8765`），也可通过 `--url` 参数传入。
- `QA_OWNER`：跑测人标识（默认取系统用户名）。

## 必选生命周期纪律

### 1. 开始跑测前：上线注册（同时拉起 30s 后台心跳）
```bash
python "<skill目录>/scripts/qa_sync.py" start \
  --device-id "<ADB_SERIAL>" \
  --device-name "<机型名如 OPPO PHT110>" \
  --apk "<APK版本如 1.0.605.9035 (#675)>" \
  --server "<测试服名称>" \
  --focus "<本轮巡检重点>"
```
> `start` 会在后台自动拉起一个极轻量的 30 秒心跳子进程（PID 保存在临时文件）。如果宿主机断网或对话意外中断，打包机服务端会在 90 秒无心跳后自动将该设备标记下线。

### 2. 巡检过程中：实时上报发现的问题（自动上传截图）
```bash
python "<skill目录>/scripts/qa_sync.py" report-issue \
  --severity P1 \
  --module "KVK4 / 大地图" \
  --title "简要问题标题" \
  --summary "详细现象描述" \
  --steps "步骤1" --steps "步骤2" \
  --evidence "关键 Unity:E 日志或源码定位" \
  --apk "<APK版本>" \
  --device-id "<ADB_SERIAL>" \
  --screenshot "C:/path/to/shot1.png" --screenshot "C:/path/to/shot2.png"
```
也支持直接传入 JSON 文件：`qa_sync.py report-issue --json /path/to/issue.json`。

### 3. 每轮巡检结束：上报轮次记录并刷新当前巡检焦点
```bash
python "<skill目录>/scripts/qa_sync.py" report-run \
  --device-id "<ADB_SERIAL>" \
  --apk "<APK版本>" \
  --focus "本轮巡检模块" \
  --result "PASS 或发现 QA-xxx" \
  --screenshot "C:/path/to/shot.png"
```

### 4. 停止或暂停跑测时：必须立刻下线！
无论任务正常结束还是用户喊停，**第一时间执行**：
```bash
python "<skill目录>/scripts/qa_sync.py" stop --device-id "<ADB_SERIAL>"
```
该命令会自动终止后台心跳进程并通知打包机 0 秒下线该设备。

### 5. 自动从 Mac 服务端同步更新
每次执行 `start` 或 `ping` 时，`qa_sync.py` 会自动比对 Mac 服务端托管的最新 Skill 文件哈希，若有更新会自动从内网热更新本地 `SKILL.md` 与 `scripts/qa_sync.py`（无需手动 `git pull`）。也可随时手动触发：
```bash
python "<skill目录>/scripts/qa_sync.py" self-update
```
