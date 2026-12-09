# 跑测电脑客户端配置指南（直接丢给 AI 即可全自动接入）

> **给 AI 的执行说明**：请在这台真机跑测电脑（Windows 或 macOS）上安装 `qa-patrol-sync` Skill、配置连接 Mac 打包机看板的环境变量，并完成一次完整的「连通测试 → 模拟上线 → 自动下线」闭环验收。
>
> **前置信息**：需要用户提供 Mac 打包机服务地址（例如 `http://192.168.1.100:8765`）；如果用户尚未提供，请先向用户确认后再继续。

---

## 第一步：获取 `qa-patrol-sync` Skill

1. 拉取或更新仓库（推荐放到本机工具目录，如 Windows `C:\work\k1-qa-platform` 或 macOS `~/tools/k1-qa-platform`）：
   ```bash
   git clone https://github.com/PeppaHeSen/k1-qa-platform.git
   ```
2. 将 `skills/qa-patrol-sync` 安装（复制或软链接）到本机 Agent 技能目录：
   - **Antigravity / 通用 Agents**：`~/.agents/skills/qa-patrol-sync`
   - 如本机也使用 Claude Code / Codex CLI，可同步安装到 `~/.claude/skills/qa-patrol-sync` 或 `~/.codex/skills/qa-patrol-sync`。
   - 验证目录内同时存在 `SKILL.md` 和 `scripts/qa_sync.py`。

---

## 第二步：配置持久化环境变量

将以下两个环境变量写入本机用户环境（让新开终端与 Agent 会话自动生效）：

- `QA_PLATFORM_URL` = `http://<Mac打包机IP>:8765`（末尾不带斜杠）
- `QA_OWNER` = `<本机跑测人名称，如 hesen>`

**Windows (PowerShell)**：
```powershell
[Environment]::SetEnvironmentVariable("QA_PLATFORM_URL", "http://<Mac打包机IP>:8765", "User")
[Environment]::SetEnvironmentVariable("QA_OWNER", "<你的名字>", "User")
$env:QA_PLATFORM_URL = "http://<Mac打包机IP>:8765"
$env:QA_OWNER = "<你的名字>"
```

**macOS / Linux (`~/.zshrc` 或 `~/.bashrc`)**：
```bash
echo 'export QA_PLATFORM_URL="http://<Mac打包机IP>:8765"' >> ~/.zshrc
echo 'export QA_OWNER="<你的名字>"' >> ~/.zshrc
export QA_PLATFORM_URL="http://<Mac打包机IP>:8765"
export QA_OWNER="<你的名字>"
```

---

## 第三步：端到端连通与上下线验收

请依次执行下面 3 条命令（用实际安装路径替换 `<SKILL_DIR>`）：

1. **检查与 Mac 打包机连通性**：
   ```bash
   python "<SKILL_DIR>/scripts/qa_sync.py" ping
   ```
   期望返回 `{"ok": true, ...}`。

2. **探测当前连接的真机 ADB Serial（若已插手机）并测试上线**：
   ```bash
   adb devices
   python "<SKILL_DIR>/scripts/qa_sync.py" start \
     --device-id "SETUP-CHECK-01" \
     --device-name "配置验收测试机" \
     --apk "setup-check" \
     --focus "接入验收"
   ```
   此时在浏览器打开 `$QA_PLATFORM_URL` → 切到 **「📱 跑测设备与任务」** 页签，应立即看到「配置验收测试机」亮绿灯上线。

3. **测试停测立刻下线（并清理验收测试进程）**：
   ```bash
   python "<SKILL_DIR>/scripts/qa_sync.py" stop --device-id "SETUP-CHECK-01"
   ```
   网页上该设备应 0 秒变为已下线状态。

---

## 第四步：日常跑测标准用法（给本机 Agent / 跑测脚本参考）

以后每次开始真机跑测时，本机 Agent 会自动按 `qa-patrol-sync` Skill 执行：
1. **开始跑测**：`qa_sync.py start --device-id <serial> --device-name <机型> --apk <包体> --focus <目标>`（自动后台每 30s 发心跳；异常断连 90s 后打包机自动下线）
2. **发现 Bug**：`qa_sync.py report-issue --severity P1 --module ... --title ... --screenshot <本地截图路径>`（自动上传原图、打包机自动生成缩略图并全员弹通知）
3. **完成一轮**：`qa_sync.py report-run --device-id <serial> --focus ... --result ...`
4. **停止跑测**：`qa_sync.py stop --device-id <serial>`（立刻停止心跳并通知网页下线）

---

## 第五步：后续版本如何更新（全自动，无需手动 `git pull`）
- Mac 服务端更新后，跑测电脑每次执行 `qa_sync.py start` 或 `qa_sync.py ping` 时，都会自动向 Mac 服务端校验 `SKILL.md` 与 `scripts/qa_sync.py` 哈希；若服务端有新版，会自动从内网下载并覆盖更新，无需每台跑测电脑手动同步 GitHub。
- 也可随时手动执行一次更新：`python "<SKILL_DIR>/scripts/qa_sync.py" self-update`。
