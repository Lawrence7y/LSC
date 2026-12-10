# `tools/platform_acceptance/` —— 平台控制面验收 CLI（开发/运维用，不进安装包）

`platform_acceptance.py` 从 `scripts/` 移到这里（S-04）。理由：它是**唯一**一个
「只有开发者手动跑」的验收入口，而它依赖的验收引擎 `lsc/platforms/acceptance.py`
**是产品运行时依赖** —— 设置页的「平台凭证 Cookie → 一键自检」会经
`python-backend/handlers/selfcheck_handlers.py` → WS `run_platform_self_check`
→ `run_acceptance()` 调用同一份引擎（`record_dir=""` + `recording=False` +
`preview=False` 的无副作用档）。所以：

- **引擎留在 `lsc/platforms/acceptance.py`**（打包进 `lsc/`，自检功能依赖它）；
- **只有这个 CLI 移出运行时目录**，不再随 `scripts/` 进安装包。

## 用法

在**仓库根目录**执行（脚本自身会把仓库根插到 `sys.path`）：

```powershell
# 控制面验收（resolve → probe → lease），不录制不落盘
python tools/platform_acceptance/platform_acceptance.py --url https://live.example/room

# 带录制/预览的生命周期验收（显式 opt-in）
python tools/platform_acceptance/platform_acceptance.py --url https://live.example/room `
    --record-dir ./acceptance-output --duration 60 --preview

# 多目标批量 + 并发
python tools/platform_acceptance/platform_acceptance.py --url https://live.example/a `
    --url https://live.example/b --parallel 2 --duration 7200 `
    --record-dir ./acceptance-output --preview

# 三阶段生命周期验证套件
python tools/platform_acceptance/platform_acceptance.py --url https://live.example/room `
    --verification-suite --record-dir ./acceptance-output
```

命令**不会**打印 Cookie 或带签名的流地址（报告统一走 `lsc/platforms/redaction.py`）。

## 测试

`tests/test_platform_acceptance.py` 里有 3 条用例覆盖本 CLI 的参数互斥规则。
它们按**文件路径**用 `importlib` 加载本脚本，而不是 `from tools.platform_acceptance import ...`：
部分开发机的 site-packages 里存在一个同名顶层包 `tools`，`import tools` 会解析到它。

## 运行时引用检查

```
$ rg -n 'platform_acceptance' lsc python-backend scripts tests lsc-electron/electron
python-backend\handlers\selfcheck_handlers.py:4:  ... 但它**只能由开发者跑 `tools/platform_acceptance/platform_acceptance.py` 触达**
tests\test_platform_acceptance.py:28-44:  按路径加载本脚本的 3 条 CLI 用例
```

即：**没有任何 `import` 指向它**（`selfcheck_handlers.py` 那处是文档字符串里的路径说明）。
运行时真正被产品依赖的是引擎 `lsc/platforms/acceptance.py`，它留在原地并随 `lsc/` 进包。
