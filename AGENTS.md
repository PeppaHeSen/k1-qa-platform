# Agent Deployment & Operations Router (`AGENTS.md`)

When a user asks an AI agent to deploy, set up, or configure this repository (`k1-qa-platform`), route immediately based on the requested role:

## Role 1: 服务端 / Server / Mac 打包机
Triggers: `职责是服务端`, `部署服务端`, `Mac 服务端`, `deploy server`, `setup server`
- **Action**: Read and strictly execute every step in [docs/SETUP_MAC_SERVER.md](docs/SETUP_MAC_SERVER.md).
- Auto-discover local Mac paths (`~/.env.jira`, `jira-bug-creator`, K1 Git repos, `codex` CLI), generate `config.json`, install the macOS `launchd` service via `deploy/mac/install_mac.sh`, run health & Jira/Git sync verification, and report the Mac LAN URL (`http://<Mac_IP>:8765/`) to the user.

## Role 2: 跑测端 / Runner / 跑测电脑客户端
Triggers: `职责是跑测端`, `部署跑测端`, `接入跑测`, `deploy runner`, `setup client`
- **Action**: Read and strictly execute every step in [docs/SETUP_RUNNER_CLIENT.md](docs/SETUP_RUNNER_CLIENT.md).
- Install `skills/qa-patrol-sync` into local agent skill directories (`~/.agents/skills/qa-patrol-sync`, and `~/.claude/skills` / `~/.codex/skills` if present), set persistent `QA_PLATFORM_URL` and `QA_OWNER` environment variables, and run the `ping` → `start` → `stop` end-to-end verification against the Mac server.
- If the user did not include `QA_PLATFORM_URL` (`http://<Mac_IP>:8765`), ask for the Mac server URL once before running connectivity checks.

## Important Safety Rules
- Never commit `config.json`, `data/`, `assets/`, `thumbs/`, `*.db`, or `.env*` files back to Git.
- Never print Jira tokens or secrets from `~/.env.jira` into logs or chat output.
