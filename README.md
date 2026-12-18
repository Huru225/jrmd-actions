# jrmd-actions

《假人慢打》扩展包自动构建：按 GitHub topic `jrmd-pack` 搜索包仓库，读取 `pack.json`，打确定性 zip、发布 Release、生成快照并更新构建徽章。

[![deploy](https://img.shields.io/endpoint?url=https%3A%2F%2Fraw.githubusercontent.com%2FHuru225%2Fjrmd-actions%2Fmain%2Fbadge.json)](https://github.com/Huru225/jrmd-actions/actions)

- 包仓库只需打 topic `jrmd-pack`：`packs/<目录>/pack.json`
- 快照：`https://raw.githubusercontent.com/Huru225/jrmd-actions/main/generated/packs.json`
- 流水线：`.github/workflows/catalog.yml`（本仓 push / 每 6 小时 / 手动）