# 《维多利亚 3》实时语音助手 (Antigravity Helium)

专为双屏玩《维多利亚 3》(Victoria 3 · 1.9+) 设计的 Windows 轻量副屏语音助手：

- **直连当前 Antigravity 账户的 Gemini Helium 模型（极省 Token）**：
  - 默认锁定 `agy --model gemini-helium --effort low --input-format stream-json --output-format stream-json --mode auto`，走当前账户配额，免 API Key。
  - 命中「深度规划 / 长期规划 / 详细分析 / 大战复盘」时自动走独立一次性 `medium` 深度思考，不污染主会话。
  - 原始事件自动记入 `logs/agy_raw.log`（512KB 自动滚动），便于排查。
- **本地 `knowledge/` 攻略文件夹（含瑞典/热门国家开局 + 一键缓存省 Token）**：
  - 预置 11 张 1.9+ 高密度中文 Markdown 攻略卡（9 大核心系统 + **瑞典开局** + **比利时/普鲁士/日本/大清/美国** 开局），存放在 [knowledge/](knowledge/)。
  - 你可以把任意 `.md` 攻略直接扔进 `knowledge/`，也可以在窗口点 **「⭐ 存攻略」** 把 AI 查过的回答缓存到 `knowledge/saved/`，下次问到同主题直接本地命中、零搜索省 Token！
  - 同会话内卡片自动去重 + 0 命中不注入 + 6 轮/2 图后台异步重置与零延迟预热。
- **持久化对话存档与跨重启自动复原 (`history/`)**：
  - 每次问答自动保存，支持多游戏存档局切换（如 `瑞典1836`、`普鲁士统一`）。
  - 下次打开游戏启动助手时，自动恢复聊天窗口记录，并把最近 3 轮浓缩摘要（≤240 字）带入 Helium 首轮上下文，AI 立刻记得你上次玩到哪了。
- **柔和提示音 + 多引擎自然中文语音播报 (TTS)**：
  - 彻底告别刺耳蜂鸣：采用柔和正弦波淡入淡出和弦提示音（`voice.cue_volume` 默认 `0.18`）。
  - 内置免费微软神经语音 **`edge-tts`**（晓晓 / 云希 / 云健 / 晓伊，无需 API Key、零 ffmpeg），断网自动无缝降级到 Windows 离线 SAPI5；播报时自动防回声静音，开口或按快捷键立即打断。
- **主屏 JPEG 1440px Q80 截图 + Esc 下方 `` ` / · `` 快捷键触发（零误触、待机 0% CPU）**：
  - **按一下键盘左上角 Esc 下方的 `` ` / · `` 键**（中英文输入法通用，底层识别 Windows `VK_OEM_3`）→ 柔和提示音响起开始说话；**再按一次 `` ` / · `` 键**（或说「结束」）立即发送给 Helium。
  - 录音途中说 **「截图」** 或随时按 **`Ctrl+F10`** 截取主屏；**`Ctrl+F8`** 暂停/恢复麦克风（已取消平时待机监听「开始」，彻底防误触；如需恢复语音唤醒可在 `config.json` 改 `voice.wake_by_voice: true`）。

---

## Token 消耗与续航估算（每小时 25 轮，含 30% 截图）

- **优化后消耗**：每小时约 **~172K input（>70% 命中 Prefix Cache）+ ~5.2K output+thinking**，比长会话全量塞 Prompt 节省 **75%~80% 配额**。
- **各档位大致续航**：
  - **Free / Google AI Plus**（每周刷新）：约 **6~12 小时/周**
  - **付费 Google AI Pro**（每 5 小时刷新 + 周限）：单次 5 小时连玩基本无压力，约 **30~60+ 小时/周**
  - **Google AI Ultra**：基本无限畅玩

---

## 快速开始 (Windows)

1. 确保已安装 Python 3.10+ 和 Antigravity CLI（并在终端运行过一次 `agy` 完成登录）。
2. 拉取或更新仓库并启动：
   ```powershell
   git clone https://github.com/jerrytang513/game_audio.git
   cd game_audio
   .\run_windows.bat
   ```
   如果之前已经 clone 过，在目录里执行 `git pull` 再双击 `run_windows.bat` 即可自动更新依赖。
3. 把小窗口拖到副屏即可开始游玩；加 `--mock` 可离线模拟测试界面、提示音、TTS 与历史复原。
