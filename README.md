# 策略游戏实时语音助手 (Victoria 3 / Stellaris / Civilization VI · Antigravity Helium)

专为双屏玩大型策略游戏设计的 Windows 轻量副屏语音助手，支持 **3 大游戏模式一键切换**，每个模式拥有**专属 AI 提示词、两层本地攻略库（34 张速查卡 + 12 篇国内外最新实战战报与版本避坑指南）、本局国家/对手配置记忆以及独立多存档局复原**：

| 模式 | 最新版本基线 | 本地速查卡 (Tier 1) | 国内外最新战报与避坑 (Tier 2 `guides/`) |
| :--- | :--- | :--- | :--- |
| **1. 维多利亚 3 (Victoria 3)** | **1.9+ / 1.12+**（世界市场贸易中心、外交条约、现代化运动、玉米法已死避坑） | [knowledge/vic3/](knowledge/vic3/) **12 张** | [guides/](knowledge/vic3/guides/) **4 篇**（1.9~1.12 避坑 / 列强战报 / 瑞典日本等中强战报 / 抗英抗俄欧陆博弈） |
| **2. 群星 (Stellaris)** | **3.14 / 4.0 Phoenix**（贸易资源+后勤费、行星主副区划专业化槽、100倍人口分组） | [knowledge/stellaris/](knowledge/stellaris/) **11 张** | [guides/](knowledge/stellaris/guides/) **4 篇**（4.0 避坑 / 虚拟纳米宇宙创生主流构筑 / 贴脸灭绝者与堕落应对 / 四大天灾精确配船） |
| **3. 文明 6 (Civilization VI)** | **风云变幻 Gathering Storm + 季票最终版**（战略资源累计、水坝防洪、老马/平伽拉重做、BBG 差异） | [knowledge/civ6/](knowledge/civ6/) **11 张** | [guides/](knowledge/civ6/guides/) **4 篇**（GS 避坑 / 飞天与文化神标战报 / 征服与雄伟壮丽信仰战报 / 贴脸战狂邻居反杀与防AI偷胜） |

---

## 核心特性

- **开局配置锁定（国家 / 文明 / 对手 / 难度）**：
  - 开局直接语音说一句「**这局选瑞典，对手有俄国和普鲁士**」或点窗口的 **「🎯 配置」**，客户端会自动把本局配置持久化到当前存档，**跨 6 轮自动重置和跨重启永久保留**，并自动优先加载对应国家/流派的本地攻略。
- **三级省 Token 智能升级闭环（本地优先 → 深度战报 → 联网补缺 + 零 Token 自动沉淀）**：
  1. **Tier 1（约 85% 日常问答，零工具极速）**：本地 Micro-RAG 精准注入最多 2 张 ≤310 字速查卡 + 同会话去重 + 0 命中不注入，AI 无需调任何工具直接 1~3 句作答。
  2. **Tier 2（深度国家/对手战报，读 1 篇本地文件）**：首轮仅附 1 行 `guides/` 目录索引（~50 tok），速查卡不够时 AI 自主判断并按需读取本地最相关的 1 篇深度战报（综合整理自 B站 / 贴吧 / 知乎 / YouTube / Reddit / Wiki 最新版本），不浪费联网搜索。
  3. **Tier 3（冷门/最新补丁兜底 + 自动缓存省 Token）**：若本地战报仍无法覆盖，AI 联网查询 1 次最新资料（避开老版本失效套路）；客户端在事件流中被动检测到联网搜索后，**零额外 Token 自动将结果缓存为 `.md` 写入 `knowledge/<game>/saved/`**，下次提问直接 Tier 1 本地命中！
- **极省配额（较长会话省 75%~80%）**：
  - 默认 `agy --model gemini-helium --effort low --input-format stream-json --output-format stream-json --mode auto`，走当前账户配额、免 API Key；每 6 轮或 2 张 JPEG 1440px 截图后后台异步重置预热。
  - Free/Plus 约 **6~12h/周**，付费 Google AI Pro 5h 刷新基本随玩随刷（约 **30~60+h/周**），Ultra 基本无限。
- **Esc 下方 `` ` / · `` 键一键录音 + 柔和提示音 + 多引擎中文语音播报**：
  - 默认取消待机语音唤醒（0% 待机 CPU、零误触），按 Esc 下方 `` ` / · `` 键（识别 Windows `VK_OEM_3=192`，中英文输入法通吃）柔和提示音响起开始说话，再按一次或说「结束」发送；录音中说「截图」或随时按 `Ctrl+F10` 拍主屏。
  - 内置免费微软神经语音 `edge-tts`（晓晓/云希/云健/晓伊，零 ffmpeg）+ Windows 离线 SAPI5 自动降级 + 防回声自动静音与开口即打断。

---

## 快速开始 (Windows)

```powershell
git clone https://github.com/jerrytang513/game_audio.git
cd game_audio
.\run_windows.bat
```
（已拉取过的执行 `git pull` 再双击 `run_windows.bat` 即可更新；全面兼容 Python 3.9+，加 `--mock` 可离线测试，加 `--game stellaris` / `--game civ6` 可指定初始模式。）
