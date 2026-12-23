"""运行配置与本地目录。

配置文件：%APPDATA%\\AramHex\\config.json（可用环境变量 ARAMHEX_HOME 改目录）。
便携版：程序目录里有 portable.txt 时，配置、日志和数据都放在程序目录的 userdata 下，不写 %APPDATA%。
首次运行会写出默认值，之后手改即可；未知键保留不动。
"""

from __future__ import annotations

import json
import math
import logging
import os
import re
import secrets
import sys
import tempfile
import threading
import time
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path


def atomic_write_text(path: Path, text: str) -> None:
    """在同一目录写入并同步临时文件，再原子替换目标。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                         prefix=path.name + ".", suffix=".tmp", delete=False) as stream:
            temp = Path(stream.name)
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        for attempt in range(4):
            try:
                os.replace(temp, path)
                return
            except PermissionError:
                if sys.platform != "win32" or attempt == 3:
                    raise
                time.sleep(0.02 * (attempt + 1))
    finally:
        if temp is not None:
            try:
                temp.unlink(missing_ok=True)
            except OSError:
                pass


APP_DIR_NAME = "AramHex"
# 默认不注册游戏快捷键；系统占用检查无法发现游戏内部的录像等键位。
DEFAULT_OVERLAY_HOTKEY = ""
# 详情的背景（1.2.0，只在详情里点「背景」按钮换，设置页没有）：透明 = 1.1.9 的样子（详情几乎透明）；有玩家说看不清字，可以换到盖住后面的游戏画面
OVERLAY_BGS = (("standard", "透明"), ("dark", "半透明"), ("solid", "不透明"))
# 去掉的设置项：老设置文件里有也不再写回（1.1.1 删了 2999 接口；浮窗不再对截图隐身，录屏开关也删了；
# 自动截图只是调试用，设置页去掉，只在调试模式（debug.txt）下截）
REMOVED = {"use_liveclient", "allow_capture", "auto_screenshot"}
# 识别频率：各种扫描间隔乘以这个倍数。电脑配置低时放慢，省 CPU
SPEEDS = {
    "standard": ("标准（推荐）", 1.0),
    "saver": ("省电：识别稍慢", 2.0),
    "low": ("低配电脑：识别更慢，最省 CPU", 4.0),
}


def program_dir() -> Path:
    """程序所在目录（打包后是 exe 旁边，源码运行时是仓库根目录）。"""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent


def is_portable() -> bool:
    return (program_dir() / "portable.txt").is_file()


def app_home(*, create: bool = True) -> Path:
    env = os.environ.get("ARAMHEX_HOME")
    if env:
        home = Path(env)
    elif is_portable():
        home = program_dir() / "userdata"
    else:
        base = os.environ.get("APPDATA") or str(Path.home())
        home = Path(base) / APP_DIR_NAME
    if create:
        home.mkdir(parents=True, exist_ok=True)
    return home


def _parse_config(raw: bytes) -> dict:
    """读设置文件。手改后常见的几种写法也认：带 BOM 的 UTF-8、GBK（老记事本存成 ANSI）、末尾多一个逗号。"""
    for enc in ("utf-8-sig", "gbk"):
        try:
            text = raw.decode(enc)
        except UnicodeDecodeError:
            continue
        for candidate in (text, re.sub(r",\s*([}\]])", r"\1", text)):
            try:
                data = json.loads(candidate)
            except ValueError:
                continue
            if isinstance(data, dict):
                return data
            raise ValueError("不是 JSON 对象")
    raise ValueError("不是合法的 JSON")


# 手改设置文件时常见的怪值（负数、0、超大）：时间间隔类的项读设置时收回到这个范围（1.3.1）
_RANGES = {
    "refresh_hours": (0.5, 720), "scan_interval_ms": (50, 5000), "idle_scan_ms": (50, 10000),
    "bootstrap_interval_s": (0.5, 60), "fallback_scan_s": (1, 7200), "fallback_proven_s": (1, 86400),
    "fallback_first_s": (1, 600), "garbled_rescan_s": (0.5, 600), "garbled_rescan_max": (0, 1000),
    "full_scan_gap_x": (0, 100), "auto_idle_factor": (0, 100), "recheck_seconds": (0.5, 600),
    "pending_seconds": (0, 60), "low_match_reads": (1, 100), "active_hold_s": (0, 600),
    "match_threshold": (30, 100), "smoothing_games": (0, 100000),
    "fallback_late_after_s": (60, 3600), "fallback_late_s": (3, 900), "fallback_known_s": (3, 900),
    "fallback_known_after_s": (30, 3600),
}


def _check_fields(s, log) -> None:
    """读设置时逐项按默认值的类型检查：类型不对、不是有限数的回到默认值，间隔类的收回到 _RANGES。
    send_usage 另有更宽的认法（见 load），这里不管。"""
    dflt = type(s)()
    bad = []
    for f in fields(s):
        name, base, v = f.name, getattr(dflt, f.name), getattr(s, f.name)
        if name == "send_usage" or not isinstance(base, (bool, int, float, str)):
            continue
        if isinstance(base, bool):
            ok = isinstance(v, bool)
        elif isinstance(base, (int, float)):
            # 先在原值上比较、夹范围，再换类型：几百位的 JSON 整数转 float 会 OverflowError
            ok = (type(v) is int or (type(v) is float and math.isfinite(v)
                                     and (isinstance(base, float) or v.is_integer())))
            if ok:
                lo, hi = _RANGES.get(name, (None, None))
                if lo is not None and not lo <= v <= hi:
                    bad.append(f"{name}={v}"[:60])
                    v = min(max(v, lo), hi)
                try:
                    v = type(base)(v)
                except OverflowError:
                    ok = False
                else:
                    setattr(s, name, v)
        else:
            ok = isinstance(v, str)
        if not ok:
            bad.append(f"{name}={v!r}"[:60])
            setattr(s, name, base)
    if bad:
        log.warning("设置文件里有怪值，已改回默认或收回范围：%s", "，".join(bad))


@dataclass
class Settings:
    # 在悬浮层与主界面显示胜率数值。关掉后只显示评级与排名。
    show_winrate: bool = True
    # 腾讯官方资料（英雄、海克斯字典、出装、加点）的刷新间隔（小时）。
    refresh_hours: float = 6.0
    # 启动时检查数据仓库有没有新的统计数据，有就下载（按 SHA-256 校验）。
    check_data_updates: bool = True
    # 已校准时，检查三张卡标题区域的间隔（毫秒）。
    scan_interval_ms: int = 300
    # 已校准、没在选海克斯时（三选一关掉 5 秒后）的检查间隔（毫秒）；认出来再按上面那个快扫。
    # 默认和 scan_interval_ms 一样（不慢扫）：改成 1 秒时三选一出来平均晚 0.3 秒、最多晚 0.65 秒，
    # 省下的只是单线程约 10% 的一个核（10-24 定）。低配电脑卡的话云控对一部分人调大
    idle_scan_ms: int = 300
    # 试用：空闲时用标题像素跳过部分 OCR，定期复查兜底；默认保留原识别行为。
    # 1.1.7 正式版起设置页不提供开关（测试包里勾过的读设置时关掉），只留给云控 defaults / force 小范围试。
    idle_ocr_guard: bool = False
    # 未校准时，整块中部区域检测+识别的间隔（秒）。单次约 1 秒（单线程）。
    bootstrap_interval_s: float = 3.0
    # 本机校准过、没在选海克斯时，整块兜底扫描（防止卡片位置变了）的间隔（秒），分两段（1.1.3）：
    # 这局标题条还没认出过三选一：fallback_scan_s，和 1.1.2 一样 30 秒，位置变了（改了游戏界面缩放）不耽误第一组；
    # 这局标题条已经认出过（同一窗口尺寸，位置是对的）：fallback_proven_s，3600 秒，这局认出后基本不再整块扫描。
    # u112g 日志约 100 台、2426 局：认出后整块又「找到」208 次；按同机同窗口尺寸的正常标题条位置比对，
    # 141 次（68%）不在三选一那一行，读到了画面别处的海克斯名字；60 次位置正确，但标题条本来就会认出，
    # 其中 25 次重新校准，前后数值变化都不到 1%；7 次无法比对，没有一次确认是标题条跟丢、需要兜底救回。
    # 两项云控可调；fallback_proven_s 范围仍为 10–3600 秒，写 600 可退回 10 分钟，写 30 可退回每 30 秒一次
    fallback_scan_s: float = 30.0
    fallback_proven_s: float = 3600.0
    # 1.1.7：这局还没认出过第一次海克斯选择时，整块兜底按这个间隔（秒）。四选一和三选一卡位错开半张，
    # 上一局的定位读不到这局的卡，要靠整块扫描换布局；认出第一次后照旧按上面两项放慢。云控可调，写 30 退回 1.1.6
    fallback_first_s: float = 5.0
    # 1.3.1：进对局这么多秒还没认出过三选一（多半是没有海克斯的模式，或者这台电脑认不出），兜底整块扫描放慢到
    # fallback_late_s 一次。1.3.0 日志里正常局从选英雄到第一次出三选一 P99 约 290 秒；整局没认出的 2.4% 的局
    # 用掉了 30% 的兜底扫描时间。认出一次后照旧。fallback_late_s 写成和 fallback_first_s 一样即退回 1.3.0
    fallback_late_after_s: float = 300.0
    fallback_late_s: float = 30.0
    # 1.3.1：这局还没认出过、但本机这个窗口大小三张和四张的位置都认出过（标题条两种位置轮流读）时，兜底间隔至少这么多秒。
    # 1.3.0 日志里这种局第一次出推荐 91% 是标题条认出的，兜底整块扫描 97% 什么也没找到。写成 fallback_first_s 一样退回 1.3.0
    fallback_known_s: float = 15.0
    # 1.3.1：位置都认出过、这局还没认出时，最多这么久不兜底整块扫描，之后按 fallback_late_s 扫（存的位置失效时的兜底）
    fallback_known_after_s: float = 300.0
    # 1.1.8：标题条读到半截名字时整块扫描重新定位（1.1.7 起，四选一和三选一卡位错开半张）。两次至少隔 garbled_rescan_s 秒，
    # 每局最多 garbled_rescan_max 次，这局认出过海克斯后不再触发（布局已经对了）；max 写 0 = 不因半截名字整块扫描（1.1.6）。
    # 1.1.7 每 3 秒一次、不限次数：商店价格、装备名、属性碎片也会读成半截名字，一局整块扫描从 1～4 次涨到 7～71 次
    garbled_rescan_s: float = 3.0
    garbled_rescan_max: int = 10
    # 1.1.8：兜底、半截名字的整块扫描之后，下一次至少隔「上次整块扫描耗时 × 这个倍数」。整块扫描单线程，
    # 慢的电脑一次 10～37 秒，扫的时候读不了标题条；1 秒的电脑不受影响。0 = 不限（1.1.7）
    full_scan_gap_x: float = 4.0
    # 1.1.8：没在选海克斯时标题条间隔 = 本机每次认字 CPU 时间 × 这个倍数（1.1.7 起，最长 engine.AUTO_IDLE_MAX_MS）。
    # 0 = 不按本机速度放慢，按 idle_scan_ms（1.1.6）
    auto_idle_factor: float = 5.0
    # 1.1.8：识别线程优先级：below_normal 低于正常（1.1.6 及以前）/ lowest 最低一档（1.1.7）/ normal 正常（只留给云控试）。
    # 1.1.7 变慢不是优先级引起的：受影响的电脑实际耗时 ≈ CPU 时间，是 CPU 时间本身涨了（效率模式）
    vision_priority: str = "below_normal"
    # 1.1.8：识别线程开 Windows 效率模式（EcoQoS）。1.1.7 默认开，Intel 12～14 代大小核电脑上认字慢 2～3 倍，
    # 1.1.8 默认关（和 1.1.6 一样）；云控可以给一部分电脑打开试
    vision_eco: bool = False
    # 1.1.8：不开效率模式时，明确告诉系统这个线程不要降频（关掉 Windows 自己的后台降频）。默认 False = 交给系统决定，
    # 和 1.1.6 一样；云控可以给大小核笔记本打开试，看认字 CPU 时间会不会比 1.1.5 还少
    vision_no_throttle: bool = False
    # 已发布卡片不变时的逐列复查周期（秒，1–60）。
    recheck_seconds: float = 5.0
    # 单列待确认读数持续多久后暂时隐藏该列（秒，0.1–5）。
    pending_seconds: float = 0.9
    # 已稳定卡组连续低命中新 OCR 达到几批后清掉内部连续状态（整数，1–10）。
    low_match_reads: int = 3
    # 三选一有两列以上同时换成别的卡（整组换牌）时，三张都先不显示，每列读到两次再一起显示，
    # 最多等 2 倍 pending_seconds，到时只显示已认出的列（1.1.3）。关掉 = 1.1.2 的做法（逐列确认，可能新旧卡混着算一轮）
    group_confirm: bool = True
    # 三选一关掉后继续快扫的时间（秒，0–30）。
    active_hold_s: float = 5.0
    # 识别到一半窗口或对局变了、丢掉内存里的三选一位置时，换回本机保存的那份（1.1.3）。关掉 = 1.1.2 的做法（先用默认位置）
    calib_restore: bool = True
    # 三选一卡框颜色和资料稀有度对不上时：log 只记日志、照样按名字认（1.1.3 默认）；reject 名字不是一字不差就拒绝；
    # off 不看颜色。海克斯名字各不相同，颜色以前把资料标错颜色的「连锁反应」一直拒掉
    color_check: str = "log"
    # 海克斯名称模糊匹配的最低分（0–100）。
    match_threshold: float = 72.0
    # 模式未知时是否也扫描。
    scan_when_mode_unknown: bool = True
    # 小样本平滑强度：先验场次 k。
    smoothing_games: int = 300
    # 悬浮层开关（--headless 也会关闭）。
    overlay: bool = True
    # 对局中收起详情后隐藏按钮窗口，鼠标移到原位置附近再显示；选人、三选一标签和手动选英雄提示照常显示。
    # 1.1.7 起固定开启，设置页没有这一项；只留给云控 force 当应急开关（关掉就回到常驻按钮）。
    overlay_on_demand: bool = True
    # 1.3.1：设置页「对局中一直显示浮窗按钮」（GitHub issue #12），默认关。打开后对局里按钮常驻，不再按需隐藏；
    # 云控 features.overlay_pin_option=false 时设置页不显示这一项、也不生效（回到 1.3.0），玩家选的留着
    overlay_pinned: bool = False
    # 游戏 / 选英雄在前台时切换出装、加点详情；空字符串禁用。不影响三选一自动推荐。
    overlay_hotkey: str = DEFAULT_OVERLAY_HOTKEY
    # 悬浮按钮的位置：top-right / top-left。
    overlay_corner: str = "top-right"
    # 详情的背景（1.2.0）：standard / dark / solid（见 OVERLAY_BGS）。只改右上角详情，三选一标签不变
    overlay_bg: str = "standard"
    # 三选一标签放在卡片哪里：top=标题上方（压在图标下半，默认）/ bottom=描述下面的空白处。
    badge_position: str = "top"
    # 参考数据的分数段：""=全体（默认），casual/mid/high=娱乐/中分/前 5%（1.1.0 以前的 top 读到当 high）。
    data_band: str = ""
    # 识别频率（见 SPEEDS）：standard / saver / low。1.1.7 起设置页没有这一项（空闲时按本机认字耗时自动放慢，
    # 见 auto_idle_factor）；以前选过的读设置时改回 standard、不算玩家改的，只留给云控。
    speed: str = "standard"
    # 查分：自己的「名字#编号」和上次查到的结果（{"as_of", "results", "queried_at"}）
    riot_id: str = ""
    my_rank: dict = field(default_factory=dict)
    # 云控公告：已经弹过的公告 id
    seen_notice: str = ""
    # 上次运行的版本：变了说明刚更新过，提示一次「已更新到 x」
    last_version: str = ""
    # 第一次打开时的「请把游戏设成无边框」提示，看过就不再弹
    seen_welcome: bool = False
    # 游戏客户端的语言（外服）：zh_CN 中文（国服，繁中台服、马来西亚服简中也认）/ en_US / ja_JP，见 i18n.py
    game_lang: str = "zh_CN"
    # 匿名使用统计：第一次打开时随机生成的编号（和硬件、账号无关，重装就是新的），发往官网的请求带上（见 cloud.headers）。
    # 界面上不显示；要关就把 config.json 里的 send_usage 改成 false
    install_id: str = ""
    send_usage: bool = True
    # 玩家自己在设置里改过的项（1.1.1）：云控改默认值时不碰这些（见 cloudsettings.py）
    user_set: list = field(default_factory=list)
    extra: dict = field(default_factory=dict)

    def __post_init__(self):
        self.forced: dict = {}  # 云控正在强制的项 → 玩家原来的值；存文件时写原来的值
        self.debug_mode = False  # 调试模式（debug.txt / --debug / 测试版）：详细日志 + 自动截图；不存进设置文件
        self._lock = threading.RLock()  # 界面线程和后台线程（上传日志等）都会存设置

    def set_by_user(self, key: str, value) -> None:
        """玩家自己改了某一项（设置页、托盘、分段下拉框）：记成玩家改的；云控正在强制这一项时，
        记下玩家要的值（云控撤掉后用它），当前值仍按强制的。"""
        with self._lock:
            self.mark_user(key)
            if key in self.forced:
                self.forced[key] = value
            else:
                setattr(self, key, value)

    def mark_user(self, *keys: str) -> None:
        for k in keys:
            if k not in self.user_set:
                self.user_set.append(k)

    @classmethod
    def load(cls, path: Path | None = None) -> "Settings":
        path = path or app_home() / "config.json"
        log = logging.getLogger(__name__)
        data: dict = {}
        broken = False
        raw = b""
        if path.exists():
            try:
                raw = path.read_bytes()
                data = _parse_config(raw)
            except (OSError, ValueError) as e:
                broken = True
                log.warning("设置文件读不了：%s", e)
        known = {f.name for f in fields(cls)}
        s = cls(**{k: v for k, v in data.items() if k in known and k != "extra"})
        _check_fields(s, log)
        s.extra = {k: v for k, v in data.items() if k not in known and k not in REMOVED}
        if not isinstance(s.user_set, list):
            s.user_set = []
        # 1.1.6 试用版曾自动绑定 F8。仅撤掉未主动设置的旧默认，保留自定义和禁用值。
        # 放在旧配置的 user_set 推断之前，避免把旧默认误判成玩家自定义。
        hotkey_migrated = s.overlay_hotkey == "Ctrl+Shift+F8" and "overlay_hotkey" not in s.user_set
        if hotkey_migrated:
            s.overlay_hotkey = DEFAULT_OVERLAY_HOTKEY
        if data and "user_set" not in data:
            # 1.1.0 以前的设置文件没记谁改过：和默认值不一样的就当玩家自己改的，云控改默认值时不碰
            dflt = cls()
            s.user_set = [f.name for f in fields(cls) if f.name in data and f.name not in ("extra", "user_set")
                          and getattr(s, f.name) != getattr(dflt, f.name)]
        s.fresh_install = not data and not broken  # 没有设置文件：第一次装（用来区分「刚安装」和「刚更新」）
        if not isinstance(s.install_id, str) or not re.fullmatch(r"[0-9a-f]{16}", s.install_id):
            s.install_id = ""  # 手改坏了：重新生成（不是字符串时请求头发不出去）
        if not isinstance(s.send_usage, bool):
            s.send_usage = str(s.send_usage).strip().lower() in ("true", "1", "yes", "on")  # 认不出就当关了
        from .rank import valid_result
        if s.my_rank != {} and not valid_result(s.my_rank):
            s.my_rank = {}
        queried_at = s.my_rank.get("queried_at")
        if queried_at is not None and (type(queried_at) not in (int, float) or not 0 <= queried_at <= time.time()):
            s.my_rank.pop("queried_at")
        from .i18n import normalize_lang
        s.game_lang = normalize_lang(s.game_lang)  # 以前的繁中选项 zh_TW、手改的怪值都当中文
        # 1.1.7 测试包里曾有勾选框：勾过的读设置时关掉，也不算玩家改的，只有云控能打开
        s.idle_ocr_guard = False
        # 1.1.7 起设置页去掉「识别频率」，空闲时自动按本机认字耗时放慢；以前选的省电、低配改回标准
        s.speed = "standard"
        s.user_set = [k for k in s.user_set if k not in ("idle_ocr_guard", "speed")]
        # 1.1.7 起按需按钮固定开启：1.1.7 测试版里取消过勾选的也打开，不再算玩家改的
        s.overlay_on_demand = True
        if "overlay_on_demand" in s.user_set:
            s.user_set = [k for k in s.user_set if k != "overlay_on_demand"]
        if s.overlay_bg not in dict(OVERLAY_BGS):
            s.overlay_bg = "standard"  # 手改坏了：回到透明（1.1.9 的样子）
        if not isinstance(s.overlay_hotkey, str):
            s.overlay_hotkey = DEFAULT_OVERLAY_HOTKEY
        # 1.1.1：设置页去掉「显示胜率数字」（用这个软件就是要看胜率），以前关掉的也打开
        s.show_winrate = True
        # 1.2.0：托盘去掉「显示游戏浮窗」（开着助手就显示浮窗），以前在托盘关掉的也打开，不再算玩家改的；
        # 云控 force 仍能临时关（不写进设置文件）
        s.overlay = True
        s.user_set = [k for k in s.user_set if k != "overlay"]
        if s.data_band == "top":
            s.data_band = "high"  # 1.1.1 去掉「顶尖」，和「高分」合成「前 5%」
        if broken:
            # 实在读不懂：原文件留个备份，后面照常写新的；用户在里面关没关匿名统计看不出来，这次就当关了，
            # 能从原文里找到 "send_usage": true/false 就照它的
            m = re.search(rb'"send_usage"\s*:\s*(true|false)', raw)
            s.send_usage = bool(m) and m.group(1) == b"true"
            s.seen_welcome = True  # 不是新装，别再弹欢迎框
            backup = path.with_name(path.name + ".broken")
            if backup.exists():  # 以前也坏过：不覆盖上一次的备份
                backup = path.with_name(f"{path.name}.broken-{time.strftime('%Y%m%d-%H%M%S')}")
            try:
                path.replace(backup)
                log.warning("坏的设置文件改名为 %s，这次用默认设置", backup.name)
            except OSError as e:
                log.warning("坏的设置文件没法改名：%s", e)
        if hotkey_migrated or not s.install_id or not path.exists():
            s.install_id = s.install_id or secrets.token_hex(8)
            s.save(path)
        return s

    @property
    def speed_factor(self) -> float:
        return SPEEDS.get(self.speed, SPEEDS["standard"])[1]

    def save(self, path: Path | None = None) -> bool:
        """写设置文件；写不进去（只读、权限、磁盘满）只记日志，返回 False，程序照常用。"""
        path = path or app_home() / "config.json"
        with self._lock:
            data = asdict(self)
            data.update(self.forced)  # 云控强制的项存玩家原来的值：云控撤掉就恢复
            extra = data.pop("extra", {}) or {}
            data.update(extra)
            text = json.dumps(data, ensure_ascii=False, indent=2)
            try:
                atomic_write_text(path, text)
                return True
            except OSError as e:
                logging.getLogger(__name__).warning("设置文件写不进去：%s", e)
                return False
