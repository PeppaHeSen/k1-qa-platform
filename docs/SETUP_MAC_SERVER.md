# Mac 打包机服务端配置指南（直接丢给 AI 即可全自动部署）

> **给 AI 的执行说明**：请严格按以下步骤在这台 Mac 打包机上自动完成 `k1-qa-platform` 的拉取、环境探测、配置生成、`launchd` 常驻服务安装与健康自检。遇到不确定项优先自动探测本机路径，不要随意覆盖已有凭据或业务仓库。

---

## 第一步：拉取仓库与检查基础依赖

1. 确定部署目录（推荐 `~/services/k1-qa-platform`，若已存在则执行 `git pull`）：
   ```bash
   mkdir -p ~/services
   git clone https://github.com/PeppaHeSen/k1-qa-platform.git ~/services/k1-qa-platform
   cd ~/services/k1-qa-platform
   ```
2. 检查基础命令是否存在：
   - `python3 --version`（需 `>= 3.10`）
   - `which codex`（Codex CLI，用于建单前自动查重、填表与平台 AI 助手）
   - `which uv`（用于执行 `jira-bug-creator/scripts/submit_from_json.py`）
   - `which sips`（macOS 自带缩略图引擎；若需 WebP 也可 `pip3 install Pillow`）

---

## 第二步：自动探测 Mac 本机关键路径

请在本机自动定位以下 4 项并记录真实绝对路径：

1. **Jira 凭据文件**：检查 `~/.env.jira` 是否存在（确认包含 `JIRA_URL` 及 Token/账号配置；**切勿打印或泄露密钥明文**）。
2. **`jira-bug-creator` Skill 目录**：搜索本机已有的 `jira-bug-creator/scripts/submit_from_json.py`（常见位置：`~/FunctionPreview`、`~/.agents/skills`、`~/.claude/skills`、`~/.codex/skills` 或工作目录）。
3. **K1 本地 Git 仓库**：探测本机打包机已有的 K1 `client` / `server` Git 仓库路径及其 `dev` 分支名（默认 `origin/dev`）。
4. **Codex CLI 可用性**：运行 `codex --version`，确认当前 Mac 登录态可直接运行 `codex exec --sandbox read-only "reply OK"`。

---

## 第三步：生成 `config.json`

复制 `config.example.json` 为 `config.json`，并把第二步探测到的真实绝对路径填入：

```json
{
  "host": "0.0.0.0",
  "port": 8765,
  "dataDir": "./data",
  "deviceHeartbeatTtlSec": 90,
  "syncIntervalSec": 180,
  "jira": {
    "enabled": true,
    "project": "NK",
    "envFile": "~/.env.jira",
    "baseUrl": "",
    "creatorSkillDir": "<填入探测到的 jira-bug-creator 绝对路径>"
  },
  "git": {
    "enabled": true,
    "repos": [
      { "name": "client", "path": "<填入 K1 Client Git 仓库绝对路径>", "devBranch": "origin/dev" },
      { "name": "server", "path": "<填入 K1 Server Git 仓库绝对路径>", "devBranch": "origin/dev" }
    ],
    "latestApkHeadFile": ""
  },
  "codex": {
    "enabled": true,
    "command": "<which codex 的绝对路径，如 /opt/homebrew/bin/codex>",
    "model": "",
    "profile": "",
    "timeoutSec": 120,
    "maxConcurrency": 2
  },
  "webhook": {
    "enabled": false,
    "url": "",
    "minSeverity": "P1"
  }
}
```

> **提示**：如果打包机 Jenkins 每次打完 dev APK 会写出当前 HEAD commit 和包号，可让 Jenkins 顺手写入一个小文件（例如 `{"commit":"2ec02aa89495","build":"#675"}`）并填到 `git.latestApkHeadFile`，看板就能自动显示 `📦 已合 dev · 进包 #675`。

---

## 第四步：（可选）无损导入历史 `qa-patrol-live` 数据

如果手头有旧看板目录（含 `issues.json`、`user-marks.json`、`assets/`），执行一次导入并自动生成轻量缩略图：

```bash
cd ~/services/k1-qa-platform
python3 -m server.import_legacy /path/to/qa-patrol-live --config ./config.json
```

---

## 第五步：注册 `launchd` 开机常驻服务并启动

```bash
cd ~/services/k1-qa-platform
chmod +x deploy/mac/install_mac.sh
./deploy/mac/install_mac.sh
```

> 如端口 `8765` 已被占用，先检查占用进程或修改 `config.json` 的 `port` 后重新执行 `install_mac.sh`。

---

## 第六步：逐项验收与输出结果

请依次执行以下验证，并把结果汇总给用户：

1. **健康与能力检查**：
   ```bash
   curl -sS http://127.0.0.1:8765/api/health
   curl -sS http://127.0.0.1:8765/api/bootstrap | python3 -c "import sys,json; d=json.load(sys.stdin); print('issues:', len(d['issues']), 'caps:', d['capabilities'])"
   ```
   确认 `jiraConfigured: true`、`codexAvailable: true`、`gitRepos >= 1`。
2. **手动触发一次 Jira + Git 同步检查**：
   ```bash
   curl -sS -X POST http://127.0.0.1:8765/api/sync/refresh -H 'Content-Type: application/json' -d '{}'
   ```
3. **检查 Mac 内网 IP 与防火墙**：
   ```bash
   ipconfig getifaddr en0 || ipconfig getifaddr en1
   ```
   向用户汇报最终团队访问地址：`http://<Mac内网IP>:8765/`（后续配置跑测电脑时需要用到这个地址）。

---

## 日常运维与一键更新
- **网页一键更新（推荐）**：GitHub 推送新版本后，在看板右上角点击 `⬆ v<commit>` 按钮，服务端会自动检查远端提交、`git pull --ff-only` 并在有后端改动时触发 `launchd` 自动平滑重启；所有在线浏览器都会收到「新版本已发布，点击刷新」提示条。
- **命令行更新**：`cd ~/services/k1-qa-platform && git pull --ff-only && launchctl kickstart -k gui/$(id -u)/com.k1.qa-platform`
- 查看运行日志：`tail -f ~/services/k1-qa-platform/data/server.stdout.log ~/services/k1-qa-platform/data/server.stderr.log`
- 重启服务：`launchctl kickstart -k gui/$(id -u)/com.k1.qa-platform`
