# 开发

## 目录

```
lolhex/
  __main__.py          入口（python -m lolhex）
  engine.py            调度：窗口状态、选人识别、三选一识别、推荐
  config.py            配置文件和目录（安装版 %APPDATA%\AramHex，便携版 程序目录\userdata）
  update.py            程序更新：先查官网 aramhex.com/u/latest.json，连不上再查 GitHub Releases（1.1.7 起不再查 jsDelivr）
  patch.py             增量更新：只下载变了的文件（1.3.1 起官网 /u/<版本>/ 优先，再云控备用地址、GitHub 的 updates-v<版本>；1.1.7 起不再用 jsDelivr），退出后替换，失败还原
  recommend.py         三选一评分
  panel.py             单英雄面板（胜率、出装、加点、海克斯表）
  i18n.py              外服：按游戏语言认海克斯名、英雄名、选人界面的字（名字表 data/i18n.json）
  data/
    store.py           官方资料（英雄、海克斯、装备）的读取和缓存；1.1.2 起运行时不连腾讯
    official.py        官方资料整包：内置优先，按云控从自己的服务器更新，对局外切换
    public.py          统计数据：内置 + 从数据仓库下载更新，逐文件校验 SHA-256；分数段切换
    tencent.py         腾讯接口和解析
    bundled/           内置统计数据（scripts/update_data.py 生成，不要手改）
  vision/              截屏、选人界面识别、三选一识别、OCR
  ui/                  主窗口、托盘、游戏内浮窗
scripts/update_data.py 把数据仓库最新的一份放进 lolhex/data/bundled/
scripts/update_i18n.py 从拳头公开数据生成外服名字表 lolhex/data/i18n.json（**每次发版必跑**，见下面「每次发版必做：外服名字表」）
scripts/update_client_icons.py 生成客户端英雄头像 lolhex/data/client_icons.json（出新英雄、拳头换头像后重跑）
packaging/             PyInstaller、Inno Setup、打包脚本
```

## 原则

- **不连接游戏客户端（不接 LCU、也不读游戏内 2999 接口）、不读内存、不注入、不模拟按键或鼠标**。只截屏识别、显示数据。
  - 浮窗点完以后把前台还给游戏，只调用 `SetForegroundWindow`，不发任何输入。
  - 1.1.1 起删掉了「对局中读取游戏接口」（2999）选项；老设置文件里的 `use_liveclient` 读到就丢掉。
- 统计数据只用数据仓库的公开格式，见 `lolhex/data/public.py` 顶部说明。改格式要升 `schema_version`，并且两个仓库一起改。
- 网络失败不能影响使用：官方资料用上次的缓存，统计数据用内置的那份，检查更新失败时不打扰用户。

## 核对已发布行为

- 排查某个已发布版本时，先核对该版本标签的源码和发布产物；开发分支或试验包的设置不能直接当作正式版操作入口。
- 设置是否存在，要沿配置定义、旧配置迁移、界面或托盘菜单、运行调用逐项核对。设置页和托盘是不同入口，文件里的旧键也可能已被迁移删除。
- 1.1.1 起删除了 `allow_capture`，不再使用防截图接口；识别截图通过 `capture.mask_drawn` 遮掉助手绘制区域。相关回归在 `tests/test_settings_extra.py`，不能依据过时注释判断运行行为。
- 性能反馈分别记录游戏 FPS、显示器刷新率、窗口模式、助手版本，以及退出、隐藏浮窗等对照状态。单次截图或 OCR 耗时不能替代游戏帧时间；公开项目的作者自测、玩家报告和本项目实测分开记录。
- 引用外部讨论或性能数字前核验原文并保留出处；未取得原文的具体反馈只记为未核实，不作为判断依据。

当前界面入口与对照步骤见 [游戏显示与性能排查](display-performance.md)。

## 测试

```powershell
$env:QT_QPA_PLATFORM = 'offscreen'
.venv\Scripts\python -m pytest
```

测试不联网（`conftest.py` 的 `no_network`）。需要 HTTP 的测试在本机起临时服务。

## 打包

需要 Inno Setup 6（`winget install --id JRSoftware.InnoSetup -e`）：

```powershell
python -m venv .venv
.venv\Scripts\pip install -r requirements-build.txt
.venv\Scripts\python scripts\update_data.py          # 更新内置数据
pwsh -NoProfile -File packaging\build.ps1
```

正式包（带官方模块和签名清单）不在这里打，在别处打好程序目录后只用下面这一步出安装版和便携版，程序目录原样装进去：

```powershell
pwsh -NoProfile -File packaging\package.ps1 -Dist <正式程序目录> -Version <版本> -PythonExe <python> [-Out <输出目录>]
```

正式版本号会先用 `scripts/check_release_data.py --data <程序目录>\_internal\lolhex\data` 查程序目录里实际带的内置数据，EXE 版本信息必须和版本号一致（测试号 `-test.N` 只对基础版本）。先在临时目录里出完，成功后只替换输出目录里本版的安装包、便携包和 `SHA256SUMS.txt` 里对应的行，别的文件不动；输出目录不能和程序目录重叠。

输出在 `build/release/`：
- `AramHex-Setup-<版本>.exe`
- `AramHex-Portable-<版本>.zip`
- `SHA256SUMS.txt`

打包时会先校验内置数据，再用真实的 Windows 窗口插件跑一遍 Qt 自检，自检不过不生成安装包。

## ⚠️ 每次发版必做：外服名字表

> [!IMPORTANT]
> **外服（台服、马来西亚服、美服、日服）的海克斯名字只跟安装包走，统计数据和官方资料更新都带不上。发版不更新，外服就认不出新海克斯。**
>
> 打 tag 之前：
>
> 1. 重跑 `python scripts/update_i18n.py`（先 `pip install xxhash opencc-python-reimplemented`），看打印：各模式个数、和腾讯不一致的、马来西亚服同名的。
> 2. 已有海克斯的名字被改、被删时脚本会列出来并停下，不写文件；查清原因再加 `--allow-rename`，并写进 `check_release_data.py` 的 `FOREIGN_RENAMED`。再看一眼 `git diff lolhex/data/i18n.json`。
> 3. 跑 `python scripts/check_release_data.py` 和全套测试（要在取了标签的 git 仓库里跑，它会和上一个正式版逐条比，手改 JSON 也拦得住；`build.ps1` 打正式包时也会跑）。名字表比内置资料旧、哪个模式的海克斯缺哪种语言、繁简统一会把哪个装备或英雄名认成海克斯，都会列出来，发布流程也会停。
> 4. 出现新的海斗模式（拳头多了一个 `kiwi_*.bin.json`）时，脚本会自动带上；把它加进 `check_release_data.py` 的 `FOREIGN_POOLS`。
> 5. 用这批测试包在台服写法的画面上看一眼新海克斯认不认得出（没有台服客户端就用合成画面，写明没实机测）。

先例：1.2.0 的内置资料换成了 16.23，名字表还停在 16.22。

## 云控项

云控（`aramhex.com/config.json`）里的开关一律写 JSON 的 `true` / `false`（如 `rank.enabled`、`update.paused`），写成 `0`、`"false"` 1.1.0 起不认；数字写成数字；网盘链接这类文字写字符串。写错的值程序按默认值处理，不会崩。

1.1.2 新增的云控项（旧版本不认、直接忽略；连不上官网时用上次存下的，再没有就用默认值）：

| 项 | 默认 | 说明 |
|---|---|---|
| `mirrors.official` | `[]` | 官方资料（英雄/海克斯/装备）发布目录，例如 `["https://aramhex.com/u/official"]` |
| `update.official_minutes` | `0` | 多久查一次官方资料：`0` 关闭、`60` 每小时（出新内容时用）、`43200` 每 30 天 |
| `logs.max_kb` | `512` | 点名上传最近多少 KB 日志（64–4096）；`aramhex.log` 不够长时接着读 `aramhex.log.1` |
| `logs.verbose` | `[]` | `["<匿名编号>:<单号>"]`：这台电脑临时记详细日志（DEBUG，不截图），每个单号最多 24 小时；之后用 `logs.request` 点名上传 |
| `features.title_priority` | `true` | 整块扫描先读标题；`false` 退回 1.1.1 全部认字 |
| `features.same_name_once` | `true` | 同一行同名海克斯只算一张 |
| `features.row_geometry` | `true` | 1.3.1 整块扫描在同一排里按卡距挑出一组卡（三张、四张等距，缺一张时间距成倍）；`false` 退回 1.3.0 按分数取前几张 |
| `features.overlay_fit` | `true` | 分数缩放时浮层收回多出的 1 像素、不反复重摆 |
| `features.cards_drop_early` | `true` | 选完英雄卡马上撤掉卡下胜率 |
| `features.crash_log` | `true` | 闪退时记调用栈，下次启动写进日志；`false` 不开，下次启动生效。文件超过 1 MB 这次运行就不再记录 |
| `features.companion_last_fg` | `true` | 客户端被别的程序盖着时点浮窗，选人标注跟着隐藏；`false` 退回点浮窗一律按客户端在前台算 |
| `features.count_switch` | `true` | 1.2.0 三张、四张之间切换的新做法（见 recognition-settings.md）；`false` 退回 1.1.9 |
| `features.bang_strict` | `true` | 1.3.1「罪恶快感」一对模糊命中没读到感叹号时不认；`false` 退回 1.3.0（默认普通版）。整词别名用同 ID 的 `augments.aliases` 撤回 |
| `features.known_no_fallback` | `true` | 1.3.1 本机这个窗口大小三张、四张的位置都认出过时，这局认出之前也不定时兜底整块扫描（换到没认出过的窗口大小、半截名字、点重新识别照旧扫；进对局超过 `fallback_late_after_s` 按 `fallback_late_s` 扫；上一局这样没认出，下一局照常兜底，认出后再停）；`false` 退回按 `fallback_known_s` 放慢 |
| `features.size_memory` | `true` | 1.3.1 `calibration.json` 多存一种窗口大小的位置（`previous`），换回来直接用（中途经过没认出过的大小不会把它顶掉）；`false` 退回 1.3.0：换了大小就重新找位置 |
| `features.official_first` | `true` | 1.3.1 增量更新官网优先（见 patch.py）；`false` 退回 1.3.0：云控备用线路在前，测速只按速度排 |
| `features.check_official_first` | `true` | 1.3.2 增量更新的清单（manifest.json）先问官网，再问备用线路；`false` 退回 1.3.1：清单和文件用同一个顺序 |
| `features.panel_hide_covered` | `true` | 1.3.1 大厅、排队、选英雄时的客户端，或常驻按钮时的游戏，没在前台、浮窗图标那一点被别的程序盖住（切去看视频）超过 0.5 秒就藏浮窗，露出来马上显示；只看那一点，露在另一块屏幕上照常显示；`false` 退回 1.3.0：窗口没最小化就一直显示 |
| `features.overlay_pin_option` | `true` | 1.3.1 设置页「对局中一直显示浮窗按钮」（`overlay_pinned`，默认不勾；勾上前弹窗提示可能锁帧、掉帧）；`false` 退回 1.3.0：不显示这一项，勾过的也按需显示，玩家的选择留在设置文件里 |
| `features.late_unconfirmed` | `true` | 1.3.1 位置还没确认（新装、重新校准过、换到没认出过的大小）时，进对局 `fallback_late_after_s`（300）秒还没认出三选一，兜底整块扫描也放慢到 `fallback_late_s`（30）秒；`false` 退回 1.3.0：一直按 `bootstrap_interval_s` |
| `features.strip_probe` | `true` | 1.3.1 对局里没有三选一时，标题条先读一列（每轮换一列，定位和张数对不上时边上那列也会轮到），这列一个字都没读到就不读其余几列；`false` 退回 1.3.0：每次读满 |
| `features.full_scan_narrow` | `true` | 1.3.1 整块扫描只看 0.25–0.60 窗口高度（标题在 0.39–0.43；本机校准过的位置上下各留 0.05），检测时字的放大倍数和原来一样；`false` 退回 1.3.0：看 0.10–0.85 |
| `features.small_detect` | `true` | 1.3.1 选英雄卡称号条整条文字检测不放大，按原尺寸（以前 RapidOCR 把约 90 像素高的条放大到 736），画面不变时 1 秒最多一次；启动预热的样图不放大；`false` 退回 1.3.0 |
| `features.lobby_cache` | `true` | 1.3.1 选人界面判断里，小块画面连着三次几乎一模一样（逐像素差 99 分位 < 2）时，没认出的结果也复用，最多 2 秒重认一次；`false` 退回 1.3.0：没认出的每轮都重认 |
| `features.vision_fail_notice` | `true` | 1.3.1 识别线程 10 分钟内整轮出错重来 3 次，托盘提醒一次「识别反复出错」（每次运行最多一次）；`false` 只记日志 |
| `features.shard_skip` | `true` | 1.3.1 标题条读到属性碎片界面（两列以上「…碎片」）时不算半截名字、几秒内不兜底整块扫描；`false` 退回 1.3.0 |
| `features.shard_near` | `true` | 1.3.1 碎片名认错一两个字、长名字两头被截掉也算碎片（要比任何海克斯名都像）；`false` 只认原样的名字 |
| `features.core_min_games` | `true` | 1.3.1 核心三件局数不到门槛（官方资料 `core_release.minimum_games`，没写按 1000）的路线不显示；前 5% 的一条不剩时退回全体；`false` 照数据全显示 |
| `features.core_band_label` | `true` | 1.3.1 官方资料写明这位英雄的核心三件用前 5% 还是全体时总是标出来；`false` 退回只在选了分段时标 |
| `features.destiny_multi` | `true` | 1.3.1 命运之武器同一流派可以显示多件（按装备去重，最多三行）；`false` 退回每个流派一行 |
| `features.destiny_hide_style` | `true` | 1.3.1 命运之武器不写流派（AD/AP/坦克…），数据给几件列几件；`false` 恢复写流派 |

兜底整块扫描完全退回 1.3.0：除了把 `features.known_no_fallback`、`features.late_unconfirmed` 写成 `false`，还要用 settings 规则把 `fallback_known_s`、`fallback_late_s` 写成和 `fallback_first_s` 一样（默认 5）。只关开关的话，位置认出过的电脑仍按 `fallback_known_s`（15 秒）扫，进对局 5 分钟后仍放慢到 `fallback_late_s`（30 秒）。

### 1.3.3 识别与更新

- 空闲标题判空、按需验色、短标题补读、慢整扫后及时复查分别由 `features.idle_title_probe`、`features.lazy_card_color`、`features.short_title_retry`、`features.slow_scan_resume` 控制，默认开启。短字只提示重读，不参与全局模糊匹配。待确认和换牌仍需独立观察。
- 统计每次检查重新取线路。先核对正式清单，已启用的内置主站优先确认清单，下载按当轮站点顺序。额外镜像仅首条参与加速，期数、路径、分段和文件记录必须一致。缺包或损坏时回清单来源。检查期间配置变化从下一轮开始生效。
- 内置官方资料的两个文件按 static、hero 顺序合并计算 SHA-256，更新 `data/official.py` 中的 `BUNDLED_SHA256` 与 `BUNDLED_REVISION`。两文件不匹配时仍按 0 处理，在线检查可更新。
- 可选的 `assistant_routes` 按用途排列模块提供的代号，网页入口独立。版本 1 最长 30 天，到期恢复默认。版本 2 是长期策略，必须包含完整的 `routes` 和 `no_fallback` 列表。单站用途必须恰好列一个站点，禁用该用途的额外镜像和自动回退。配置入口始终保留内置恢复站。
- 长期策略从成功接收起生效，断网、重启、缺字段、无效策略或版本 1 都不覆盖。用完整的新版本 2 策略替换，或下发 `{"assistant_routes":{"version":2,"reset":true}}` 明确撤回。未接收策略的新安装和本地缓存丢失的客户端仍使用内置默认值。
- `mirrors.update_pack` 可选，为以 `/{version}` 结尾的 HTTPS 目录模板数组，仅在 `update.mode` 为 `pack` 且有合适的 ZIP 时参与测速与下载。清单和逐个文件回退仍按原线路。旧版本忽略这个字段。

### 增量更新怎么下（1.3.2）

云控 `update` 段：

| 键 | 默认 | 说明 |
|---|---|---|
| `mode` | `"files"` | `"files"` 逐个文件下；`"pack"` 清单里有合适的整包（包含本机要换的全部文件，不超过逐个文件要下的 3 倍）时先下整包，整包下不了再逐个文件下 |
| `small_kb` | `1024` | 逐个文件下时，压缩后小于这么多 KB 的文件先走官网，官网不行再换别的线路；`0` = 不分大小 |
| `prefer` | `"official"` | 大文件和整包先走哪组线路（`"official"` / `"mirrors"`）。测速不低于最快线路的 `prefer_min_share`（默认 0.5）或达到 `prefer_min_kbps` 才排第一；写 `0` 表示只要测得到速度就排第一 |

- 清单、小文件都从官网拿，`mode` 和 `prefer` 只决定大文件和整包从哪来。官网流量够时 `prefer: "official"` 全走官网；流量紧时 `prefer: "mirrors"`，大文件走备用线路；备用线路每个文件都要重新握手时用 `mode: "pack"`，一次下一个整包。
- 下到一半断了：先在同一条线路接着下（最多 3 次，每次都要下到新内容），再换下一条线路接着下。各线路上的 `.gz` 和整包应是同一份文件。续传内容不对或服务器拒绝断点（HTTP 416）时，丢掉断点，在当前线路从头试一次，再考虑换线。
- 拿不到正确清单的线路只留作兜底，不参与大文件和整包的测速排序。
- 1.3.1 及以前不认 `mode`、`small_kb`、`packs`，照旧逐个文件下。

发版生成增量文件：`python -m lolhex.patch <程序目录> <版本> <输出目录> <上一版 manifest.json> [更早版本的 manifest.json ...]`。每给一个旧版本的清单，就检查那一版能不能增量更新，并打一个 `pack/pack-from-<旧版本>.zip`（只含变了的文件）；`pack/pack-full.zip` 总是打。整个输出目录（含 `pack/`）原样传到官网和备用线路，**`manifest.json` 最后传**。备用线路要预热时，只预热老用户会下的那个 `pack-from-<旧版本>.zip`。

`features` 是应急开关：对所有认识它的版本（1.1.2 起）一起生效，不能按比例分批；新做法出问题时先关掉，修好发版后再开。

## 版本号 1.1.6 不用

2026-11-08 未经同意推送过 GitHub tag `v1.1.6`（提交 `ab68757`「AramHex 1.1.6：个人总分与样本提示」），Release 已撤，tag 还在。jsDelivr 的 `@latest` 认最新 tag，连不上官网和 GitHub 的 1.1.5 用户会看到「有新版本 1.1.6」。

- tag 只打一次：不删、不重打 `v1.1.6`，这条分支（`release-1.1.6`，名字不改，免得打断已开的 PR）正式发版用 **1.1.7**，tag 打 `v1.1.7`、`updates-v1.1.7`。
- `lolhex/config.py`、`docs/on-demand-overlay.md` 里「1.1.6 试用版」「1.1.6 早期试用」说的是当时发出去的测试包，照原样保留。
- 1.1.5 走镜像试探时只试 1.1.6、1.2.0、2.0.0，找不到 1.1.7；但同时问的 `@latest` 会读到 1.1.7，所以仍能提示。官网 `u/latest.json` 和 GitHub API 两条主路不受影响。

## 国内连不上 GitHub 时

- 1.1.7 起客户端不再访问 jsDelivr（程序更新、增量更新、统计数据都走官网和 GitHub，备用地址走云控 `mirrors`）。1.1.5 及更早的客户端仍会退到 jsDelivr 取增量更新，所以发版流程里的 jsDelivr 刷新和下面的大小限制暂时保留。
- jsDelivr 按分支名（`@main`、`@updates`）取文件会缓存好几个小时，刷新也不一定生效；按 tag 取是即时的。所以：
  - 程序：发版打 tag `updates-v<版本>`；助手按"下一个版本号"（补丁、次版本、主版本各加 1）试探这个 tag 是否存在，找到后从 tag 下载增量更新。
  - 统计数据：数据仓库每次更新打 tag `data-v<序号>`（`latest.json` 的 `seq`）；助手按"下一个序号"试探。
- jsDelivr 单个文件不能超过 20MB，整个分支或 tag 不能超过 150MB；`.exe` 文件会被拒绝（403），所以增量更新文件都另存一份 `.gz`。
- 完整安装包（86MB）放不进 jsDelivr，只能从 GitHub 下载，或者手动下载。
