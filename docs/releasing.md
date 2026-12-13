# 发版指南 / Releasing

面向维护者的 ReelForge CE 发版 runbook。本文中的所有文件路径、验证命令和镜像坐标均与当前仓库保持一致。

## 统一镜像坐标与历史迁移 / 回滚说明（OPS-03）

| 角色 | 官方发布坐标（Docker Hub） | 架构 |
|---|---|---|
| API 后端 | `reelforge/reelforge` | `linux/amd64`, `linux/arm64` |
| Web 前端 | `reelforge/reelforge-frontend` | `linux/amd64`, `linux/arm64` |

- `docker-compose.release.yml` 与 `.github/workflows/release-images.yml` 已统一发布并消费 `reelforge/reelforge` 与 `reelforge/reelforge-frontend`。
- `.github/workflows/release-images.yml` 采用**先按 digest 推送、再成对门禁校验、最后成对挂标签**的两阶段机制（OPS-13）：必须同时满足 API 与 Frontend 均来自同一 `git` commit、均包含 `linux/amd64` + `linux/arm64` 架构、digest 与 OCI 标签一致，才会发布 `X.Y.Z`（及正式版 `latest`）标签，杜绝单边失败残留半套发布标签。
- **历史镜像迁移与回滚**：
  - 早期版本曾发布在 `claymorelab/dramaclaw` 与 `claymorelab/dramaclaw-frontend`。升级到新版本时只需保留既有 `ce-data` 数据卷并更新 `docker-compose.release.yml` 与 `.env` 中的 `DRAMACLAW_VERSION`（`DRAMACLAW_IMAGE_PREFIX` 留空即默认 `reelforge`）。
  - 若升级后需要临时回滚到迁仓前的历史版本，可在覆盖文件或 `.env` 中显式切回旧镜像仓库名与旧 tag，且不要执行 `docker compose down -v`，`ce-data` 卷数据保持不变。

## 发版 Checklist

按顺序执行：

1. **Bump 版本并同步 Compose / 文档**：
   - 更新 `pyproject.toml` 中的 `version = "X.Y.Z"`（版本唯一真源，SSOT），执行 `uv lock` 确保 `uv.lock` 与 `pyproject.toml` 同步。
   - 执行版本同步脚本更新 `docker-compose.release.yml` 的默认镜像 tag：
     ```bash
     python3 scripts/bump_compose_default.py docker-compose.release.yml DRAMACLAW_VERSION X.Y.Z
     ```
   - 同步更新 `.env.example`（`# DRAMACLAW_VERSION=X.Y.Z`）、`README.md` 以及中英文部署文档（`docs/zh/getting-started/quickstart.md`、`docs/en/getting-started/quickstart.md`、`docs/zh/guides/self-hosting.md`、`docs/en/guides/self-hosting.md`）中的版本示例。
   - Compose 默认版本必须在打 tag **之前**与应用版本一致，不依赖发版后再补 PR。

2. **本地发布前验证**：
   ```bash
   uv lock --check
   uv run pytest tests/test_docker_persistence_config.py tests/test_bump_compose_default.py
   uv run python scripts/check_ce_port_closure.py
   docker compose --env-file .env.example -f docker-compose.yml config --quiet
   docker compose --env-file .env.example -f docker-compose.release.yml config --quiet
   docker compose --env-file .env.example -f docker-compose.brainclaw-evidence.yml config --quiet
   bash -n scripts/start-ce.sh
   bash -n scripts/setup-hermes.sh
   ```
   若本次修改了前端或 Nginx 模板，还需验证前端构建与 Nginx 配置：
   ```bash
   (cd frontend && pnpm install --frozen-lockfile && pnpm build && pnpm test)
   docker build --target nginx-config-test --file frontend/Dockerfile frontend
   ```

3. **合入 `main` 并打 tag `vX.Y.Z`**（tag 前缀固定小写 `v`）：
   ```bash
   git tag vX.Y.Z && git push origin vX.Y.Z
   ```
   > ⚠️ **只打 tag 不会触发镜像发布**：`.github/workflows/release-images.yml` 的自动触发事件是 `release: [published]`（或手动 `workflow_dispatch`）。必须完成第 4 步。

4. **创建 GitHub Release**：
   先按下方「GitHub Release 页面结构」准备 `body.md`，再用 `gh` 发布：
   ```bash
   gh release create vX.Y.Z --title "vX.Y.Z" --notes-file body.md --generate-notes
   ```
   `--generate-notes` 会把自动生成的 What's Changed / New Contributors / Full Changelog 追加在 `body.md` 之后。

5. **核验双镜像成对发布结果**：
   - 确认 `.github/workflows/release-images.yml` 中 `prepare` → `backend` + `frontend` → `verify-and-publish` 全部成功。
   - 在工作流 Summary 中核对 `reelforge/reelforge:X.Y.Z` 与 `reelforge/reelforge-frontend:X.Y.Z` 的 digest、双架构（`linux/amd64` / `linux/arm64`）与 commit SHA 成对一致。
   - 若需要重建历史版本，可通过 `workflow_dispatch` 指定 `tag: vX.Y.Z` 并保持 `push_latest: false`，防止将 `latest` 回退到旧版。

## GitHub Release 页面结构（标准）

```markdown
# vX.Y.Z

## User-facing Highlights (zh)

- **功能标题**: 面向用户的一句话描述。

## User-facing Highlights (en)

- **Feature title**: One-line user-facing description.

## New Features
- 本次新增功能，逐条带 PR/issue 号，如 `- 新增 XXX (#40)`

## Bug Fixes
- 本次修复，逐条带 issue 号，如 `- 修复 XXX (#52)`

## Improvements
- 体验/性能改进（无则省略本节）

## Docker Images
- API: `reelforge/reelforge:X.Y.Z` (`linux/amd64`, `linux/arm64`)
- Frontend: `reelforge/reelforge-frontend:X.Y.Z` (`linux/amd64`, `linux/arm64`)

## What's Changed
（由 `--generate-notes` 或 GitHub "Generate release notes" 自动生成，不要手写）
```

要求：
- **New Features / Bug Fixes / Improvements** 按面向用户口吻精选撰写并附 PR/issue 编号，无内容则省略。
- **What's Changed** 统一由 GitHub 自动生成，保证 PR 列表、新贡献者和 Full Changelog 完整准确。
