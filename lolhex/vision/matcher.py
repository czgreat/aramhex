"""把 OCR 文本模糊匹配到已知名称（海克斯 / 英雄）。"""

from __future__ import annotations

import logging
import re
import unicodedata

from rapidfuzz import fuzz, process

log = logging.getLogger(__name__)

_PUNCT = re.compile(r"[\s·•・:：,，.。!！?？'\"“”‘’()（）\[\]【】<>《》\-—_~～|/\\]+")


# 繁简写法几乎一样的字，OCR 常认成另一个（台服「斗內」切出标题单独认时读成「斗内」）。两字名差一个字只有 50 分，所以先统一
_VARIANTS = str.maketrans("內別戶吳眞", "内别户吴真")


def normalize(s: str) -> str:
    s = unicodedata.normalize("NFKC", s or "").translate(_VARIANTS)
    return _PUNCT.sub("", s).lower()


# 短的英文名（如 Stats!）和别的词只差一两个字母就能过线（Start 对 Stats 有 80 分），要更像才算
SHORT_ASCII = 6
SHORT_ASCII_MIN = 90.0


class NameMatcher:
    def __init__(self, names: dict[str, str | list[str]], threshold: float = 72.0,
                 min_margin: float = 0.0, *, trad: dict[str, str] | None = None, trad_skip: tuple[str, ...] = (),
                 exact_aliases: dict[str, list[str]] | None = None):
        """names: {id: 显示名} 或 {id: [几种语言的名字]}；trad: 繁体字 → 简体字，只用在整词兜底上；
        trad_skip: 整词兜底不认的写法（简中里是装备、英雄、召唤师技能的名字）；
        exact_aliases: {id: [OCR 读错的写法]}，和繁简统一一样只做整词兜底，不参与模糊评分（1.3.1，只在中文模式给）。"""
        self.threshold = threshold
        self.min_margin = min_margin
        # 独立于通用匹配和别名，只允许检测器在有其他标题佐证时按提示重裁。
        self.title_retries: dict[str, str] = {}
        self._ids: list[str] = []
        self._keys: list[str] = []
        self._bangs: list[bool] = []
        # 保留原顺序和同名项。精确命中和标点消歧不用每张卡再扫一遍整表。
        self._positions: dict[str, list[int]] = {}
        for i, ns in names.items():
            for n in ([ns] if isinstance(ns, str) else ns):
                k = normalize(n)
                if k:
                    self._positions.setdefault(k, []).append(len(self._keys))
                    self._ids.append(i)
                    self._keys.append(k)
                    self._bangs.append(_has_bang(n))
        # 繁简统一后的名字 → ID；统一后几个海克斯同名的、正好是别的东西的简中名字的不收
        self._trad = str.maketrans(trad or {})
        owners: dict[str, set[str]] = {}
        for i, k in zip(self._ids, self._keys):
            owners.setdefault(k.translate(self._trad), set()).add(i)
        skip = {normalize(n).translate(self._trad) for n in trad_skip}
        self._folded = ({k: next(iter(ids)) for k, ids in owners.items() if len(ids) == 1 and len(k) >= 2 and k not in skip}
                        if trad else {})
        # 整词别名：不能是现有名字或名字的一段（否则会吃掉半截读法），几个 ID 抢同一个写法时都不收
        claims: dict[str, set[str]] = {}
        known = set(self._ids)
        for aid, aliases in (exact_aliases or {}).items():
            for alias in aliases if aid in known else ():
                k = normalize(alias).translate(self._trad)
                if len(k) >= 2 and k not in owners and k not in skip and not any(k in name for name in owners):
                    claims.setdefault(k, set()).add(aid)
        self._folded.update({k: next(iter(ids)) for k, ids in claims.items() if len(ids) == 1})
        # 去掉标点后同名、一张带感叹号一张不带的（国服「罪恶快感」1322 和「罪恶快感！」3004）
        self._bang_pair = {k for k in owners if len({self._bangs[i] for i in self._positions.get(k, ())}) == 2}

    def __len__(self) -> int:
        return len(self._keys)

    def match(self, text: str) -> tuple[str | None, float]:
        q = normalize(text)
        try:
            aid, score = self._match_name(q, text)
        except (TypeError, ValueError, IndexError) as e:
            # 1.3.0 实录：rapidfuzz 纯 Python 实现在 Indel 里算出 None，抛 TypeError。按没认出处理，每种只记一次
            _log_failure(e)
            return None, 0.0
        # 原来认不出时，繁简统一后整个名字一字不差才认。不放进模糊评分：那样商店里的装备名会被认成海克斯；
        # 也不改已有的匹配结果和 exact()
        if aid is None and self._folded and (hit := self._folded.get(q.translate(self._trad))):
            return hit, 100.0
        return aid, score

    def _match_name(self, q: str, text: str) -> tuple[str | None, float]:
        if not q or not self._keys:
            return None, 0.0
        if exact := self._positions.get(q):
            return self._pick(exact[0], text), 100.0
        if len(q) < 2:  # 只剩一个字（「邦！」、英雄「慎」）：只认完全一样的，模糊匹配太容易错
            return None, 0.0
        scorer = fuzz.ratio
        hit = process.extractOne(q, self._keys, scorer=fuzz.ratio)
        if not hit:
            return None, 0.0
        key, score, pos = hit
        # 名字较长时允许 OCR 多识别出前后缀（如"棱彩阶"标记），用 partial 再试一次。
        if score < self.threshold and len(q) > 3:
            hit2 = process.extractOne(q, self._keys, scorer=fuzz.partial_ratio)
            if hit2 and hit2[1] >= 90 and len(hit2[0]) >= 3 and abs(len(hit2[0]) - len(q)) <= 3:
                key, score, pos = hit2
                scorer = fuzz.partial_ratio
        if score < self.threshold or (key.isascii() and len(key) <= SHORT_ASCII and score < SHORT_ASCII_MIN):
            return None, float(score)
        if self.min_margin:
            for other_key, other_score, other_pos in process.extract(q, self._keys, scorer=scorer, limit=8):
                if self._ids[other_pos] == self._ids[pos] or other_key == key:
                    continue  # 同名标点变体交给 _pick 区分，同 ID 别名也不算第二候选。
                if scorer is fuzz.partial_ratio and (len(other_key) < 3 or abs(len(other_key)-len(q)) > 3):
                    continue
                if score - other_score < self.min_margin:
                    return None, float(score)
                break
        if self._keys[pos] in self._bang_pair and not _has_bang(text) and _feature("bang_strict"):
            # 模糊命中这一对、没读到感叹号：可能是漏读了感叹号，也可能是另一张，不猜（1.3.1，参考 #157）。
            # 一字不差的「罪恶快感」在上面已经按普通版返回
            return None, float(score)
        return self._pick(pos, text), float(score)

    def exact(self, text: str) -> str | None:
        """规范化后整个名字（含别名）一字不差时返回 ID，否则 None。match 的 100 分也可能来自
        partial_ratio（「棱彩阶恶趣味」对「恶趣味」），不能当作完全对上。"""
        hits = self._positions.get(normalize(text))
        return self._pick(hits[0], text) if hits else None

    def _pick(self, pos: int, text: str) -> str:
        """去掉标点后同名的几个海克斯（4.0「罪恶快感！」和老的「罪恶快感」）：按有没有感叹号分。"""
        same = self._positions[self._keys[pos]]
        if len(same) == 1:
            return self._ids[pos]
        bang = _has_bang(text)
        if self._bangs[pos] == bang:
            return self._ids[pos]
        return next((self._ids[i] for i in same if self._ids[i] != self._ids[pos] and self._bangs[i] == bang),
                    self._ids[pos])


def _has_bang(s: str) -> bool:
    return "!" in unicodedata.normalize("NFKC", s or "")


def _feature(name: str) -> bool:
    """云控开关；匹配器也给英雄名用，云控读不到时按开。"""
    try:
        from .. import cloud
        return cloud.feature(name)
    except Exception:
        return True


_failures: set[str] = set()


def _log_failure(e: Exception) -> None:
    key = f"{type(e).__name__}: {e}"[:200]
    if key not in _failures:
        _failures.add(key)
        log.warning("名字匹配出错，按没认出处理（rapidfuzz %s）：%s", implementation(), key)


def implementation() -> str:
    """rapidfuzz 实际用的实现：cpp（C++ 扩展）或 python（纯 Python，慢很多）。"""
    mod = getattr(fuzz.ratio, "__module__", "") or ""
    return "python" if mod.endswith("_py") else "cpp" if "cpp" in mod else mod or "unknown"
