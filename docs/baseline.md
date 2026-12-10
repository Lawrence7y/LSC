# LSC 测试基线与阶段复测

> 对应《LSC 优化计划与清单》**PR-0.4**（第 1 节「基线」）。本文件只记录**本机实测**的数字；
> 凡未测到的一律写「未测」并说明原因，不做推测、不用计划书里的数字冒充实测。
> 后续每个阶段结束时更新本表，用于判断「是否真的变好了」。

## 0. 测量环境与口径

| 项 | 值 |
|---|---|
| 测量时间 | 2026-10-19 09:40–09:55（Asia/Shanghai） |
| 仓库 | `D:\Project\直播切片多人` |
| 分支 / HEAD | `sync/local-vs-github-20261018` / `978a0370` |
| 操作系统 | Windows |
| Python | 3.12.10（系统解释器，无 venv） |
| Node / npm | v22.22.2 / 10.9.7 |
| ffmpeg | 8.1.1-full_build-www.gyan.dev（在 PATH 中） |
| ruff | 0.15.16（与 `ci.yml` 的 pin、`.pre-commit-config.yaml` 的 rev 一致） |
| radon / pytest / pytest-cov | 6.0.1 / 8.3.4 / 7.1.0 |
| numpy / psutil | 2.4.6 / 7.2.2 |
| npm registry | `https://registry.npmmirror.com`（默认） |

> ⚠️ **工作区并发写入**：测量期间有多个成员在改同一工作区（`shared_ingest.py`、
> `timeline_service.py`、`timeline_handlers.py`、`Workbench/index.tsx`、`index.test.tsx`、
> `pyproject.toml`、`CLAUDE.md` 等处于 modified 状态）。凡受此影响的行，下表都单独标注了
> 「工作区」与「干净 HEAD」两个口径。

---

## 1. 主导基线表

| # | 项 | 本机实测 | 来源 |
|---|---|---|---|
| 1 | pytest（全量） | **2,415 passed / 0 failed**，103.32s | **Lead 实测**（本轮改动全部落地后，见 §3.1） |
| 2 | pytest（子集，9 个文件） | **203 passed**，21.75s | 本次实测 |
| 3 | Python 覆盖率（子集口径） | **14%**（29,777 语句 / 25,488 未覆盖） | 本次实测，**不可与全量口径比较** |
| 4 | vitest | **46 个文件 / 582 个用例全过**（exit 0） | **Lead 实测**（改动后重跑，见 §3.1） |
| 5 | `tsc --noEmit`（renderer） | **0 错误**（exit 0） | 本次实测（干净 HEAD 与收尾时的当前工作区均为 0） |
| 6 | `tsc --noEmit -p tsconfig.electron.json` | **0 错误**（exit 0） | 本次实测（干净 HEAD） |
| 7 | `ruff check .` | **0 错误** | 本次实测（干净 HEAD 与收尾时的当前工作区均为 0） |
| 8 | `npm install --package-lock-only --ignore-scripts` | exit 0，`up to date in 1s`，锁文件 SHA256 **未变** | 本次实测 |
| 9 | `npm ci --dry-run` | **exit 0** | 本次实测 |
| 10 | 真实 `npm ci`（脱离仓库执行） | **exit 0**，`added 615 packages in 23s` | 本次实测 |
| 11 | `npm audit`（全量，官方源） | **30** 个：critical **5** / high **17** / moderate **8** | 本次实测 |
| 12 | `npm audit --omit=dev`（官方源） | **2** 个：moderate 2 / high 0 / critical 0 | 本次实测 |
| 13 | `room_handler.py` 行数 | **11,058**（HEAD）→ 本轮删除死副本后约 10,700 | 本次实测（HEAD 干净） |
| 14 | `register_room_handlers()` 行数 / 圈复杂度 | **6,291** 行（4767–11057）/ CC **3** | 本次实测 |
| 15 | `_continuous_analysis_loop()` 行数 / 圈复杂度 | **2,191** 行（8618–10808）/ CC **521** | 本次实测 |
| 16 | `room_handler.py` 最大圈复杂度 | **521** | 本次实测（302 个函数逐个测，含嵌套） |
| 17 | `Workbench/index.tsx` 行数 | HEAD **5,164**；工作区 **5,203** | 本次实测 |

### 计划书 §9 的验收指标：本轮未测的部分

| 指标 | 状态 | 为什么未测 / 怎么补 |
|---|---|---|
| 干净环境首次启动到可用 | 未测 | 需要干净虚拟机 / 容器，属打包验收（S-02、BUG-13） |
| POSIX 预览稳定性 ≥30 分钟 | 未测 | 需要 Linux + 两路测试流 + 30 分钟真机预览（手册 §6.4） |
| 先对齐后录制再切片 | 未测 | 需要 Electron 全流程真机 E2E（手册 §6） |
| 同组切片残余偏移（目标 ≤100 ms） | 未测 | 需要真机录制并导出同组切片，再跑 `python tools/e2e/measure_clip_offset.py` |
| 对齐误差（已知偏移测试流） | 未测 | 需要 `python tools/e2e/make_test_streams.py` + 预览「一键对齐」 |
| 2 路预览 CPU / 默认录制 CPU | 未测 | 需要真机运行并用 `python tools/e2e/sample_cpu.py` 采样 |

> 上述 E2E 项的历史值（来自原分析报告，**非本机实测**）：同组切片残余偏移 **+1.463 s**、
> 对齐误差 **87–171 ms**、2 路预览 CPU **约 87%**、无 N 卡录制 CPU **约 27–34%/路**。
> 这些数字**未经本次复测**，只作为「优化前参照」，不得当作本机基线引用。

---

## 3.1 本轮改动全部落地后的终态复测（Lead）

以下是**所有并行改动合并到同一工作区之后**的最终门禁结果，用于替代 §1 中标「未测 / 未复测」的两行：

| 项 | 结果 | 命令 |
|---|---|---|
| pytest（全量） | **2,424 passed, 0 failed**，120.52s | `python -m pytest -q`（`QT_QPA_PLATFORM=offscreen`） |
| vitest | **51 files / 637 tests passed**，exit **0** | `cd lsc-electron && npx vitest run` |
| `tsc --noEmit`（renderer） | **exit 0** | `cd lsc-electron && npx tsc --noEmit` |
| `tsc --noEmit -p tsconfig.electron.json` | **exit 0** | 同上加 `-p` |
| `ruff check . --no-cache` | **All checks passed!** | 仓库根 |
| `mypy --show-error-codes` | **Success: no issues found in 102 source files**，exit 0 | 仓库根（少 3 个 = S-05 移出的调试脚本） |
| `npm ci --dry-run` | **exit 0** | `cd lsc-electron` |

### ⚠️ 测量陷阱：不要设 `PYTHONIOENCODING=utf-8` 再跑全量 pytest

首次全量跑出 `3 failed, 2412 passed`，失败全部是
`tests/test_verify_live_session_selfcheck.py` 的三条。**这不是产品缺陷，是测量方法错误**：

- 该文件用 `subprocess.run(..., capture_output=True)` 捕获**子进程**的 stdout，而子进程在 Windows 上
  按 **GBK** 写管道；测试进程若被 `PYTHONIOENCODING=utf-8` 影响，读取侧按 UTF-8 解码 ⇒
  `UnicodeDecodeError: 'gbk' codec can't decode byte 0xa1`，`proc.stdout` 变成 `None` ⇒
  `TypeError: argument of type 'NoneType' is not iterable`。
- 去掉该环境变量后同一命令 **3 passed**，全量 **2,415 passed**。

结论：跑全量 pytest 时**不要**设置 `PYTHONIOENCODING`（只跑单个文件、需要中文输出时再设）。

### ⚠️ vitest 偶发 unhandled error（非回归）

首次全量 vitest 报 `Tests 582 passed (582)` 但同时有 `Errors 1 error`、进程 exit 1：
`TypeError: Cannot read properties of undefined (reading 'OPEN')` 出现在
`src/services/websocket.ts:211`，由**重连定时器在测试文件 teardown 之后触发**导致（`WebSocket` 全局已被卸载）。
- `src/services/websocket.ts` **本轮未被任何成员修改**（`git status` 可证）；
- 单独跑 `websocket.test.ts` + `websocket.behavior.test.ts` → **30 passed, exit 0**；
- 全量重跑 → **582 passed, exit 0**。

结论：**既有测试基建的时序脆弱点**（重连定时器未在 teardown 前清理），不是本轮引入，也不影响用例结论；
但它会让 CI 偶发变红。建议单独一条：在 `websocket.test.ts` 的 `afterEach` 里显式
`client.disconnect()` / 清 `reconnectTimer`，或给该用例加 `vi.useFakeTimers()`。


---

## 2. 逐项命令与真实输出

### 2.1 pytest（子集）与覆盖率

全量 pytest 按分工由 Lead 统一运行，此处只跑一个有界子集并**显式标注口径**：

```powershell
python -m pytest -q tests/test_core_models.py tests/test_utils.py tests/test_config.py `
  tests/test_persistence.py tests/test_audio_aligner.py tests/test_runtime_health.py `
  tests/test_process_launcher.py tests/test_preview_backpressure_watchdog.py `
  tests/test_orchestrator.py --cov=lsc --cov=python-backend --cov-report=term
```

输出（尾部）：

```
python-backend\handlers\room_handler.py           5628   5263     6%
python-backend\persistence.py                      304    135    56%
python-backend\server.py                           436    436     0%
--------------------------------------------------------------------
TOTAL                                            29777  25488    14%
203 passed in 21.75s
```

> **口径警告**：14% 是「9 个测试文件」的口径，绝大多数模块（`server.py`、`handlers/*`、
> `main.py`）在这些用例里根本没被导入，所以显示 0%。计划书里的 **61.5%**（`--cov=lsc
> --cov=python-backend` 全量）与本数字**不可比**。要拿到可比数字，必须等 Lead 的全量 pytest。

### 2.2 tsc --noEmit

当前工作区的 renderer 工程有 **4 个错误，全部落在他人正在编辑的
`src/pages/Workbench/index.test.tsx`**（TS6133/TS6196：`act`/`fireEvent`/`within`/
`TimelineContext` 声明未使用）。为区分「HEAD 本来怎样」与「在途改动造成什么」，
另外用 `git archive HEAD` 导出一份**干净 HEAD 树**（再用目录 junction 指向仓库现成的
`node_modules`，未修改仓库任何文件）复测：

```powershell
# 干净 HEAD 树
git archive HEAD | tar -x -C $env:TEMP\lsc-head-check
New-Item -ItemType Junction -Path $env:TEMP\lsc-head-check\lsc-electron\node_modules `
  -Target D:\Project\直播切片多人\lsc-electron\node_modules
cd $env:TEMP\lsc-head-check\lsc-electron
npx tsc --noEmit                                 # exit 0，无输出
npx tsc --noEmit --project tsconfig.electron.json  # exit 0，无输出
```

| 口径 | renderer (`tsconfig.json`) | 主进程 (`tsconfig.electron.json`) |
|---|---|---|
| **干净 HEAD** | **0 错误** | **0 错误** |
| 当前工作区（测量中段） | 4 错误（`index.test.tsx`，他人编辑中） | 0 错误 |
| 当前工作区（收尾复查，09:57） | **0 错误** | **0 错误** |

> 中段那 4 条错误在收尾复查时已被对应成员修掉（`index.test.tsx` 仍处于 modified，但已不再报错）。

### 2.3 ruff

```powershell
ruff check .
```

| 口径 | 结果 |
|---|---|
| 干净 HEAD（CI 等价） | **0 错误** —— `All checks passed!` |
| 当前工作区（测量中段） | **1 错误**：`UP037` @ `python-backend/handlers/timeline_handlers.py:50`（他人编辑中） |
| 当前工作区（收尾复查，09:57） | **0 错误** —— `All checks passed!` |
| `ruff check tools/e2e`（本次新增） | **0 错误** |

> 中段那 1 条 `UP037` 在收尾复查时已被对应成员修掉。

> **测量方法学备注（一个容易踩的坑）**：直接在 `git archive` 出来的树里跑 ruff 会多报
> 2 个错误（`scripts/valorant_vision/_eval_live_part2_435345554204.py` 的 I001/B905），
> 因为该文件被 `.gitignore` 的 `_*` 规则命中
> （`git check-ignore --no-index` 可证），而 **ruff 只在 git 仓库内才套用 `.gitignore`**
> （`ignore` crate 的 `require_git` 默认开启）。给导出树 `git init` 后即回到 `All checks
> passed!`——这也正是 CI 的形态。结论：**HEAD 的 ruff 基线是 0 错误**，上面那 2 个是导出
> 方式的产物，不是仓库问题。

### 2.4 npm：锁文件一致性

```powershell
cd lsc-electron
npm install --package-lock-only --ignore-scripts   # exit 0，"up to date in 1s"
npm ci --dry-run                                   # exit 0
```

- `package-lock.json` 的 SHA256 在改动前后**都是**
  `AF1BD5BD67D620621CC68091261F19FAF2476B33D8DD17F45BD9AEBBD3DE1347`（未变）。
- `npm ci --dry-run` 尾部：`added 12 packages, and changed 26 packages in 1s`
  （这些是相对**本地 pnpm 装的 node_modules** 的差异，说明 npm 与 pnpm 解析出的树确实不同）。
- **验收信号有效性已验证**：故意在 `package.json` 里加一个锁文件里没有的真依赖
  （`is-number@^7.0.0`）后，`npm ci --dry-run` 报
  `EUSAGE ... Missing: is-number@7.0.0 from lock file`。即这条检查不是空过。

**真实 `npm ci`**（在 `%TEMP%` 的临时副本里执行，未触碰仓库的 `node_modules`）：

```
added 615 packages in 23s
```

并且在同一棵真实 npm 树上 `npx tsc --noEmit` 也是 **exit 0** —— 说明锁文件解析出的依赖树
能装、能通过类型检查（Electron/sharp 的原生二进制因 `--ignore-scripts` 未下载，不影响
`tsc`）。

### 2.5 npm audit

**默认镜像跑不通**（这是本机环境的真实情况，不是仓库问题）：

```
npm warn audit 404 Not Found - POST https://registry.npmmirror.com/-/npm/v1/security/audits/quick
  - [NOT_IMPLEMENTED] /-/npm/v1/security/* not implemented yet
```

改用官方源即可（可复现）：

```powershell
npm audit --registry=https://registry.npmjs.org/ --json
npm audit --omit=dev --registry=https://registry.npmjs.org/ --json
```

| 口径 | info | low | moderate | high | critical | **total** |
|---|---|---|---|---|---|---|
| 全量（prod+dev） | 0 | 0 | 8 | **17** | **5** | **30** |
| `--omit=dev`（仅运行时依赖） | 0 | 0 | 2 | 0 | 0 | **2** |

依赖计数：`prod 82 / dev 534 / optional 21 / peer 39 / total 615`。

全量口径与计划书基线（30 个：critical 5 / high 17 / moderate 8）**完全一致**——本机可复现。
critical / high 的直接依赖：

| 包 | 级别 | 直接依赖 | 修复版本 |
|---|---|---|---|
| `@vitest/coverage-v8` | critical | 是 | `@vitest/coverage-v8@5.0.5`（major） |
| `vitest` | critical | 是 | `vitest@5.0.5`（major） |
| `happy-dom` | critical | 是 | `happy-dom@21.0.3`（major） |
| `electron` | high | 是 | `electron@44.9.0`（major） |
| `electron-builder` | high | 是 | `electron-builder@26.15.3`（major） |
| `vite` | high | 是 | `vite@8.3.4`（major） |
| `sharp` | high | 是 | `sharp@0.35.5`（major） |

其余 high/critical 都是上述包的传递依赖（`tar`、`tinypool`、`app-builder-lib`、
`builder-util*`、`dmg-builder`、`electron-publish`、`extract-zip`、`@xmldom/xmldom`、
`brace-expansion`、`http-cache-semantics`、`js-yaml`、`nanoid`、`source-map-js` 等）。
**运行时依赖侧只剩 2 个 moderate**（`react-router` / `react-router-dom` 的开放重定向），
其余都在开发依赖里 —— 与计划书 §3 的判断（「critical 都在开发依赖」）一致。

### 2.6 代码规模与复杂度

行数用 `len(text.splitlines())` 口径（等价 `wc -l`）；函数长度用 `ast` 的
`end_lineno - lineno + 1`；复杂度用 radon。

```python
import ast
from pathlib import Path
from radon.complexity import cc_visit_ast
src = Path("python-backend/handlers/room_handler.py").read_text(encoding="utf-8")
tree = ast.parse(src)
# 对每个 FunctionDef/AsyncFunctionDef 单独 cc_visit_ast，含嵌套函数
```

| 对象 | 行数 | 圈复杂度 |
|---|---|---|
| `python-backend/handlers/room_handler.py` | 11,058 | 文件内最大 521 |
| `register_room_handlers()`（4767–11057） | 6,291 | 3 |
| `_continuous_analysis_loop()`（8618–10808） | 2,191 | **521** |
| `_continuous_valorant_worker()`（7733） | 885 | 93 |
| `_handle_mse_preview()`（6358） | 883 | 87 |
| `_build_continuous_status_payload()`（2876） | — | 81 |
| `lsc-electron/src/pages/Workbench/index.tsx` | HEAD 5,164 / 工作区 5,203 | — |

> **两个必须记住的测量陷阱**：
> 1. `_continuous_analysis_loop()` 是 `register_room_handlers()` **内部的嵌套函数**。
>    `radon cc` 的默认输出（`cc_visit`）**不展开嵌套函数**，所以它只报
>    `register_room_handlers - A (3)`，看上去「最大复杂度只有 3」——这是假象。
>    必须对目标节点单独跑 `cc_visit_ast` 才拿到真实的 **521**。
> 2. `register_room_handlers()` 自身 CC 只有 3，不代表它简单：它有 6,291 行，分支几乎全在
>    它内部定义的嵌套闭包里。评估「最大函数」时应同时看行数与「含嵌套的子树复杂度」。

全文件 302 个函数（含嵌套）的复杂度前四：`_continuous_analysis_loop` 521、
`_continuous_valorant_worker` 93、`_handle_mse_preview` 87、
`_build_continuous_status_payload` 81。

### 2.7 对照计划书 §1 基线

| 项 | 计划书（Linux / Py3.13 @ `dbeb707`） | 本机（Windows / Py3.12 @ `978a0370`） |
|---|---|---|
| `tsc --noEmit` | 0 错误 | **0 错误**（一致） |
| `npm ci` | 失败（锁文件不同步 + 两套锁） | **通过**（锁文件本就同步；双锁文件已删，见 PR-0.1） |
| npm audit | 30（5/17/8） | **30（5/17/8）**（一致） |
| `room_handler.py` | 10,961 行 | **11,058** 行（+97） |
| `register_room_handlers()` | 6,366 行 | **6,291** 行（−75） |
| `_continuous_analysis_loop()` | 2,176 行 / CC 517 | **2,191** 行 / CC **521** |
| `Workbench/index.tsx` | 5,233 行 | **5,164**（HEAD）/ 5,203（工作区） |
| vitest | 26 文件 / 255 用例（CI 未跑） | **44 文件 / 557 用例**（Lead 实测） |
| Python 覆盖率 | 61.5%（全量） | **未测**（全量）；子集口径 14% |
| ruff | 15 条轻微问题（版本未锁） | **0 条**（HEAD，ruff 已锁 0.15.16） |

---

## 3. 未测项与原因（不做推测）

| 未测项 | 原因 |
|---|---|
| pytest 全量 | 按本轮分工约束「不要跑全量 pytest」，由 Lead 在执行末尾统一运行；子集见 §2.1 |
| vitest 全量 | 同上（约束「不要跑全量 vitest」）；表中 44/557 为 Lead 实测值 |
| Python 覆盖率（全量 61.5% 口径） | 依赖全量 pytest，未跑 |
| 预览稳定性 / 对齐误差 / CPU / 残余偏移等 E2E 指标 | 需要真机端到端流程（Electron + 本地测试流 + 录制导出），本轮为「安全网」阶段，未安排 |
| `npm audit` 走默认镜像 | 本机默认 registry `registry.npmmirror.com` 未实现 audit 端点（404 NOT_IMPLEMENTED）；用官方源可跑通 |

---

## 4. 测量过程中发现、需要 Lead 留意的三件事

1. **CI 的两条前端/后端门禁在工作区并发编辑期间会短暂变红**（这是协作期的正常现象，但要盯住）：
   - 中段实测 `tsc --noEmit` 在 `lsc-electron/src/pages/Workbench/index.test.tsx` 报 4 条
     TS6133/TS6196（`act`/`fireEvent`/`within`/`TimelineContext` 未使用）；
   - 中段实测 `ruff check .` 在 `python-backend/handlers/timeline_handlers.py:50` 报 `UP037`。
   两条在收尾复查时**均已被对应成员修掉**（> 现在都是 0 错误）。留此记录的原因是：
   干净 HEAD 本来都是 0 错误，**任何一次性让它们变红的在途改动都会让 CI 红**，
   合入前请用 `docs/baseline.md` §5 的四条命令自查。
2. **`npm audit` 默认跑不通**：本机 registry 是 npmmirror，不支持 audit 端点（404 NOT_IMPLEMENTED）。
   若要把 audit 做成门禁（计划 §9 的 `npm audit --omit=dev` high/critical = 0），
   CI/脚本里必须显式指定 `--registry=https://registry.npmjs.org/`，否则会得到 404 而不是漏洞数。
3. **本地 `node_modules` 仍是 pnpm 布局**：PR-0.1 只删了 pnpm 锁文件，没有重装依赖
   （按约束「绝对不要跑 npm ci / npm install」）。因此**本机 vitest/tsc 的结果来自 pnpm 树，
   而 CI 的 `npm ci` 会用 `package-lock.json` 解析出不同的次版本**（实测差异：
   `typescript 5.3.3→5.9.3`、`react 18.2.0→18.3.1`、`vite 5.0.8→5.4.21` 等 26 个包）。
   已在临时目录真实跑通 `npm ci` + `tsc`（均 exit 0），说明 npm 树本身可用；
   但**「本地绿 = CI 绿」要等一次真正的 npm 安装后才能确认**。

   **负责人决策（2026-10-19）**：**本轮不在仓库内真跑 `npm ci`**。理由是仓库内执行会把 pnpm 树
   换成 npm 树（26 个次版本变化），若 vitest 因版本差异变红，本轮已没有干净窗口可回退。
   临时目录的 `npm ci`（615 包，且同树 `tsc --noEmit` exit 0）作为**已临时验证**的替代证据。
   **遗留风险（显式接受）**：仓库 `node_modules` 与 `package-lock.json` 解析出的树不一致；
   **两者冲突时，以 CI 的 `npm ci` 结果为准**。若后续要消除该风险，做法是安排独占窗口执行
   `cd lsc-electron && npm ci` 后重跑 vitest，并把结果追加到本节。

---

## 2026-11-28 阶段复测

Windows 起点为 2,424 项 Python 测试通过。WSL Ubuntu 上用 Python 3.12.15 验证 POSIX 非阻塞管道回归，8 项通过。Windows 隔离前端副本使用由 `package-lock.json` 安装的 615 个包。阶段 2 的验收和日志链接见 [续做记录](execution-report-20261128.md)。

## 5. 复现方式

```powershell
# 门禁四件套（与 CI 同源）
cd lsc-electron; npx tsc --noEmit; npx tsc --noEmit --project tsconfig.electron.json
cd ..; ruff check .
$env:LSC_DEV_ALLOW_PRIVATE_URLS="1"   # 跑 E2E 时需要（见 tools/e2e/README.md）

# 基线测量：函数行数（ast 口径，注意 _continuous_analysis_loop 是嵌套函数）
python -c "import ast,pathlib; t=ast.parse(pathlib.Path('python-backend/handlers/room_handler.py').read_text(encoding='utf-8')); [print(n.name, n.end_lineno-n.lineno+1) for n in ast.walk(t) if isinstance(n,(ast.FunctionDef,ast.AsyncFunctionDef)) and n.name in ('register_room_handlers','_continuous_analysis_loop')]"

# 基线测量：圈复杂度（radon 默认不展开嵌套函数，必须逐节点 cc_visit_ast）
python -c "import ast,pathlib; from radon.complexity import cc_visit_ast; t=ast.parse(pathlib.Path('python-backend/handlers/room_handler.py').read_text(encoding='utf-8')); [print(b.complexity, b.name) for n in ast.walk(t) if isinstance(n,(ast.FunctionDef,ast.AsyncFunctionDef)) and n.name=='_continuous_analysis_loop' for b in [cc_visit_ast(ast.Module(body=[n], type_ignores=[]))[0]]]"
```
