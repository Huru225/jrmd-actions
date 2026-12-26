# jrmd-actions

《假人慢打》扩展包索引流水线：按 GitHub topic `jrmd-pack` 自动发现包仓库，读取 `pack.json`，只生成索引与收录状态。

本仓**只存信息**，不打包、不存 zip，也不发 Release；安装用的文件按包自己的声明走（仓库文件走 codeload 整仓快照，声明 `release_artifacts` 的走作者仓库的 Release 附件）。

[![deploy](https://img.shields.io/endpoint?url=https%3A%2F%2Fraw.githubusercontent.com%2FHuru225%2Fjrmd-actions%2Fmain%2Fbadge.json)](https://github.com/Huru225/jrmd-actions/actions)
[![packs](https://img.shields.io/endpoint?url=https%3A%2F%2Fraw.githubusercontent.com%2FHuru225%2Fjrmd-actions%2Fmain%2Fstatus%2Ftotal.json)](generated/packs.json)

- 包仓库只需打 topic `jrmd-pack`，包放在 `packs/<目录>/pack.json`
- 索引：`generated/packs.json`。**条目唯一标识是 `pack_key`（`<repo>:<包目录相对路径>`，如 `Huru225/jrmd-packs:packs/sfx_common`）**；`pack_id` 是 `pack.json` 的 `id`，只作元数据，允许不同仓库/目录重复（重复只打 WARN，不再中断构建）。条目带包目录哈希，客户端装完比对；包根 `.jrmdignore` 命中的文件不参与哈希与校验，语法类似 `.gitignore` 子集
- 分类索引：`generated/categories.json`（分类 -> 推荐安装父目录 / 包数 / 包列表；`packs` 列的是 `pack_key`；分类来自 manifest 的 `types`，缺省按 `runtime_kinds`、`provides` 槽位兜底）
- 收录状态：`status/<owner>__<repo>.json`，给包仓库 README 做徽章
- 流水线：`.github/workflows/catalog.yml`（本仓 push / 每 6 小时 / 手动）

包仓库徽章（把 `OWNER__REPO` 换成自己的）：

```markdown
[![indexed](https://img.shields.io/endpoint?url=https%3A%2F%2Fraw.githubusercontent.com%2FHuru225%2Fjrmd-actions%2Fmain%2Fstatus%2FOWNER__REPO.json)](https://github.com/Huru225/jrmd-actions)
```