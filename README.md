# 《维多利亚 3》实时语音助手 (Antigravity Helium)

专为双屏玩《维多利亚 3》(Victoria 3) 设计的 Windows 轻量副屏语音助手：

- **直接调用当前 Antigravity 账户的 Gemini Helium 模型**：通过本机 `agy` CLI 的常驻 `stream-json` 模式连接，走你当前 Antigravity 订阅配额，**不需要**额外申请 `GEMINI_API_KEY`。
- **离线实时语音口令监听**（低 CPU 占用，不拖慢游戏）：
  - 说 **「开始」** → 滴声提示，开始录你的问题
  - 说 **「结束」** → 自动发给 Helium，并在副屏小窗口流式显示极其简短的中文操作建议
  - 说 **「截图」** → 仅截取**主屏幕**（游戏画面），并在副屏显示缩略图，自动附带到下一次提问中（也可以在录音途中说「截图」）
- **全局快捷键备用**（游戏 BGM 吵闹时也能直接触发，无需切屏）：
  - `F9`：开始 / 结束录音
  - `F10`：立刻截取主屏幕
  - `F8`：暂停 / 恢复语音监听
- **副屏常驻深色小窗**：支持音量实时条、截图预览、流式文字回复、可选置顶、可选离线语音播报（TTS）以及直接打字追问。

---

## 快速开始 (Windows)

### 1. 前置条件
1. **Python 3.10+**（安装时勾选 `Add Python to PATH`）
2. **Antigravity CLI (`agy`)** 已安装并登录你的 Google 账号：
   ```powershell
   agy --version
   ```
   如果还没登录，先在终端运行一次 `agy` 按提示完成 Google 登录即可。

### 2. 一键启动
直接双击项目目录里的 **`run_windows.bat`**（或在 PowerShell 中运行）：
```powershell
.\run_windows.bat
```
- 首次启动会自动创建 `.venv` 虚拟环境、安装依赖，并在窗口打开后自动下载轻量离线中文语音模型 `vosk-model-small-cn-0.22`（约 42MB）。
- 把弹出的小窗口拖到你的**第二个屏幕**上，就可以边玩《维多利亚 3》边语音提问了！

### 3. 离线模拟测试（不消耗配额）
想先测试麦克风、口令和截图界面：
```powershell
.\run_windows.bat --mock
```

---

## 常用配置 (`config.json`)

你可以直接编辑 [config.json](config.json) 调整：
- **`agy.model` / `agy.effort`**：默认 `gemini-helium` + `low`（响应最快）；如果需要更深度战略分析可改为 `medium` 或 `gemini-4-neon`。
- **`voice.start_keywords` / `stop_keywords` / `screenshot_keywords`**：自定义触发口令。
- **`voice.engine`**：默认 `vosk`（极低 CPU 占用、秒出字）。如果你想对游戏专有名词识别更准，可以取消 `requirements.txt` 中 `faster-whisper` 的注释，并把 `voice.engine` 改为 `"faster-whisper"`（此时仍由 Vosk 负责超低耗口令触发，录完后交给 Whisper 转写）。
- **`screenshot.monitor_index`**：默认 `1`（Windows 主屏幕）。如果你的游戏开在另一块屏上，改成 `2` 即可。
- **`ui.font_size` / `ui.tts_enabled`**：调节副屏字体大小，或默认开启语音播报。
