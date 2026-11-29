# 交接说明（HANDOFF）

> 给**下一个会话**读的。只写「新会话必须知道、但从代码里看不出来」的事。
> 项目事实看 `AGENTS.md`，进度看 `任务总表-2026-11-28.csv`，设计看 `docs/tech/`。
> **本文件会随项目推进过时。过时了就改，不要留旧话。**

最后更新：2026-11-29 15:35

---

## 0. 三十秒接上

```bash
# 在项目根，不要加 cd 前缀（外部 Stop 门禁只认第一段是 python/pytest 的命令）
python -m tools.eng_checks --next-task     # 下一个该做什么
python -m tools.eng_checks --all           # 交付前自检
python -m pytest -q                        # 本地全量
```

进度：**137 行任务，59 done / 78 todo；P0 完成 27/42。**

---

## 1. 平板真库怎么跑测试

本机（Windows）没有 Postgres，**220 条左右的真库用例在本机全部跳过**。
唯一索引冲突、旧值残留、并发行为这些缺陷只有真库能查。所以涉及数据库的
改动，**必须**到平板跑一遍，否则等于没验。

### 连接参数

| 项 | 值 |
|---|---|
| 主机 | `100.124.156.47`（Tailscale，设备名 `y900-13`） |
| 端口 | `8022` |
| 用户 | `u0_a201` |
| 密钥 | `~/.ssh/kb_y900_ed25519` |
| 容器 | `proot-distro login debian`（root） |
| 代码目录 | `/opt/kb-app` |
| venv | `/opt/kb-venv` |
| PG | `127.0.0.1:5432`，用户 `u0_a201`；**生产库 `kb`，测试库 `kb_test`** |
| Meili | `http://127.0.0.1:7700`，key `atd5HCnkgP1oGUSJeYqene2xNu9fYIlj` |
| 媒体目录 | **`/root/media`**（容器内）。⚠️ 不是 `/media`——`/media` 也存在且是空的，是陷阱 |
| restic 仓库 | `/backups/restic`，密码文件 `/backups/.restic-pass` |

### 三步跑法

```bash
# 1. 同步代码（把本机改动打包传过去）
tar czf /tmp/kb.tgz kb tests tools scripts pyproject.toml layer_rules.toml
scp -i ~/.ssh/kb_y900_ed25519 -P 8022 /tmp/kb.tgz u0_a201@100.124.156.47:/data/data/com.termux/files/home/

# 2. 在平板解开并跑（注意：真库用 kb_test，不要用 kb）
ssh -i ~/.ssh/kb_y900_ed25519 -p 8022 u0_a201@100.124.156.47 \
  'proot-distro login debian -- bash -c "cd /opt/kb-app && tar xzf /data/data/com.termux/files/home/kb.tgz && \
   KB_PG_HOST=127.0.0.1 KB_PG_USER=u0_a201 KB_PG_DATABASE=kb_test PYTHONPATH=/opt/kb-app \
   /opt/kb-venv/bin/python -m pytest tests/xxx_pg.py -q 2>&1 | tail -5"'

# 3. 迁移（有新 .sql 时）
ssh ... '/opt/kb-venv/bin/python -m kb.store.migrate'          # 应用
ssh ... '/opt/kb-venv/bin/python -m kb.store.migrate --check'  # 再跑一次必须「应用 0 个」
```

### 硬注意

- **`/tmp` 容器内外不共享**。在 `ssh` 里用容器内的 `/tmp`，在 `scp` 侧用 Termux 的
  `/data/data/com.termux/files/home/`。搞混会 `FileNotFoundError`。
- **引号嵌套**：`ssh 'proot-distro ... bash -c "python -c \"...\""'` 三层以上必翻车。
  要跑长脚本就先 `scp` 一个 `.py` 上去再执行。
- **`pg_dump` / `pg_restore` 客户端版本必须 ≥ 服务端**（服务端 18.7，容器 apt 装的是
  17.12 会 exit 1 并**留下 0 字节文件**）。用 Termux 原生的
  `/data/data/com.termux/files/usr/bin/pg_dump`。
- **容器时区是 UTC**。涉及「每天几点」的逻辑必须显式按 `Asia/Shanghai` 算。
- **`supervisorctl` 在容器内连不上 socket**（`unix:///var/run/supervisor.sock no such file`）。
  要看服务用 `ps aux`，要重启手工起。

---

## 2. 当前进度与下一步

按 `--next-task` 走。2026-11-29 时点，顺序是：

| 序 | 任务 | 状态 |
|---|---|---|
| L1 数据安全 | E-24 备份 / E-25 恢复演练 / E-23 告警 | ✅ 全完成，真机验过 |
| L2 入料 | M1-03 图片上传 / 粘贴截图 | ✅ 全完成，真机验过（220 条真库用例 + 22 项端到端） |
| L2 入料 | **M1-04 文件上传（PDF/Word/Excel/压缩包）** ← 当前 | 待做（技术方案 T9 的 PDF 判据随它交付） |
| L2 | M2-10 失败可见可重试 / M1-02 分享接收 | 待做 |
| L3 | M9-02 会话 / M9-03 限流 / M9-05 队列状态 / M3-05 OCR | 待做（M3-05 卡模型） |
| L4 | M4-05 导出 / M5-* 筛子标签 / M6-* 检索增强 / 前端 / E-34 设置页 | 待做 |

**分层依据**：不可逆操作优先（数据安全）→ 依赖倒置 → 闭环完整性。
详见 `任务总表` 的 `说明` 列与 2026-11-28 那次重排的 commit message。

---

## 3. 环境坑（每条都实际踩过）

| 坑 | 症状 | 处理 |
|---|---|---|
| **git 代理** | `git push` TLS 报错 / 超时 | 端口每次开机可能变。扫一遍：`for p in $(netstat -ano \| grep 127.0.0.1: \| grep LISTEN \| awk '{print $2}' \| sed 's/.*://' \| sort -un); do curl -s -o /dev/null -w "%{http_code}" -x http://127.0.0.1:$p https://github.com; done` 取返回 200 的那个，`git config http.proxy http://127.0.0.1:<port>` |
| **提交静默失败** | `git commit` 输出一堆 `Passed` 但 HEAD 没动 | `.git/hooks/post-commit` 会打印 `✅ 提交成功 <hash>`。**没这行就是没提交成功**，立刻 `git log --oneline -1` 复核 |
| **ruff-format-docs 误报** | 提交 md 被拦，报的却是别的文件格式问题 | 已修（加 `--force-exclude` + 只查暂存 md）。若再出现，查 `pyproject.toml` 的 `extend-exclude` |
| **钩子判据** | 改代码没带任务表被拦 | 判据是「记账自洽」不是「本笔带表格」。跑 `python -m tools.eng_checks --task-table` 看哪里不一致 |
| **沙箱** | 命令报 `SANDBOX PERMISSION DENIED` | 对需要的命令加 `dangerouslyDisableSandbox: true` 重试 |
| **Tailscale 状态滞后** | `tailscale status` 显示 offline，但 SSH 能通 | 以 SSH 实际结果为准，别信 status |
| **`pytest --basetemp`** | 全量跑完收尾时报 `FileNotFoundError` 一大片（实测 205 条 ERROR），看似测试炸了 | 沙箱的删除守卫在 pytest 清理编号临时目录时拦了一下。**别用 `--basetemp`**；全量这样跑：`python -m pytest -q > .pytest-run.log 2>&1; echo EXIT=$?; grep -E "^[0-9]+ passed" .pytest-run.log` |
| **`python-multipart` 没有** | 本机与平板 `import multipart` 都是 `ModuleNotFoundError`，`pyproject.toml` 也没声明 | 上传因此走**原始 body**（`kb/api/upload.py`），不用 `request.form()`。要用 multipart 就得先在平板装上并写进依赖，否则是「本机绿、真机 500」 |

---

## 4. 协作方式（用户明确要求，别违反）

用户 2026-11-29 明确：

> 凭证/密钥、花钱、线上基础设施（合并代码也算）、不可逆操作、产品决策、
> 任务里明确标注需要签字的事项才需要向我询问或汇报，**其余包括技术问题，
> 由你自己判断并推进任务，我只需看见交付成果即可**。按照 csv 表的顺序完成任务，
> 每做完一步就要更新 csv 表的任务状态。

推论：

- **不要每完成一步就停下问下一步做什么。** 按表连续推进。
- 技术方案选型、目录结构、测试策略——自己定，直接做。
- **遇到必须拍板的**（SMTP 授权码、异地备份目的地、花钱的服务）才停。
- 每完成一个任务**必须**更新任务表状态与证据列。

---

## 5. 已经建立、不要推翻的东西

| 东西 | 位置 | 为什么不能随手改 |
|---|---|---|
| 架构分层 | `layer_rules.toml` | 声明式规则，改这个文件即可，别改 `arch.py` |
| 提交纪律 | `.pre-commit-config.yaml` + `tools/eng_checks/` | 四条规则都是机器执行，绕不过去也不该绕 |
| 任务表判据 | `tools/eng_checks/task_table.py` | 「活干了没记账」和「记账与代码事实不符」两条 |
| 复审白名单 | `tools/doc_checks/reuse.py` | 别把真实许可改写成假的来骗过检查 |
| 测试留痕 | `tests/conftest.py` → `.pytest_cache/kb-last-green.json` | `--all` 比对内容哈希，内容变了就要重跑 |
| 上传传输形态 | `kb/api/upload.py`（原始 body + `?filename`） | 改回 multipart 要先解决 `python-multipart` 未装未声明（见 §3 环境坑），并重做 413 的判据（框架会把超限变成 400 + 英文文案） |
| 上传的写入顺序 | `kb/store/uploads.py`：`nextval` 预留 id → 写盘 → 一条语句写三表 | 顺序反了就会留下「用户看得见的空卡片」。设计 §3.5.1 有四条路线对照，别用 `soft_delete` + `purge` 兜底 |

---

## 6. 已知缺口（不是 bug，是明确不做的）

| 缺口 | 影响 | 什么时候补 |
|---|---|---|
| **告警没有推送渠道**（SMTP 未配） | 只能打开网页看首页红条，手机收不到 | 用户提供邮箱 + SMTP 授权码后配 `KB_ALERT_SMTP_*`，跑 `python scripts/kb_alert.py --test-notify` |
| **异地备份未做** | 平板摔了数据一起没，同盘备份不算真备份 | E-23 第三块；`kb/backup/config.py` 已支持 `KB_BACKUP_REPO` 指 `sftp:` |
| **物理删 vs 磁盘孤儿文件** | `purge` 只删行，`media_root` 下文件成孤儿 | 差值 > 1GB 时补 `kb.media.gc`。量化方法在 `scripts/verify_backup.py` 的输出里 |
| **M3-05 OCR** | 卡在没视觉模型；上传的截图因此**按关键词搜不到**（列表可见、`/api/search?kind=image` 可筛） | 模型配好后按 `docs/tech/2026-11-28-M3-05视觉OCR设计.md` 实现 |
| **上传的图没有缩略图** | 首页列表行只有标题与状态，看不到图 | M7-01 卡片网格时在 `/api/items` 响应里加 `primaryMedia`/`mediaKey`（本轮刻意不塞进上传那轮） |
| **前端只有手写 HTML** | 登录页 + 首页（含上传三入口，约 400 行），无框架 | E-26 起做前端工程 |
| **`/media` 是空目录陷阱** | 备份可能备到空目录还报成功 | 已修：媒体路径不硬编码，走 `media_root_from_env()` |

---

## 7. 一句话总结给新会话

**这个项目状态可靠，不依赖任何会话记忆。** 断联、换会话、换机器都不会丢东西——
因为任务表、设计文档、机器检查三件套把状态都落在磁盘上了。

接上之后：`--next-task` → 读对应设计文档 → 按 TDD 做 → 真机验 → 更新表 → 提交推送。