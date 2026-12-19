# 策略游戏实时语音助手 (Victoria 3 / Stellaris / Civilization VI · Antigravity Helium)

专为双屏玩大型策略游戏设计的 Windows 轻量副屏语音助手，支持 **3 大游戏模式一键切换**，每个模式拥有**专属 AI 提示词、独立本地攻略库（含核心机制与经典玩法套路）以及独立多存档局对话记录**：

| 模式 | 覆盖版本基线 | 本地攻略库目录 | 预置攻略卡数量（含经典流派） |
| :--- | :--- | :--- | :--- |
| **1. 维多利亚 3 (Victoria 3)** | 1.9+（4大透镜、世界市场贸易中心、庄园/金融区民营化、权力集团） | [knowledge/vic3/](knowledge/vic3/) | **12 张**（9 大系统 + 瑞典开局 + 热门国家开局 + 4 大经典流派） |
| **2. 群星 (Stellaris)** | 3.14 / 4.0 Phoenix（贸易资源/后勤、行星专业化槽、100倍人口分组） | [knowledge/stellaris/](knowledge/stellaris/) | **11 张**（9 大系统 + 种田科研/虚拟/巨企流 + 战狂/附庸/玩家天灾流） |
| **3. 文明 6 (Civilization VI)** | 风云变幻 Gathering Storm（透镜、水渠水坝三角、总督、忠诚度、尤里卡） | [knowledge/civ6/](knowledge/civ6/) | **11 张**（9 大系统 + 飞天/文化经典流 + 征服/雄伟壮丽爆铺流） |

---

## 核心特性

- **直连当前 Antigravity 账户的 Gemini Helium 模型（极省配额）**：
  - 默认锁定 `agy --model gemini-helium --effort low --input-format stream-json --output-format stream-json --mode auto`，走当前账户订阅配额，无需 API Key。
  - 命中「深度规划 / 长期规划 / 详细分析 / 大战复盘」时自动走独立一次性 `medium` 深度思考，不污染主会话。
- **零浪费 Local Micro-RAG + 6 轮/2 图防膨胀自动预热**：
  - 全部 34 份本地攻略均严格压缩至 ≤310 字，按 2 分短语 / 1 分关键词精准检索、每轮最多注入 2 张卡 + 同会话去重 + 0 命中不注入。
  - 点击窗口 **「⭐ 存攻略」** 可将 AI 刚查到的新回答一键写入当前游戏的 `knowledge/<game>/saved/` 并热生效，下次问同类问题直接本地命中、省搜索省 Token。
  - 每 6 轮或 2 张截图后后台异步重置并预热新 `agy` 进程，比长会话省 **75%~80% 配额**（Free 约 6~12h/周，付费 Pro 5h 随玩随刷 / 30~60+h/周，Ultra 无限）。
- **分游戏多存档局持久化复原 (`history/<game>/`)**：
  - 自动记住上次游玩的游戏模式和存档局（如 `瑞典1836`、`联合国地球2200`、`德国神标飞天`），下次开游戏自动还原聊天记录并注入最近 3 轮浓缩摘要。
- **Esc 下方 `` ` / · `` 键一键开关录音 + 柔和提示音 + 自然中文语音播报**：
  - 默认取消待机语音唤醒（0% 待机 CPU、零误触），按一下 **Esc 下方的 `` ` / · `` 键**（底层识别 Windows `VK_OEM_3=192`，中英文输入法通吃）柔和提示音响起开始说话，再按一次（或说「结束」）发送；录音中说「截图」或随时按 `Ctrl+F10` 截取主屏（JPEG 1440px Q80）。
  - 内置免费微软神经语音 `edge-tts`（晓晓/云希/云健/晓伊，零 ffmpeg）+ Windows 离线 SAPI5 自动降级，播报时自动防回声静音，开口/按键立即打断。

---

## 快速开始 (Windows)

```powershell
git clone https://github.com/jerrytang513/game_audio.git
cd game_audio
.\run_windows.bat
```
（已拉取过的直接 `git pull` 再执行 `.\run_windows.bat` 即可；支持 Python 3.9+，加 `--mock` 可离线测试，加 `--game stellaris` 或 `--game civ6` 可指定初始模式。）
