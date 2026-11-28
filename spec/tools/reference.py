"""Split の編集モデル（SplitCore）の参照実装。

SplitMac/Sources/SplitCore の Swift（feature/hardening 以降の挙動）を 1 行ずつ移したもの。
spec/vectors/*.json を作るためだけに使う。仕様の正は SPEC-CORE.md とベクタで、この実装ではない。
Swift と食い違ったら、どちらが SPEC-CORE.md に合っているかを確かめてから直す。

依存は Python 3.10 以降の標準ライブラリだけ。
"""
from __future__ import annotations

import math
import unicodedata
from dataclasses import dataclass, field, replace
from typing import Callable, Optional

# ---------------------------------------------------------------------------
# §1 時刻（MediaTime）
# ---------------------------------------------------------------------------

TICKS = 705_600_000
INT64_MAX = 2**63 - 1
INT64_MIN = -(2**63)


def sat(value: int) -> int:
    return INT64_MAX if value > INT64_MAX else INT64_MIN if value < INT64_MIN else value


def round_half_away(x: float) -> float:
    """Swift の Double.rounded()（最も近い整数、0.5 は 0 から遠い方）。無限大・NaN はそのまま返す。"""
    if not math.isfinite(x):
        return x
    f = math.floor(x)
    diff = x - f
    if diff > 0.5:
        return f + 1
    if diff < 0.5:
        return f
    return f + 1 if x > 0 else f


def trunc_div(a: int, b: int) -> int:
    q = abs(a) // abs(b)
    return q if (a >= 0) == (b >= 0) else -q


def trunc_rem(a: int, b: int) -> int:
    return a - trunc_div(a, b) * b


def scaled(value: int, multiplier: int, divisor: int, rounding: bool) -> int:
    product = value * multiplier
    quotient = trunc_div(product, divisor)
    if rounding:
        remainder = trunc_rem(product, divisor)
        if abs(remainder) * 2 >= abs(divisor):
            quotient += 1 if product >= 0 else -1
    return sat(quotient)


def from_seconds(seconds: float) -> int:
    if not math.isfinite(seconds):
        return 0
    value = round_half_away(seconds * float(TICKS))
    if value >= float(INT64_MAX):  # Double(Int64.max) == 2^63
        return INT64_MAX
    if value <= float(INT64_MIN):
        return INT64_MIN
    return int(value)


def from_value(value: int, timescale: int) -> int:
    if timescale <= 0:
        return 0
    return scaled(value, TICKS, timescale, True)


def to_value(flicks: int, timescale: int) -> int:
    if timescale <= 0:
        return 0
    return scaled(flicks, timescale, TICKS, True)


def add(a: int, b: int) -> int:
    return sat(a + b)


def sub(a: int, b: int) -> int:
    return sat(a - b)


def neg(a: int) -> int:
    return sat(-a)


def mul(a: int, b: int) -> int:
    return sat(a * b)


def div(a: int, b: int) -> int:
    assert b != 0
    return sat(trunc_div(a, b))


def milliseconds(value: int) -> int:
    return scaled(value, TICKS, 1000, False)


def microseconds(value: int) -> int:
    return scaled(value, TICKS, 1_000_000, False)


def magnitude(a: int) -> int:
    return INT64_MAX if a == INT64_MIN else abs(a)


def seconds_of(flicks: int) -> float:
    return float(flicks) / float(TICKS)


def clamp(t: int, low: int, high: int) -> int:
    return max(low, min(t, high))


MIN_CLIP = milliseconds(50)
SNAP_TOLERANCE = from_seconds(5)


# ---------------------------------------------------------------------------
# §1.3 フレームレート
# ---------------------------------------------------------------------------

def fps_approximately(fps: float) -> Optional[tuple[int, int]]:
    if not math.isfinite(fps) or not (0.01 <= fps <= 10_000):
        return None
    for base in [24.0, 30.0, 48.0, 60.0, 120.0, 240.0]:
        ntsc = base * 1000 / 1001
        if abs(fps - ntsc) < 0.005:
            return (int(base * 1000), 1001)
    rounded = round_half_away(fps)
    if abs(fps - rounded) < 0.001:
        return (int(rounded), 1)
    return (int(round_half_away(fps * 1000)), 1000)


def frame_duration(num: int, den: int) -> int:
    return sat((TICKS * den + num // 2) // num)


def frame_index(num: int, den: int, t: int) -> int:
    return sat((t * num) // (den * TICKS))  # 床関数（負の時刻は前のフレーム）


def time_of_frame(num: int, den: int, index: int) -> int:
    return sat(trunc_div(index * den * TICKS, num))


# ---------------------------------------------------------------------------
# §2 タイムコード
# ---------------------------------------------------------------------------

_WS = {"\t", "\n", "\x0b", "\x0c", "\r", "\x85", " ", " "}


def _is_ws_or_nl(ch: str) -> bool:
    return ch in _WS or unicodedata.category(ch) == "Zs"


def _is_ws(ch: str) -> bool:
    """CharacterSet.whitespaces（Zs とタブ）。"""
    return ch == "\t" or unicodedata.category(ch) == "Zs"


def trim(text: str, pred: Callable[[str], bool]) -> str:
    start, end = 0, len(text)
    while start < end and pred(text[start]):
        start += 1
    while end > start and pred(text[end - 1]):
        end -= 1
    return text[start:end]


def _ms(seconds: float) -> int:
    if not math.isfinite(seconds) or seconds <= 0:
        return 0
    value = round_half_away(seconds * 1000)
    return 9_000_000_000_000_000_000 if value >= 9.0e18 else int(value)


def format_seconds(seconds: float, with_ms: bool = True) -> str:
    total_ms = _ms(seconds)
    ms = total_ms % 1000
    total_s = total_ms // 1000
    h, m, s = total_s // 3600, (total_s % 3600) // 60, total_s % 60
    if with_ms:
        return f"{h:02d}:{m:02d}:{s:02d}.{ms:03d}"
    return f"{h:02d}:{m:02d}:{s:02d}"


def tc_format(flicks: int, with_ms: bool = True) -> str:
    return format_seconds(seconds_of(flicks), with_ms)


def tc_format_duration(flicks: int) -> str:
    seconds = seconds_of(flicks)
    if seconds >= 3600:
        return format_seconds(seconds)
    total_ms = _ms(seconds)
    ms = total_ms % 1000
    total_s = total_ms // 1000
    return f"{total_s // 60:02d}:{total_s % 60:02d}.{ms:03d}"


def tc_for_filename(flicks: int) -> str:
    return tc_format(flicks).replace(":", "").replace(".", "_")


def _ascii_digits(text: str) -> bool:
    return len(text) > 0 and all("0" <= c <= "9" for c in text)


def _is_seconds_field(text: str) -> bool:
    parts = text.split(".")
    if len(parts) > 2:
        return False
    whole = parts[0]
    if not (1 <= len(whole) <= 2) or not _ascii_digits(whole):
        return False
    if len(parts) == 2:
        return _ascii_digits(parts[1])
    return True


MAX_HOUR_DIGITS = 6


def tc_parse(text: str) -> Optional[int]:
    trimmed = trim(unicodedata.normalize("NFKC", text), _is_ws_or_nl)
    if not trimmed:
        return None
    fields = trimmed.split(":")
    if not (1 <= len(fields) <= 3):
        return None
    seconds_text = fields[-1].replace(",", ".")
    if not _is_seconds_field(seconds_text):
        return None
    total = from_seconds(float(seconds_text))
    units = [60, 3600]
    for offset, part in enumerate(reversed(fields[:-1])):
        if not _ascii_digits(part):
            return None
        if offset == 0 and len(part) > 2:
            return None
        if offset == 1 and len(part) > MAX_HOUR_DIGITS:
            return None
        total = add(total, int(part) * units[offset] * TICKS)
    return total


def tc_parse_error(text: str) -> str:
    """none / too_long / invalid（表示文は SPEC-CORE.md §2.3）。"""
    trimmed = trim(unicodedata.normalize("NFKC", text), _is_ws_or_nl)
    if not trimmed or tc_parse(trimmed) is not None:
        return "none"
    fields = trimmed.split(":")
    if len(fields) == 3 and len(fields[0]) > MAX_HOUR_DIGITS and _ascii_digits(fields[0]):
        return "too_long"
    return "invalid"


# ---------------------------------------------------------------------------
# 書記素（Swift の Character）の近似。ベクタに使う文字の範囲（ASCII・日本語・結合文字・ZWJ 絵文字）で正しい。
# ---------------------------------------------------------------------------

def graphemes(text: str) -> list[str]:
    clusters: list[str] = []
    for ch in text:
        cp = ord(ch)
        extend = (
            unicodedata.category(ch) in ("Mn", "Me", "Mc")
            or 0xFE00 <= cp <= 0xFE0F
            or 0x1F3FB <= cp <= 0x1F3FF
            or cp == 0x200D
            or (clusters and clusters[-1].endswith("‍"))
            or (clusters and clusters[-1] == "\r" and ch == "\n")
        )
        if clusters and extend:
            clusters[-1] += ch
        else:
            clusters.append(ch)
    return clusters


# ---------------------------------------------------------------------------
# §3 ファイル名
# ---------------------------------------------------------------------------

MAX_CHARACTERS = 120
MAX_UTF8_BYTES = 200
RESERVED = {"CON", "PRN", "AUX", "NUL"} | {f"COM{i}" for i in range(1, 10)} | {f"LPT{i}" for i in range(1, 10)}
_INVISIBLE = {0x061C, 0x200B, 0x200E, 0x200F, 0xFEFF} | set(range(0x202A, 0x202F)) | set(range(0x2060, 0x2065)) | set(range(0x2066, 0x206A))


def sanitize(name: str, fallback: str = "clip") -> str:
    normalized = unicodedata.normalize("NFC", trim(name, _is_ws_or_nl))
    out = []
    for ch in normalized:
        cp = ord(ch)
        if cp in _INVISIBLE:
            continue
        if ch in '<>:"/\\|?*' or cp < 0x20 or 0x7F <= cp <= 0x9F:
            out.append("_")
        else:
            out.append(ch)
    edge = lambda c: c in " ."  # noqa: E731
    cleaned = trim("".join(out), edge)
    if not cleaned:
        return fallback
    chars = graphemes(cleaned)[:MAX_CHARACTERS]
    while len("".join(chars).encode("utf-8")) > MAX_UTF8_BYTES:
        chars.pop()
    cleaned = trim("".join(chars), edge)
    if not cleaned:
        return fallback
    base = cleaned.split(".", 1)[0]
    if base.upper() in RESERVED:
        return base + "_" + cleaned[len(base):]
    return cleaned


def collision_key(path: str) -> str:
    # Swift: NFC → folding(.caseInsensitive) → NFC。ベクタは ASCII の大小と NFC/NFD の違いだけを使う
    return unicodedata.normalize("NFC", unicodedata.normalize("NFC", path).casefold())


def unique_name(directory: str, filename: str, taken: list[str], existing: list[str]) -> str:
    """FileNaming.uniqueURL。_999 まで埋まった場合（ランダムな 8 桁）はベクタに含めない。"""
    taken_keys = {collision_key(p) for p in taken}
    existing_set = set(existing)

    def free(path: str) -> bool:
        return path not in existing_set and collision_key(path) not in taken_keys

    path = f"{directory}/{filename}"
    if free(path):
        return path
    stem, dot, ext = filename.rpartition(".")
    if not dot:
        stem, ext = filename, ""
    for counter in range(1, 1000):
        candidate = f"{directory}/{stem}_{counter}" + (f".{ext}" if ext else "")
        if free(candidate):
            return candidate
    raise AssertionError("exhausted")


# ---------------------------------------------------------------------------
# §4 ファイル名テンプレート
# ---------------------------------------------------------------------------

DEFAULT_TEMPLATE = "{stem}_{index:02d}"
MAX_FIELD_WIDTH = 255


class TemplateError(Exception):
    def __init__(self, code: str, name: str = ""):
        super().__init__(code)
        self.code = code
        self.name = name


def _is_letter(c: str) -> bool:
    return unicodedata.category(c).startswith("L")


def _is_number(c: str) -> bool:
    return unicodedata.category(c) in ("Nd", "Nl", "No")


def _apply(spec: str, value) -> str:
    chars = graphemes(spec)
    fill, align = " ", None
    if len(chars) >= 2 and chars[1] in "<>^=":
        fill, align = chars[0], chars[1]
        chars = chars[2:]
    elif chars and chars[0] in "<>^=":
        align = chars[0]
        chars = chars[1:]
    sign = None
    if chars and chars[0] in "+- ":
        sign = chars[0]
        chars = chars[1:]
    zero = False
    if chars and chars[0] == "0":
        zero = True
        chars = chars[1:]
    width_text = ""
    while chars and "0" <= chars[0] <= "9" and len(chars[0]) == 1:
        width_text += chars.pop(0)
    precision = None
    if chars and chars[0] == ".":
        chars = chars[1:]
        text = ""
        while chars and "0" <= chars[0] <= "9" and len(chars[0]) == 1:
            text += chars.pop(0)
        if len(text) > 3 or not text:
            raise TemplateError("invalid_format")
        precision = int(text)
    kind = chars[0] if chars else None
    if len(chars) > 1:
        raise TemplateError("invalid_format")
    if len(width_text) > 3:
        raise TemplateError("invalid_format")
    width = int(width_text) if width_text else 0
    if width > MAX_FIELD_WIDTH or (precision or 0) > MAX_FIELD_WIDTH:
        raise TemplateError("invalid_format")

    if isinstance(value, int):
        if kind not in (None, "d", "n") or precision is not None:
            raise TemplateError("invalid_format")
        body = str(abs(value))
        sign_text = "-" if value < 0 else "+" if sign == "+" else " " if sign == " " else ""
        if zero and align is None:
            padding = max(0, width - len(sign_text) - len(body))
            return sign_text + "0" * padding + body
        body = sign_text + body
        default_align = ">"
    else:
        if kind not in (None, "s") or sign is not None or align == "=":
            raise TemplateError("invalid_format")
        clusters = graphemes(value)
        body = "".join(clusters[:precision]) if precision is not None else value
        default_align = "<"
        if zero and align is None:
            fill = "0"
    if zero and align is None and fill == " ":
        fill = "0"
    padding = max(0, width - len(graphemes(body)))
    if padding == 0:
        return body
    a = align or default_align
    if a == "<":
        return body + fill * padding
    if a == "^":
        left = padding // 2
        return fill * left + body + fill * (padding - left)
    return fill * padding + body


def _render_field(field_text: str, context: dict) -> str:
    name, _, spec = field_text.partition(":")
    has_spec = ":" in field_text
    if not name or not all(_is_letter(c) or _is_number(c) or c == "_" for c in name) or _is_number(name[0]):
        if not name or _is_number(name[0]):
            raise TemplateError("invalid_format")
        raise TemplateError("unknown_variable", name)
    if name not in context:
        raise TemplateError("unknown_variable", name)
    return _apply(spec if has_spec else "", context[name])


def expand(template: str, context: dict) -> str:
    chars = graphemes(template) + ["\0"]
    out = ""
    i = 0
    while i < len(chars) - 1:
        c = chars[i]
        if c == "{":
            if chars[i + 1] == "{":
                out += "{"
                i += 2
                continue
            try:
                close = chars.index("}", i + 1)
            except ValueError:
                raise TemplateError("invalid_format")
            field_chars = chars[i + 1:close]
            if "{" in field_chars:
                raise TemplateError("invalid_format")
            out += _render_field("".join(field_chars), context)
            i = close + 1
        elif c == "}":
            if chars[i + 1] != "}":
                raise TemplateError("invalid_format")
            out += "}"
            i += 2
        else:
            out += c
            i += 1
    return out


def template_context(stem: str, index: int, start: int, end: int, name: str = "", note: str = "",
                     date: str = "20260916", time: str = "1430") -> dict:
    return {
        "stem": sanitize(stem, "clip"),
        "index": index,
        "start_tc": tc_for_filename(start),
        "end_tc": tc_for_filename(end),
        "duration": tc_for_filename(sub(end, start)),
        "name": "" if not trim(name, _is_ws) else sanitize(name, ""),
        "note": "" if not trim(note, _is_ws) else sanitize(note, ""),
        "date": date,
        "time": time,
    }


def render(template: str, stem: str, index: int, start: int, end: int, name: str = "", note: str = "") -> str:
    context = template_context(stem, index, start, end, name, note)
    for candidate in [template, DEFAULT_TEMPLATE]:
        if not trim(candidate, _is_ws):
            continue
        try:
            expanded = expand(candidate, context)
        except TemplateError:
            continue
        result = sanitize(expanded, "")
        if result:
            return result
    return f"{sanitize(stem, 'clip')}_{index:02d}"


def validation_error(template: str) -> str:
    trimmed = trim(template, _is_ws)
    if not trimmed:
        return "none"
    try:
        rendered = expand(trimmed, template_context("sample", 1, 0, from_seconds(1)))
    except TemplateError as error:
        return "unknown_variable:" + error.name if error.code == "unknown_variable" else "invalid_format"
    return "empty_name" if not sanitize(rendered, "") else "none"


def output_filename(clip_name: str, stem: str, index: int, ext: str, template: str, start: int, end: int,
                    note: str = "") -> str:
    base = (render(template, stem, index, start, end, clip_name, note) if not trim(clip_name, _is_ws)
            else sanitize(clip_name))
    return base + (ext if ext.startswith(".") else "." + ext)


# ---------------------------------------------------------------------------
# §5 編集状態・カット
# ---------------------------------------------------------------------------

@dataclass
class Clip:
    id: str
    start: int
    end: int
    name: str = ""
    note: str = ""
    seq: int = 0
    enabled: bool = True

    def __post_init__(self):
        if self.start > self.end:
            self.start, self.end = self.end, self.start

    @property
    def duration(self) -> int:
        return sub(self.end, self.start)


@dataclass
class EditState:
    clips: list[Clip] = field(default_factory=list)
    in_point: Optional[int] = None
    out_point: Optional[int] = None
    last_seq: int = 0
    _next_id: int = 0

    def add(self, clip: Clip) -> int:
        item = replace(clip)
        if item.seq <= 0:
            self.last_seq += 1
            item.seq = self.last_seq
        else:
            self.last_seq = max(self.last_seq, item.seq)
        self.clips.append(item)
        return len(self.clips) - 1

    def new_id(self) -> str:
        self._next_id += 1
        return f"new{self._next_id}"

    def split(self, index: int, time: int) -> bool:
        if not 0 <= index < len(self.clips):
            return False
        clip = self.clips[index]
        if not (add(clip.start, MIN_CLIP) <= time <= sub(clip.end, MIN_CLIP)):
            return False
        head = replace(clip, end=time)
        self.last_seq += 1
        tail = Clip(self.new_id(), time, clip.end, clip.name, clip.note, self.last_seq, clip.enabled)
        self.clips[index] = head
        self.clips.insert(index + 1, tail)
        return True

    def apply_cut(self, plan: dict) -> None:
        if plan["base"] is not None:
            low, high = plan["base"]
            if not (add(low, MIN_CLIP) <= plan["at"] <= sub(high, MIN_CLIP)):
                return
            self.add(Clip(self.new_id(), low, plan["at"]))
            self.add(Clip(self.new_id(), plan["at"], high))
            return
        indices = sorted((i for i, c in enumerate(self.clips) if c.id in plan["targets"]), reverse=True)
        for index in indices:
            self.split(index, plan["at"])

    def clamp(self, duration: int) -> tuple[int, int]:
        if duration <= 0:
            return (0, 0)
        removed = trimmed = 0
        kept = []
        for clip in self.clips:
            start, end = clamp(clip.start, 0, duration), clamp(clip.end, 0, duration)
            if sub(end, start) < MIN_CLIP:
                removed += 1
                continue
            if (start, end) != (clip.start, clip.end):
                trimmed += 1
            kept.append(replace(clip, start=start, end=end))
        self.clips = kept
        if self.in_point is not None:
            self.in_point = clamp(self.in_point, 0, duration)
        if self.out_point is not None:
            self.out_point = clamp(self.out_point, 0, duration)
        return (removed, trimmed)


def _lower_bound(values: list[int], value: int, low: int = 0, high: Optional[int] = None) -> int:
    high = len(values) if high is None else high
    while low < high:
        mid = (low + high) // 2
        if values[mid] < value:
            low = mid + 1
        else:
            high = mid
    return low


def _upper_bound(values: list[int], value: int, low: int = 0, high: Optional[int] = None) -> int:
    high = len(values) if high is None else high
    while low < high:
        mid = (low + high) // 2
        if values[mid] <= value:
            low = mid + 1
        else:
            high = mid
    return low


def at_or_before(values: list[int], time: int) -> Optional[int]:
    index = _upper_bound(values, time)
    return values[index - 1] if index > 0 else None


def nearest_keyframe(keyframes: list[int], time: int, tolerance: Optional[int] = None,
                     low: Optional[int] = None, high: Optional[int] = None) -> Optional[int]:
    if not keyframes:
        return None
    first = _lower_bound(keyframes, low) if low is not None else 0
    stop = _upper_bound(keyframes, high) if high is not None else len(keyframes)
    if first >= stop:
        return None
    index = _lower_bound(keyframes, time, first, stop)
    best = keyframes[index] if index < stop else None
    if index > first:
        before = keyframes[index - 1]
        if best is None or magnitude(sub(time, before)) < magnitude(sub(best, time)):
            best = before
    if best is None:
        return None
    if tolerance is not None and magnitude(sub(best, time)) > tolerance:
        return None
    return best


def plan_cut(clips: list[Clip], time: int, region: tuple[int, int],
             keyframes: Optional[list[int]] = None, snap_enabled: bool = False) -> Optional[dict]:
    targets = [c for c in clips if c.start < time < c.end]
    base = None
    if targets:
        low = max(c.start for c in targets)
        high = min(c.end for c in targets)
    else:
        low, high = region
        if not (low < time < high):
            return None
        for clip in clips:
            if clip.end <= time:
                low = max(low, clip.end)
            elif clip.start >= time:
                high = min(high, clip.start)
        base = (low, high)
    inner_low, inner_high = add(low, MIN_CLIP), sub(high, MIN_CLIP)
    if inner_low > inner_high:
        return None
    at = time
    if snap_enabled and keyframes:
        found = nearest_keyframe(keyframes, time, SNAP_TOLERANCE, inner_low, inner_high)
        at = found if found is not None else time
    if not (inner_low <= at <= inner_high):
        return None
    return {"at": at, "raw": time, "low": low, "high": high, "targets": [c.id for c in targets], "base": base}


# ---------------------------------------------------------------------------
# §6 タイムライン・書き出し方式
# ---------------------------------------------------------------------------

def source_ranges(durations: list[int], start: int, end: int) -> list[dict]:
    if start > end:
        start, end = end, start
    if end <= start:
        return []
    parts, cursor = [], 0
    for index, duration in enumerate(durations):
        if duration > 0:
            parts.append((index, cursor, duration))
            cursor = add(cursor, duration)
    epsilon = microseconds(100)
    result = []
    for index, part_start, duration in parts:
        part_end = add(part_start, duration)
        low, high = max(start, part_start), min(end, part_end)
        if sub(high, low) <= epsilon:
            continue
        result.append({"part": index, "start": sub(low, part_start), "end": sub(high, part_start), "timeline_start": low})
    if not result and parts:
        lo, hi = 0, len(parts) - 1
        while lo < hi:
            mid = (lo + hi) // 2
            if start < add(parts[mid][1], parts[mid][2]):
                hi = mid
            else:
                lo = mid + 1
        index, part_start, _ = parts[lo]
        a, b = max(0, sub(start, part_start)), max(0, sub(end, part_start))
        result.append({"part": index, "start": min(a, b), "end": max(a, b), "timeline_start": start})
    return result


def reencode_reason(settings: dict) -> Optional[str]:
    audio = settings.get("audio_mode", "both")
    if audio in ("audio_mp3", "audio_aac", "audio_wav"):
        return "wav_conversion" if audio == "audio_wav" else "audio_conversion"
    preset = settings.get("video_preset", "original")
    if preset == "gif":
        return "gif_conversion"
    if preset in ("p720", "p480"):
        return "resolution_change"
    if settings.get("crop"):
        return "crop"
    return None


def decide_segment(start: int, end: int, keyframes: list[int], settings: dict, capability: Optional[str]) -> dict:
    """capability: None なら無劣化コピー可、文字列なら不可の理由コード。"""
    reason = reencode_reason(settings)
    if reason:
        return {"method": "reencode", "reason": reason, "start": start, "end": end}
    if not settings.get("stream_copy", True):
        return {"method": "reencode", "reason": "stream_copy_off", "start": start, "end": end}
    if capability is not None:
        return {"method": "reencode", "reason": capability, "start": start, "end": end}
    keyframe = at_or_before(keyframes, start)
    if keyframe is None and start == 0:
        keyframe = 0
    if keyframe is None:
        return {"method": "reencode", "reason": "no_keyframe_info", "start": start, "end": end}
    if keyframe == start:
        return {"method": "passthrough_exact", "start": start, "end": end}
    if settings.get("cut_accuracy", "round_to_keyframe") == "round_to_keyframe":
        return {"method": "passthrough_rounded", "shift": sub(start, keyframe), "start": keyframe, "end": end}
    return {"method": "reencode", "reason": "start_off_keyframe", "start": start, "end": end}


def decide_output(segments: list[tuple[int, int, list[int]]], settings: dict, capability: Optional[str]) -> dict:
    decisions = [decide_segment(s, e, k, settings, capability) for s, e, k in segments]
    reencode = next((d for d in decisions if d["method"] == "reencode"), None)
    if reencode:
        return {"method": "reencode", "reason": reencode["reason"],
                "segments": [{"start": s, "end": e} for s, e, _ in segments]}
    shifts = [d["shift"] for d in decisions if d["method"] == "passthrough_rounded"]
    out = {"method": "passthrough_rounded" if shifts else "passthrough_exact",
           "segments": [{"start": d["start"], "end": d["end"]} for d in decisions]}
    if shifts:
        out["shift"] = max(shifts)
    return out


def pixel_rect(crop: tuple[float, float, float, float], width: int, height: int) -> Optional[dict]:
    if width <= 0 or height <= 0:
        return None

    def even(v: float) -> int:
        return trunc_div(int(round_half_away(v)), 2) * 2

    x, y, w, h = crop
    px, py, pw, ph = even(x * width), even(y * height), even(w * width), even(h * height)
    px = max(0, min(px, max(0, width - 2)))
    py = max(0, min(py, max(0, height - 2)))
    pw = max(2, min(pw, width - px))
    ph = max(2, min(ph, height - py))
    if pw >= width and ph >= height:
        return None
    return {"x": px, "y": py, "width": pw, "height": ph}


AUDIO_EXT = {"audio_mp3": ".mp3", "audio_aac": ".m4a", "audio_wav": ".wav"}
CONTAINER_EXT = {"mp4": ".mp4", "mov": ".mov", "mkv": ".mkv", "webm": ".webm"}


def output_extension(settings: dict, source_extension: str) -> str:
    audio = settings.get("audio_mode", "both")
    if audio in AUDIO_EXT:
        return AUDIO_EXT[audio]
    if settings.get("video_preset") == "gif":
        return ".gif"
    container = settings.get("container", "same_as_source")
    if container != "same_as_source":
        return CONTAINER_EXT[container]
    ext = source_extension.lower()
    if not ext:
        return ".mp4"
    return ext if ext.startswith(".") else "." + ext


# ---------------------------------------------------------------------------
# §7 プロジェクトファイル（読み込み）
# ---------------------------------------------------------------------------

FORMAT_VERSION = 2
MAX_TIME = from_seconds(100 * 365.25 * 86_400)
MAX_SEQUENCE = 1_000_000_000
MAX_TEXT = 1000
MAX_TEMPLATE = 1024

RAW = {
    "container": {"元と同じ": "same_as_source", ".mp4": "mp4", ".mov": "mov", ".mkv": "mkv", ".webm": "webm"},
    "audio_mode": {"映像＋音声（標準）": "both", "映像のみ（無音）": "video_only", "音声のみ（MP3）": "audio_mp3",
                   "音声のみ（AAC）": "audio_aac", "音声のみ（WAV）": "audio_wav"},
    "video_preset": {"元の解像度": "original", "720p (HD)": "p720", "480p (SD)": "p480", "GIF アニメ": "gif"},
    "cut_accuracy": {"キーフレームに丸めて無劣化": "round_to_keyframe", "正確さ優先（必要なら再エンコード）": "exact"},
    "codec": {"H.264": "h264", "HEVC (H.265)": "hevc"},
    "mode": {"単一": "single", "複数一括": "batch"},
}


class ProjectError(Exception):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def _is_json_number(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _bounded_int(value, low: int, high: int) -> Optional[int]:
    if _is_json_number(value):
        d = float(value)
        if not math.isfinite(d) or d != round_half_away(d) or d < low or d > high:
            return None
        return int(value)
    if isinstance(value, str):
        # Swift の Int(String): 先頭に + か - が 1 つまで、あとは ASCII の数字だけ
        text = trim(value, _is_ws)
        digits = text[1:] if text[:1] in ("+", "-") else text
        if _ascii_digits(digits):
            number = int(text)
            if low <= number <= high:
                return number
    return None


def _double(value) -> Optional[float]:
    if _is_json_number(value):
        return float(value)
    if isinstance(value, str):
        try:
            if value != value.strip():
                return None
            return float(value)
        except ValueError:
            return None
    return None


def _time(d: dict, flicks_key: str, seconds_key: str) -> Optional[int]:
    value = d.get(flicks_key)
    if _is_json_number(value):
        approx = float(value)
        if math.isfinite(approx) and abs(approx) <= float(MAX_TIME):
            return int(value) if isinstance(value, int) else int(approx)  # int64Value（0 方向へ切り捨て）
    seconds = _double(d.get(seconds_key)) if seconds_key in d else None
    if seconds is not None and math.isfinite(seconds) and abs(seconds) <= seconds_of(MAX_TIME):
        return from_seconds(seconds)
    return None


def _text(value) -> str:
    if not isinstance(value, str):
        return ""
    clusters = graphemes(value)
    return "".join(clusters[:MAX_TEXT]) if len(clusters) > MAX_TEXT else value


def _valid_crop(values: list[float]) -> Optional[list[float]]:
    x, y, w, h = values
    if not all(math.isfinite(v) and 0 <= v <= 1 for v in values):
        return None
    if w <= 0 or h <= 0 or x + w > 1 + 1e-6 or y + h > 1 + 1e-6:
        return None
    return values


def decode_project(payload) -> dict:
    """読み込んだ結果（パスに関わる sources / output_dir は除く）。"""
    if not isinstance(payload, dict):
        raise ProjectError("malformed")
    if "format" in payload:
        version = _bounded_int(payload["format"], 0, 10_000)
        if version is None:
            raise ProjectError("malformed")
        if version > FORMAT_VERSION:
            raise ProjectError(f"newer_format:{version}")
    edit = payload.get("edit") if isinstance(payload.get("edit"), dict) else {}
    state = EditState()
    clips_raw = edit.get("clips") if isinstance(edit.get("clips"), list) else []
    for raw in clips_raw:
        if not isinstance(raw, dict):
            continue
        start = _time(raw, "start_flicks", "start")
        start = 0 if start is None else start
        end = _time(raw, "end_flicks", "end")
        if end is None:
            continue
        enabled = raw.get("enabled") if isinstance(raw.get("enabled"), bool) else True
        seq = _bounded_int(raw.get("seq"), 0, MAX_SEQUENCE) if "seq" in raw else None
        state.add(Clip(state.new_id(), start, end, _text(raw.get("name")), _text(raw.get("note")), seq or 0, enabled))
    in_point = _time(edit, "in_flicks", "in_point")
    out_point = _time(edit, "out_flicks", "out_point")
    position = _time(edit, "position_flicks", "position")
    export = payload.get("export") if isinstance(payload.get("export"), dict) else {}

    def raw_enum(key: str, source: dict, default: str) -> str:
        value = source.get(key)
        return RAW[key].get(value, default) if isinstance(value, str) else default

    def boolean(source: dict, key: str, default: bool) -> bool:
        value = source.get(key)
        return value if isinstance(value, bool) else default

    template = export.get("name_template") if isinstance(export.get("name_template"), str) else ""
    if not template or len(graphemes(template)) > MAX_TEMPLATE:
        template = DEFAULT_TEMPLATE
    crop = None
    raw_crop = export.get("crop")
    if isinstance(raw_crop, list) and len(raw_crop) == 4:
        values = [v for v in (_double(x) for x in raw_crop) if v is not None]
        if len(values) == 4:
            crop = _valid_crop(values)
    view = payload.get("view") if isinstance(payload.get("view"), dict) else {}
    mode = raw_enum("mode", view, "batch" if state.clips else "single")
    return {
        "clips": [{"start": c.start, "end": c.end, "name": c.name, "note": c.note, "seq": c.seq, "enabled": c.enabled}
                  for c in state.clips],
        "in_point": in_point,
        "out_point": out_point,
        "position": 0 if position is None else position,
        "export": {
            "container": raw_enum("container", export, "same_as_source"),
            "audio_mode": raw_enum("audio_mode", export, "both"),
            "video_preset": raw_enum("video_preset", export, "original"),
            "stream_copy": boolean(export, "stream_copy", True),
            "cut_accuracy": raw_enum("cut_accuracy", export, "round_to_keyframe"),
            "codec": raw_enum("codec", export, "h264"),
            "name_template": template,
            "merge_clips": boolean(export, "merge_clips", False),
            "crop": crop,
        },
        "snap_keyframes": boolean(export, "snap_keyframes", True),
        "mode": mode,
        "show_waveform": boolean(view, "show_waveform", True),
        "loop": boolean(view, "loop", False),
    }
