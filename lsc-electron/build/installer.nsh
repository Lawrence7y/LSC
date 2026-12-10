; 复制完主程序后，在安装向导中下载运行时依赖。
; 依赖写入当前用户的 AppData，不需要管理员权限，也不会污染系统 Python。
; 若安装包内置了完整依赖（自包含构建），则跳过联网安装。
;
; 2026-12-10 事故：这段逻辑此前在依赖安装失败时直接 `Abort` —— 安装器于是把整个
; 安装回滚，用户看到「安装阶段报错、装不上」。而应用本身就带依赖安装界面
; （SplashScreen）+ 降级模式，安装阶段完全没必要当唯一防线。现在改为「警告 +
; 继续安装」：装得上、能启动、缺的依赖由应用内流程补齐。

!include "LogicLib.nsh"

!macro customInstall
  ${If} ${FileExists} "$INSTDIR\resources\python-packages\numpy"
    DetailPrint "检测到内置运行依赖，跳过联网安装。"
  ${Else}
    ; 薄包兜底路径。先确认脚本自身可执行所需的两个前提都在，避免拿空路径去跑
    ; PowerShell（那种失败没有任何可读信息，只会看到退出码）。
    ${IfNot} ${FileExists} "$INSTDIR\resources\python\python.exe"
      DetailPrint "安装包未内置 Python 运行时，跳过安装阶段的依赖安装。"
      DetailPrint "首次启动时应用会提示安装运行依赖（需要联网）。"
    ${ElseIfNot} ${FileExists} "$INSTDIR\resources\uv\uv.exe"
      DetailPrint "安装包未内置 uv 依赖安装器，跳过安装阶段的依赖安装。"
      DetailPrint "首次启动时应用会提示安装运行依赖（需要联网）。"
    ${Else}
      DetailPrint "正在下载并安装 LSC 运行依赖，请保持网络连接..."
      DetailPrint "首次安装需要下载 Python 库和 FFmpeg，耗时取决于网络速度。"

      ; 使用 NSIS 原生 ExecWait，避免 nsExec 在 PowerShell 多参数场景下的解析歧义。
      ExecWait '"$SYSDIR\WindowsPowerShell\v1.0\powershell.exe" -NoProfile -ExecutionPolicy Bypass -File "$INSTDIR\resources\install-runtime-dependencies.ps1" -UvExe "$INSTDIR\resources\uv\uv.exe" -PythonExe "$INSTDIR\resources\python\python.exe" -Requirements "$INSTDIR\resources\requirements.txt" -RequirementsAi "$INSTDIR\resources\requirements-ai.txt"' $0

      ${If} $0 != 0
        ; 不再 Abort：中止安装会让用户彻底用不上这个程序，而依赖缺失是可以
        ; 在应用内重试/降级处理的。
        MessageBox MB_ICONEXCLAMATION|MB_OK "LSC 运行依赖未能在安装阶段装好（退出码：$0）。$\r$\n$\r$\n安装会继续，应用首次启动时会再次尝试安装依赖；也可以选择「跳过」以降级模式使用（录制/预览/切片/导出仍可用，OCR 分析不可用）。$\r$\n$\r$\n详细日志：%APPDATA%\lsc-electron\logs\dependency-install.log"
      ${Else}
        DetailPrint "LSC 运行依赖安装完成。"
      ${EndIf}
    ${EndIf}
  ${EndIf}
!macroend
