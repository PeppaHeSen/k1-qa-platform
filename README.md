# K1 真机 QA 跑测平台 (`k1-qa-platform`)

面向 K1 手游真机自动化 QA 巡检的团队协作平台，部署在 **Mac 打包机**，以 **Apple iOS 27 Liquid Glass（液态毛玻璃）** 轻量图标 Grid 呈现，打通多端真机上下线同步、Jira/Git 定时刷新、Codex CLI 查重与 `jira-bug-creator` 一键/批量建单闭环。

## 核心能力
- **轻量图标 Grid + 右侧毛玻璃详情**：支持卡片格/紧凑格、深浅液态玻璃一键切换；自动生成 `360px` 轻量缩略图（Pillow WebP / macOS 原生 `sips`）实现 60FPS 滚屏；筛选/排序/皮肤偏好自动持久化到用户本地 `localStorage`。
- **极简建单闭环（建单接管「需要修改」）**：支持详情单击建单与 Grid 多选一键批量建单；点击后仅弹轻量毛玻璃确认窗 → 后台交由 **Codex CLI** 先检索 Jira 历史单查重（命中则拦截并提供「关联已有单 / 仍要新建」），无重复则自动调用打包机现成的 `jira-bug-creator/scripts/submit_from_json.py` 完成建单传图；已建单问题自动隐藏建单与「不需要修改」按钮。
- **Jira + Git 定时自动同步**：后台每 3 分钟自动批量刷新 `NK-*` Jira 状态，并扫描 Mac 本地 K1 Git 仓库分支、`origin/dev` 合入及最新 dev 包 `HEAD` 包含状态，状态变更通过 SSE 秒级推送至全员网页 + 通知中心 + 浏览器桌面通知。
- **多机跑测同步 Skill（`qa-patrol-sync`）**：跑测电脑开始跑测自动上线 + 30s 心跳保活、实时上报截图与问题、停测 0 秒下线（异常断网 90s 自动超时清理），集中展示在「📱 跑测设备与任务」页签。

## 快速配置（直接把对应文档丢给 AI 即可自动配好）
- **Mac 打包机服务端部署**：见 [docs/SETUP_MAC_SERVER.md](docs/SETUP_MAC_SERVER.md)
- **跑测电脑客户端接入**：见 [docs/SETUP_RUNNER_CLIENT.md](docs/SETUP_RUNNER_CLIENT.md)

## 本地快速启动
```bash
cp config.example.json config.json
python3 -m server.app --config config.json
# 打开 http://127.0.0.1:8765/
```

## 目录结构
```text
k1-qa-platform/
├── server/                 # Python 3.10+ 后端（SQLite WAL + SSE + Jira/Git 同步 + Codex CLI）
├── web/index.html          # iOS 27 Liquid Glass 正式版前端
├── skills/qa-patrol-sync/  # 跑测电脑上线/心跳/上报/下线 Agent Skill
├── deploy/mac/             # macOS launchd 常驻服务模板与安装脚本
├── docs/                   # Mac 服务端 & 跑测电脑两份 AI 全自动配置指南
└── tests/test_smoke.py     # 端到端自动化冒烟测试
```
