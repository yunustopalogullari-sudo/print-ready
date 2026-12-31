#!/usr/bin/env python3
"""print-ready: measure whether a PDF or image is ready for a print shop, and fix what is mechanical.

  preflight.py check   FILE --size A5 [--bleed 3] [--min-dpi 300] [--color cmyk] [--json]
  preflight.py fix     FILE -o OUT.pdf --size A5 --add-bleed mirror [--to-cmyk] [--embed-fonts]
  preflight.py preview FILE -o out.png --size A5

Needs Python 3.10+, pypdf and Pillow. Uses Ghostscript (gs) and poppler (pdftoppm) when present.
Makes no network calls. MIT licence.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
from collections import Counter
from pathlib import Path

try:
    from PIL import Image, ImageChops, ImageDraw, ImageFont, ImageOps, ImageStat
    from pypdf import PdfReader, PdfWriter
    from pypdf.generic import (ArrayObject, BooleanObject, ContentStream, DecodedStreamObject,
                               DictionaryObject, FloatObject, NameObject, NumberObject, StreamObject)
except ImportError as exc:
    sys.exit(f"Missing Python package: {exc.name}. Install with: pip install pypdf Pillow")

VERSION = "0.1.0"
SCHEMA = 1
MM = 72 / 25.4  # points per millimetre
TOL = 0.5  # mm, on a full width or height
Image.MAX_IMAGE_PIXELS = None  # print files are legitimately huge; the input is the user's own file

SIZES = {"A0": (841, 1189), "A1": (594, 841), "A2": (420, 594), "A3": (297, 420), "A4": (210, 297),
         "A5": (148, 210), "A6": (105, 148), "A7": (74, 105), "DL": (99, 210),
         "LETTER": (215.9, 279.4), "LEGAL": (215.9, 355.6), "TABLOID": (279.4, 431.8)}
RASTER = {".jpg", ".jpeg", ".png", ".tif", ".tiff", ".webp"}
BASE_FONTS = re.compile(r"^(Helvetica|Arial|Times|Courier|Symbol|ZapfDingbats)", re.I)
PASS, WARN, FAIL, INFO, SKIP = "PASS", "WARN", "FAIL", "INFO", "SKIPPED"


class ToolError(Exception):
    """Usage or I/O problem: exit code 1."""


# ---------------------------------------------------------------- helpers

def parse_size(text):
    if text.upper() in SIZES:
        return tuple(float(v) for v in SIZES[text.upper()])
    m = re.fullmatch(r"(\d+(?:\.\d+)?)\s*[xX×]\s*(\d+(?:\.\d+)?)\s*(?:mm)?", text.strip())
    if not m or not float(m[1]) or not float(m[2]):
        raise argparse.ArgumentTypeError(f"'{text}' is not a size. Use A5, DL or WxH in mm, e.g. 85x55")
    return float(m[1]), float(m[2])


def num(v):
    return f"{v:.1f}".rstrip("0").rstrip(".")


def dims(w, h):
    return f"{num(w)} x {num(h)} mm"


def near(a, b, tol=TOL):
    return abs(a - b) <= tol


def size_name(w, h):
    for name, (a, b) in SIZES.items():
        for extra, label in ((0, name), (6, f"{name} + 3 mm bleed")):
            if (near(w, a + extra) and near(h, b + extra)) or (near(w, b + extra) and near(h, a + extra)):
                return label
    return None


def orient(target, w, h, strict=False):
    """Turn the target to match the page unless the caller insists on its orientation."""
    tw, th = target
    return (th, tw) if not strict and (tw > th) != (w > h) and tw != th else (tw, th)


def resolve(obj):
    return obj.get_object() if obj is not None and hasattr(obj, "get_object") else obj


def mul(m, n):
    """Matrix product m x n, PDF row-vector convention: m is applied first."""
    a, b, c, d, e, f = m
    A, B, C, D, E, F = n
    return (a * A + b * C, a * B + b * D, c * A + d * C, c * B + d * D,
            e * A + f * C + E, e * B + f * D + F)


def bbox(m, x0=0.0, y0=0.0, x1=1.0, y1=1.0):
    pts = [(x * m[0] + y * m[2] + m[4], x * m[1] + y * m[3] + m[5]) for x in (x0, x1) for y in (y0, y1)]
    xs, ys = zip(*pts)
    return min(xs), min(ys), max(xs), max(ys)


def plural(n, word):
    return f"{n} {word}" + ("" if n == 1 else "s")


def pages_text(pages):
    pages = sorted(set(pages))
    shown = ", ".join(map(str, pages[:8])) + (", ..." if len(pages) > 8 else "")
    return ("page " if len(pages) == 1 else "pages ") + shown


# ---------------------------------------------------------------- PDF content walker

def color_space(cs, res, depth=0):
    """Return (family, spot_names, icc_stream_or_None)."""
    cs = resolve(cs)
    if cs is None or depth > 6:
        return "unknown", [], None
    if isinstance(cs, str):
        simple = {"/DeviceRGB": "rgb", "/RGB": "rgb", "/CalRGB": "rgb", "/DeviceCMYK": "cmyk", "/CMYK": "cmyk",
                  "/DeviceGray": "gray", "/G": "gray", "/CalGray": "gray", "/Pattern": "pattern", "/Lab": "lab"}
        if cs in simple:
            return simple[cs], [], None
        named = resolve((resolve(res.get("/ColorSpace")) or {}).get(cs))
        return color_space(named, res, depth + 1) if named is not None else ("unknown", [], None)
    if not isinstance(cs, list) or not cs:
        return "unknown", [], None
    kind = resolve(cs[0])
    if kind == "/ICCBased":
        stream = resolve(cs[1])
        return {1: "gray", 3: "rgb", 4: "cmyk"}.get(int(stream.get("/N", 0)), "unknown"), [], stream
    if kind in ("/Indexed", "/I"):
        return color_space(cs[1], res, depth + 1)
    if kind in ("/Separation", "/DeviceN"):
        names = resolve(cs[1])
        names = [str(resolve(n)) for n in names] if isinstance(names, list) else [str(names)]
        process = {"/Cyan", "/Magenta", "/Yellow", "/Black", "/All", "/None"}
        spots = [n[1:] for n in names if n not in process]
        return ("spot" if spots else "cmyk"), spots, None
    return color_space(kind, res, depth + 1)


class Font:
    def __init__(self, obj):
        self.kind = obj.get("/Subtype")
        self.name = str(obj.get("/BaseFont", "/unnamed"))[1:]
        self.base = re.sub(r"^[A-Z]{6}\+", "", self.name)
        self.wide = self.kind == "/Type0"
        self.scale = 0.001
        desc_holder = obj
        self.widths, self.default = {}, 500.0
        if self.wide:
            desc_holder = resolve(resolve(obj["/DescendantFonts"])[0])
            self.default = float(resolve(desc_holder.get("/DW", 1000)))
            self._cid_widths(resolve(desc_holder.get("/W")) or [])
        else:
            first = int(resolve(obj.get("/FirstChar", 0)))
            for i, w in enumerate(resolve(obj.get("/Widths")) or []):
                self.widths[first + i] = float(resolve(w))
        if self.kind == "/Type3":
            self.scale = abs(float(resolve(obj.get("/FontMatrix", [0.001]))[0]))
        desc = resolve(desc_holder.get("/FontDescriptor")) or {}
        self.embedded = self.kind == "/Type3" or any(k in desc for k in ("/FontFile", "/FontFile2", "/FontFile3"))
        self.unicode = self._to_unicode(resolve(obj.get("/ToUnicode")))

    def _cid_widths(self, w):
        i = 0
        while i + 1 < len(w):
            start, second = int(resolve(w[i])), resolve(w[i + 1])
            if isinstance(second, list):
                self.widths.update({start + k: float(resolve(v)) for k, v in enumerate(second)})
                i += 2
            elif i + 2 < len(w):
                value = float(resolve(w[i + 2]))
                self.widths.update({c: value for c in range(start, min(int(second), start + 65535) + 1)})
                i += 3
            else:
                break

    @staticmethod
    def _to_unicode(stream):
        table = {}
        if not isinstance(stream, StreamObject):
            return table

        def text(h):
            return bytes.fromhex(h if len(h) % 4 == 0 else h.zfill(4)).decode("utf-16-be", "ignore")
        try:
            data = stream.get_data().decode("latin-1")
            for block in re.findall(r"beginbfchar(.*?)endbfchar", data, re.S):
                for a, b in re.findall(r"<([0-9A-Fa-f]+)>\s*<([0-9A-Fa-f]+)>", block):
                    table[int(a, 16)] = text(b)
            for block in re.findall(r"beginbfrange(.*?)endbfrange", data, re.S):
                for a, b, c in re.findall(r"<([0-9A-Fa-f]+)>\s*<([0-9A-Fa-f]+)>\s*<([0-9A-Fa-f]+)>", block):
                    for k in range(min(int(b, 16) - int(a, 16) + 1, 65536)):
                        table[int(a, 16) + k] = chr(min(int(c, 16) + k, 0x10FFFF)) if len(c) <= 4 else text(c)
                for a, _b, arr in re.findall(r"<([0-9A-Fa-f]+)>\s*<([0-9A-Fa-f]+)>\s*\[(.*?)\]", block, re.S):
                    for k, h in enumerate(re.findall(r"<([0-9A-Fa-f]+)>", arr)):
                        table[int(a, 16) + k] = text(h)
        except Exception:  # a broken ToUnicode map only costs us the snippet text
            pass
        return table

    def codes(self, raw):
        return [raw[i] << 8 | raw[i + 1] for i in range(0, len(raw) - 1, 2)] if self.wide else list(raw)

    def decode(self, codes):
        if self.wide:
            return "".join(self.unicode.get(c, "?") for c in codes)
        return "".join(self.unicode.get(c) or bytes([c]).decode("cp1252", "replace") for c in codes)


class State:
    def __init__(self, ctm):
        self.ctm, self.fill, self.stroke = ctm, ("gray", (0.0,)), ("gray", (0.0,))
        self.fill_spots, self.stroke_spots = [], []
        self.lw, self.font, self.fs = 1.0, None, 0.0
        self.tc = self.tw = self.tl = self.rise = 0.0
        self.tz, self.tr = 1.0, 0

    def copy(self):
        new = State.__new__(State)
        new.__dict__.update(self.__dict__)
        return new


class Walker:
    """Interpret one page's content streams and record what gets painted, in unscaled page points."""

    def __init__(self, reader, page, number, unit):
        self.reader, self.number, self.unit = reader, number, unit
        self.images, self.texts, self.fonts, self.colors = [], [], {}, Counter()
        self.spots, self.transparency, self.hairlines, self.icc = set(), set(), [], {}
        self.errors = []
        self._fontcache, self._patterns = {}, set()
        self._pen = (math.inf, math.inf)  # where the last text run ended
        res = resolve(page.get("/Resources")) or {}
        try:
            if page.get_contents() is not None:
                self.walk(page["/Contents"], res, (1, 0, 0, 1, 0, 0), 0)
        except Exception as exc:
            self.errors.append(f"page {number}: {type(exc).__name__}: {exc}")

    # -- colour
    def note_color(self, state, stroke=False):
        family, _values = state.stroke if stroke else state.fill
        self.colors[family] += 1
        self.spots.update(state.stroke_spots if stroke else state.fill_spots)

    def space(self, cs, res):
        family, spots, icc = color_space(cs, res)
        if icc is not None:
            self.icc.setdefault(id(icc), icc)
        return family, spots, icc

    def shading(self, sh, res):
        family, spots, _ = self.space((resolve(sh) or {}).get("/ColorSpace"), res)
        self.colors[family] += 1
        self.spots.update(spots)

    def pattern(self, name, res, base, depth):
        pat = resolve((resolve(res.get("/Pattern")) or {}).get(name))
        if pat is None or id(pat) in self._patterns:
            return
        self._patterns.add(id(pat))
        if pat.get("/PatternType") == 2:
            self.shading(pat.get("/Shading"), res)
        elif isinstance(pat, StreamObject):
            m = tuple(float(resolve(v)) for v in resolve(pat.get("/Matrix", [1, 0, 0, 1, 0, 0])))
            self.walk(pat, resolve(pat.get("/Resources")) or res, mul(m, base), depth + 1)

    # -- painted objects
    def image(self, state, x, res, name, inline=False):
        get = (lambda *k: next((resolve(x[i]) for i in k if i in x), None))
        px, py = int(get("/Width", "/W") or 0), int(get("/Height", "/H") or 0)
        m = state.ctm
        w, h = math.hypot(m[0], m[1]) * self.unit, math.hypot(m[2], m[3]) * self.unit
        if not px or not py or w <= 0 or h <= 0:
            return
        icc_state = None
        if get("/ImageMask", "/IM"):
            family = "mask"
            self.note_color(state)
        else:
            family, spots, icc = self.space(get("/ColorSpace", "/CS"), res)
            self.spots.update(spots)
            if icc is not None:
                icc_state = icc_problem(icc)
        if get("/SMask") is not None:
            self.transparency.add("soft mask")
        self.images.append({"page": self.number, "name": str(name).lstrip("/"), "pixels": [px, py],
                            "placed_mm": [round(w / MM, 1), round(h / MM, 1)],
                            "dpi": round(min(px / (w / 72), py / (h / 72)), 1),
                            "color": family, "icc_problem": icc_state, "bbox": bbox(m), "inline": inline})

    def show(self, state, tm, items):
        font = state.font
        start, codes_all, x = tm, [], 0.0
        for item in items:
            if isinstance(item, (bytes, bytearray)):
                codes = font.codes(bytes(item)) if font else list(item)
                for c in codes:
                    w = (font.widths.get(c, font.default) * font.scale if font else 0.5) * state.fs
                    x += (w + state.tc + (state.tw if c == 32 and not (font and font.wide) else 0)) * state.tz
                codes_all += codes
            elif isinstance(item, (int, float)):
                x -= float(item) / 1000 * state.fs * state.tz
        text = font.decode(codes_all) if font else bytes(c & 255 for c in codes_all).decode("latin-1")
        if font and codes_all:
            self.fonts.setdefault(font.name, font)
        if text.strip() and state.tr not in (3, 7):
            if state.tr in (0, 2, 4, 6):
                self.note_color(state)
            if state.tr in (1, 2, 5, 6):
                self.note_color(state, True)
            m = mul(start, state.ctm)
            box = bbox(m, 0, -0.21 * state.fs + state.rise, x, 0.72 * state.fs + state.rise)
            em = max(0.01, state.fs * math.hypot(m[0], m[1]))
            gap = math.dist(self._pen, m[4:]) / em
            last = self.texts[-1] if self.texts else None
            if last and gap < 0.6 and last["fill"] == state.fill:  # many programs write one letter at a time
                last["text"] += (" " if gap > 0.15 and not last["text"].endswith(" ") else "") + text
                last["bbox"] = (*map(min, last["bbox"][:2], box[:2]), *map(max, last["bbox"][2:], box[2:]))
            else:
                self.texts.append({"page": self.number, "text": text, "bbox": box, "fill": state.fill})
            self._pen = (m[0] * x + m[4], m[1] * x + m[5])
        return mul((1, 0, 0, 1, x, 0), tm)

    # -- interpreter
    def walk(self, stream, res, ctm, depth):
        if depth > 12:
            return
        content = ContentStream(resolve(stream), self.reader, "bytes")
        s, stack, base = State(ctm), [], ctm
        tm = tlm = (1, 0, 0, 1, 0, 0)
        for args, op in content.operations:
            try:
                if op == b"q":
                    stack.append(s.copy())
                elif op == b"Q":
                    s = stack.pop() if stack else s
                elif op == b"cm":
                    s.ctm = mul(tuple(map(float, args)), s.ctm)
                elif op in (b"g", b"rg", b"k", b"G", b"RG", b"K"):
                    value = ({1: "gray", 3: "rgb", 4: "cmyk"}[len(args)], tuple(map(float, args)))
                    if op.islower():
                        s.fill, s.fill_spots = value, []
                    else:
                        s.stroke, s.stroke_spots = value, []
                elif op in (b"cs", b"CS"):
                    family, spots, _ = self.space(args[0], res)
                    if op == b"cs":
                        s.fill, s.fill_spots = (family, ()), spots
                    else:
                        s.stroke, s.stroke_spots = (family, ()), spots
                elif op in (b"sc", b"scn", b"SC", b"SCN"):
                    if args and isinstance(args[-1], NameObject):
                        self.pattern(args[-1], res, base, depth)
                    else:
                        value = tuple(map(float, args))
                        if op.islower():
                            s.fill = (s.fill[0], value)
                        else:
                            s.stroke = (s.stroke[0], value)
                elif op == b"w":
                    s.lw = float(args[0])
                elif op == b"gs":
                    self.ext_gstate(s, resolve((resolve(res.get("/ExtGState")) or {}).get(args[0])) or {})
                elif op in (b"f", b"F", b"f*"):
                    self.note_color(s)
                elif op in (b"S", b"s", b"B", b"B*", b"b", b"b*"):
                    if op not in (b"S", b"s"):
                        self.note_color(s)
                    self.note_color(s, True)
                    width = s.lw * math.sqrt(abs(s.ctm[0] * s.ctm[3] - s.ctm[1] * s.ctm[2])) * self.unit
                    if width < 0.249:
                        self.hairlines.append(width)
                elif op == b"sh":
                    self.shading((resolve(res.get("/Shading")) or {}).get(args[0]), res)
                elif op == b"BI" or op == b"INLINE IMAGE":
                    self.image(s, args["settings"], res, "inline", True)
                elif op == b"Do":
                    x = resolve((resolve(res.get("/XObject")) or {}).get(args[0]))
                    if x is None:
                        continue
                    if x.get("/Subtype") == "/Image":
                        self.image(s, x, res, args[0])
                    elif x.get("/Subtype") == "/Form":
                        m = tuple(float(resolve(v)) for v in resolve(x.get("/Matrix", [1, 0, 0, 1, 0, 0])))
                        self.walk(x, resolve(x.get("/Resources")) or res, mul(m, s.ctm), depth + 1)
                # -- text
                elif op == b"BT":
                    tm = tlm = (1, 0, 0, 1, 0, 0)
                elif op == b"Tf":
                    ref = (resolve(res.get("/Font")) or {}).get(args[0])
                    obj = resolve(ref)
                    if obj is not None and id(obj) not in self._fontcache:
                        self._fontcache[id(obj)] = Font(obj)
                    s.font, s.fs = self._fontcache.get(id(obj)), float(args[1])
                elif op == b"Tc":
                    s.tc = float(args[0])
                elif op == b"Tw":
                    s.tw = float(args[0])
                elif op == b"Tz":
                    s.tz = float(args[0]) / 100
                elif op == b"TL":
                    s.tl = float(args[0])
                elif op == b"Ts":
                    s.rise = float(args[0])
                elif op == b"Tr":
                    s.tr = int(args[0])
                elif op in (b"Td", b"TD"):
                    if op == b"TD":
                        s.tl = -float(args[1])
                    tm = tlm = mul((1, 0, 0, 1, float(args[0]), float(args[1])), tlm)
                elif op == b"Tm":
                    tm = tlm = tuple(map(float, args))
                elif op == b"T*":
                    tm = tlm = mul((1, 0, 0, 1, 0, -s.tl), tlm)
                elif op in (b"'", b'"'):
                    if op == b'"':
                        s.tw, s.tc = float(args[0]), float(args[1])
                    tlm = mul((1, 0, 0, 1, 0, -s.tl), tlm)
                    tm = self.show(s, tlm, args[-1:])
                elif op == b"Tj":
                    tm = self.show(s, tm, args)
                elif op == b"TJ":
                    tm = self.show(s, tm, args[0])
            except Exception as exc:
                self.errors.append(f"page {self.number}, operator {op.decode('latin-1')}: {type(exc).__name__}: {exc}")

    def ext_gstate(self, s, gs):
        for key in ("/ca", "/CA"):
            if key in gs and float(resolve(gs[key])) < 1:
                self.transparency.add("opacity")
        if resolve(gs.get("/SMask")) not in (None, "/None"):
            self.transparency.add("soft mask")
        mode = resolve(gs.get("/BM"))
        if mode is not None and mode not in ("/Normal", "/Compatible"):
            self.transparency.add("blend mode")
        if "/LW" in gs:
            s.lw = float(resolve(gs["/LW"]))


def icc_problem(stream):
    """An image whose ICC profile is broken can be drawn blank by one PDF engine and fine by another."""
    try:
        data = stream.get_data()
    except Exception as exc:
        return f"unreadable ({type(exc).__name__})"
    if not data:
        return "empty"
    if len(data) < 132 or data[36:40] != b"acsp":
        return "not a valid ICC profile"
    if int.from_bytes(data[:4], "big") > len(data):
        return "truncated"
    space = {b"RGB ": 3, b"CMYK": 4, b"GRAY": 1, b"Lab ": 3}.get(data[16:20])
    if space and space != int(stream.get("/N", 0)):
        return "wrong number of channels"
    return None


# ---------------------------------------------------------------- page geometry

def raw_box(page, key):
    obj = page.get(key)
    if obj is None and key in ("/MediaBox", "/CropBox"):
        obj = getattr(page, key[1:].lower(), None)
    if obj is None:
        return None
    v = [float(resolve(n)) for n in resolve(obj)]
    return min(v[0], v[2]), min(v[1], v[3]), max(v[0], v[2]), max(v[1], v[3])


class Geometry:
    """Page boxes in page units, and sizes in mm. `trim` is where the paper gets cut."""

    def __init__(self, page, target=None, strict=False):
        self.unit = float(resolve(page.get("/UserUnit", 1)))
        self.k = MM / self.unit  # page units per mm
        self.media = raw_box(page, "/MediaBox")
        self.rotate = int(resolve(page.get("/Rotate", 0)) or 0) % 360
        trim, bleed, crop = raw_box(page, "/TrimBox"), raw_box(page, "/BleedBox"), raw_box(page, "/CropBox")
        self.crop_smaller = crop is not None and any(abs(a - b) > self.k * TOL for a, b in zip(crop, self.media))
        self.has_trimbox = trim is not None and any(abs(a - b) > self.k * 0.1 for a, b in zip(trim, self.media))
        self.mw, self.mh = self.size(self.media)
        turned = self.rotate % 180 == 90
        self.target = None
        if target:
            # MediaBox is stored unrotated; a strict orientation refers to what the reader sees
            want = (target[1], target[0]) if strict and turned else target
            self.target = orient(want, self.mw, self.mh, strict)
        self.inferred = None
        self.trim = trim if self.has_trimbox else self.media
        if not self.has_trimbox and self.target:
            ex, ey = (self.mw - self.target[0]) / 2, (self.mh - self.target[1]) / 2
            if near(ex, ey, TOL / 2) and ex > TOL / 2:
                self.inferred = (ex + ey) / 2
                e = self.inferred * self.k
                m = self.media
                self.trim = (m[0] + e, m[1] + e, m[2] - e, m[3] - e)
        self.tw, self.th = self.size(self.trim)
        outer = self.media
        if self.has_trimbox and bleed is not None and any(abs(a - b) > self.k * 0.1 for a, b in zip(bleed, self.trim)):
            outer = (max(bleed[0], outer[0]), max(bleed[1], outer[1]), min(bleed[2], outer[2]), min(bleed[3], outer[3]))
        t = self.trim
        self.outer = outer
        self.bleeds = [max(0.0, v / self.k) for v in (t[0] - outer[0], t[1] - outer[1], outer[2] - t[2], outer[3] - t[3])]

    def size(self, box):
        return (box[2] - box[0]) / self.k, (box[3] - box[1]) / self.k

    @property
    def size_ok(self):
        return self.target is None or (near(self.tw, self.target[0]) and near(self.th, self.target[1]))


# ---------------------------------------------------------------- rendering

def tool(name):
    return shutil.which(name)


def run(cmd):
    p = subprocess.run([str(c) for c in cmd], capture_output=True, text=True, errors="replace")
    if p.returncode:
        raise ToolError(f"{Path(str(cmd[0])).name} failed: {(p.stderr or p.stdout).strip()[-400:]}")
    return p.stdout + p.stderr


def engines():
    """Renderers in order of preference, each a different PDF implementation."""
    found = [n for n, exe in (("poppler", "pdftoppm"), ("ghostscript", "gs")) if tool(exe)]
    if sys.platform == "darwin" and tool("sips"):
        found.insert(1 if found else 0, "macos")
    return found


class Renderer:
    """Render single pages, whole MediaBox, unrotated, at an exact pixel size."""

    def __init__(self, reader):
        self.reader = reader
        self.tmp = tempfile.TemporaryDirectory(prefix="print-ready-")
        self.dir = Path(self.tmp.name)
        self.singles = {}

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.tmp.cleanup()

    def single(self, index):
        if index not in self.singles:
            w = PdfWriter()
            page = w.add_page(self.reader.pages[index])
            page[NameObject("/Rotate")] = NumberObject(0)
            page[NameObject("/CropBox")] = page["/MediaBox"]
            path = self.dir / f"p{index}.pdf"
            w.write(path)
            g = Geometry(page)
            self.singles[index] = path, g.mw, g.mh
        return self.singles[index]

    def render(self, index, dpi=None, px=None, engine=None, cmyk=False):
        path, wmm, hmm = self.single(index)
        px = px or (max(1, round(wmm / 25.4 * dpi)), max(1, round(hmm / 25.4 * dpi)))
        engine = "ghostscript" if cmyk else engine or next((e for e in engines() if e != "macos"), None)
        if engine is None:
            raise ToolError("rendering needs poppler (pdftoppm) or Ghostscript (gs), and neither was found")
        out = self.dir / f"r{len(list(self.dir.iterdir()))}"
        if engine == "poppler":
            run([tool("pdftoppm"), "-singlefile", "-scale-to-x", px[0], "-scale-to-y", px[1], path, out])
            img = Image.open(f"{out}.ppm")  # raw pixels: much faster than letting poppler write PNG
        elif engine == "ghostscript":
            res = f"-r{px[0] / (wmm * MM / 72):.6f}x{px[1] / (hmm * MM / 72):.6f}"
            dev = ["-sDEVICE=tiff32nc"] if cmyk else ["-sDEVICE=png16m", "-dTextAlphaBits=4", "-dGraphicsAlphaBits=4"]
            run([tool("gs"), "-q", "-dNOPAUSE", "-dBATCH", "-dSAFER", *dev, res, f"-g{px[0]}x{px[1]}",
                 "-o", out, path])
            img = Image.open(out)
        else:
            run([tool("sips"), "-s", "format", "png", path, "--out", f"{out}.png"])
            img = Image.open(f"{out}.png").convert("RGBA")
            img = Image.alpha_composite(Image.new("RGBA", img.size, "white"), img)
        img.load()
        if not cmyk:
            img = img.convert("RGB")
        return img if img.size == px else img.resize(px)


def capped_dpi(wmm, hmm, dpi, megapixels):
    return min(dpi, math.sqrt(megapixels * 1e6 / (wmm * hmm)) * 25.4)


# ---------------------------------------------------------------- checks

class Report:
    def __init__(self, path, kind, spec):
        self.path, self.kind, self.spec = str(path), kind, spec
        self.checks, self.pages = [], []

    def add(self, cid, title, status, value, message, fix="", **measured):
        self.checks.append({"id": cid, "title": title, "status": status, "value": value,
                            "message": message, "fix": fix, "measured": measured})

    @property
    def verdict(self):
        states = {c["status"] for c in self.checks}
        return FAIL if FAIL in states else WARN if WARN in states else PASS

    def as_dict(self):
        return {"tool": "print-ready", "version": VERSION, "schema": SCHEMA, "file": self.path, "kind": self.kind,
                "verdict": self.verdict, "spec": self.spec, "pages": self.pages, "checks": self.checks}

    def text(self):
        s = self.spec
        size = dims(*s["size_mm"]) if s["size_mm"] else "not given (size is reported, not judged)"
        lines = [f"print-ready check: {self.path}",
                 f"  target: {size}, bleed {num(s['bleed_mm'])} mm, images >= {num(s['min_dpi'])} dpi, "
                 f"safe zone {num(s['safe_mm'])} mm, colour {s['color']}"]
        if s["assumed"]:
            lines.append(f"  assumed, not confirmed by a print shop: {', '.join(s['assumed'])}")
        for c in self.checks:
            lines.append(f"\n  {c['status']:<8}{c['title']}: {c['value']}")
            for part in (c["message"], f"Fix: {c['fix']}" if c["fix"] else ""):
                if part:
                    lines.append(wrap(part, 10))
        counts = Counter(c["status"] for c in self.checks)
        lines.append(f"\n  Verdict: {self.verdict} (" + ", ".join(
            f"{counts[k]} {k}" for k in (FAIL, WARN, PASS, INFO, SKIP) if counts[k]) + ")")
        return "\n".join(lines)


def wrap(text, indent, width=100):
    out, line = [], ""
    for word in text.split():
        if line and len(line) + len(word) + 1 > width - indent:
            out.append(line)
            line = word
        else:
            line = f"{line} {word}".strip()
    return "\n".join(" " * indent + part for part in out + [line])


def make_spec(a):
    assumed = [label for value, label in ((a.bleed, "bleed 3 mm"), (a.min_dpi, "300 dpi minimum"),
                                          (a.safe, "safe zone 3 mm")) if value is None]
    spec = {"size_mm": list(a.size) if a.size else None,
            "bleed_mm": 3.0 if a.bleed is None else a.bleed,
            "min_dpi": 300.0 if a.min_dpi is None else a.min_dpi,
            "safe_mm": 3.0 if a.safe is None else a.safe,
            "color": a.color, "max_ink": a.max_ink, "strict_orientation": a.strict_orientation, "assumed": assumed}
    spec["warn_dpi"] = max(a.warn_dpi or 0, spec["min_dpi"])
    if min(spec["bleed_mm"], spec["safe_mm"], spec["min_dpi"]) < 0:
        raise ToolError("--bleed, --safe and --min-dpi cannot be negative")
    return spec


def open_pdf(path):
    """Return (reader, encryption_message). The reader is None when the file cannot be opened."""
    try:
        reader = PdfReader(path)
        if reader.is_encrypted:
            try:
                ok = reader.decrypt("")
                len(reader.pages)
            except Exception as exc:
                return None, f"encrypted, and could not be opened ({type(exc).__name__})"
            return (reader, "encrypted (opens without a password)") if ok else (None, "needs a password")
        if not len(reader.pages):
            raise ToolError(f"{path}: the PDF has no pages")
        return reader, None
    except ToolError:
        raise
    except Exception as exc:
        raise ToolError(f"{path}: not a readable PDF ({type(exc).__name__}: {exc})")


def check_file(path, spec):
    path = Path(path)
    if not path.is_file():
        raise ToolError(f"{path}: no such file")
    with open(path, "rb") as fh:
        is_pdf = b"%PDF-" in fh.read(1024)
    if is_pdf:
        return check_pdf(path, spec)
    if path.suffix.lower() in RASTER:
        return check_raster(path, spec)
    raise ToolError(f"{path}: not a PDF, JPG, PNG or TIFF. Export the design as PDF first.")


def check_pdf(path, spec):
    rep = Report(path, "pdf", spec)
    reader, enc = open_pdf(path)
    if enc:
        rep.add("encryption", "Encryption", FAIL, enc, "Print shops cannot process protected PDFs.",
                "Export the file again without a password or usage restrictions.")
    if reader is None:
        return rep
    geos = [Geometry(p, spec["size_mm"], spec["strict_orientation"]) for p in reader.pages]
    walks = [Walker(reader, p, i, g.unit) for i, (p, g) in enumerate(zip(reader.pages, geos), 1)]
    for i, g in enumerate(geos, 1):
        rep.pages.append({"page": i, "media_mm": [round(g.mw, 2), round(g.mh, 2)],
                          "trim_mm": [round(g.tw, 2), round(g.th, 2)], "has_trimbox": g.has_trimbox,
                          "bleed_mm": dict(zip(("left", "bottom", "right", "top"), (round(b, 2) for b in g.bleeds))),
                          "rotate": g.rotate})
    check_size(rep, geos, spec)
    with Renderer(reader) as rd:
        check_bleed_art(rep, geos, rd, spec)
        check_images(rep, walks, geos, spec)
        check_color(rep, walks, spec)
        check_fonts(rep, walks)
        check_safe(rep, walks, geos, spec)
        check_ink(rep, geos, walks, rd, spec)
    check_sanity(rep, reader, walks, geos)
    return rep


def size_verdict(g, spec):
    """One page: (status, value, message, fix)."""
    want, need = g.target, spec["bleed_mm"]
    got = dims(g.mw, g.mh)
    if want is None:
        name = size_name(g.mw, g.mh)
        value = got + (f" ({name})" if name else "") + (f", TrimBox {dims(g.tw, g.th)}" if g.has_trimbox else "")
        return INFO, value, "No target size was given, so the size is not judged.", \
            "Run again with --size once the print shop's trim size is known."
    full = dims(want[0] + 2 * need, want[1] + 2 * need)
    if not g.size_ok:
        ratio = (g.tw / want[0], g.th / want[1])
        hint = ""
        if near(ratio[0], ratio[1], 0.01):
            hint = f" The proportions match, so it can be scaled ({ratio[0] * 100:.0f} % of the target now)."
        what = "TrimBox" if g.has_trimbox else "page"
        return FAIL, f"{what} {dims(g.tw, g.th)}, expected {dims(*want)}", \
            f"The printed piece would have the wrong size.{hint}", \
            f"Set the document to {dims(*want)} plus {num(need)} mm bleed on each side ({full}) and export again" + \
            ("; or use fix --resize, which scales in proportion." if hint else "; do not stretch it to fit.")
    low = min(g.bleeds)
    if need <= 0:
        return PASS, f"trim {dims(g.tw, g.th)}", "The trim size matches; no bleed was asked for.", ""
    if low < 0.05:
        return FAIL, f"{got}, no bleed", \
            "The page ends exactly where the paper is cut, so the smallest cutting error leaves a white edge.", \
            f"Extend the background {num(need)} mm past every edge ({full}), or use fix --add-bleed mirror or scale."
    if low < need - TOL / 2:
        return FAIL, f"trim {dims(g.tw, g.th)}, bleed only {num(low)} mm", \
            f"There is some bleed, but less than the {num(need)} mm required.", \
            f"Extend the background to {num(need)} mm past every edge, or use fix --add-bleed."
    note = "" if g.has_trimbox else " No TrimBox is set; the trim was worked out from the page size (fix can set it)."
    if not g.has_trimbox and low > need + TOL:
        return WARN, f"trim {dims(g.tw, g.th)}, margin {num(low)} mm", \
            f"The page is larger than trim plus {num(need)} mm bleed ({full}) and has no TrimBox to say where to cut.", \
            "Ask whether the shop accepts this, or export with exactly the required bleed."
    return PASS, f"trim {dims(g.tw, g.th)}, bleed {num(low)} mm", "Size and bleed match the target." + note, ""


def check_size(rep, geos, spec):
    results = [size_verdict(g, spec) for g in geos]
    order = {FAIL: 0, WARN: 1, INFO: 2, PASS: 3}
    status, value, message, fix = min(results, key=lambda r: order[r[0]])
    if len(results) > 1:
        same = [i for i, r in enumerate(results, 1) if r[0] == status and r[1] == value]
        value += f" ({pages_text(same)})" if len(same) < len(results) else f" (all {len(results)} pages)"
    rep.add("size_bleed", "Page size and bleed", status, value, message, fix,
            required_bleed_mm=spec["bleed_mm"], min_bleed_mm=round(min(min(g.bleeds) for g in geos), 2))
    sizes = {tuple(sorted((round(g.tw), round(g.th)))) for g in geos}
    if len(sizes) > 1:
        rep.add("mixed_sizes", "Mixed page sizes", WARN, ", ".join(dims(*s) for s in sorted(sizes)),
                "Pages have different sizes; most print jobs expect one.", "Split the file or unify the page size.")
    if any(g.crop_smaller for g in geos):
        rep.add("cropbox", "CropBox", WARN, "smaller than the MediaBox",
                "Viewers hide part of the page. Some import tools crop to this box and lose the bleed.",
                "Export without a crop, or set the CropBox equal to the MediaBox.")


def bleed_gaps(img, g):
    """Share of each edge where artwork reaches the trim but the outermost bleed is still white."""
    sx, sy = img.width / (g.media[2] - g.media[0]), img.height / (g.media[3] - g.media[1])
    t, o = g.trim, g.outer

    def px(x, y):
        return (min(img.width - 1, max(0, int((x - g.media[0]) * sx))),
                min(img.height - 1, max(0, int((g.media[3] - y) * sy))))
    inn, out = 0.7 * g.k, 0.4 * g.k
    gray = img.convert("RGB").split()
    dark = ImageChops.darker(ImageChops.darker(gray[0], gray[1]), gray[2])
    pix, gaps = dark.load(), {}
    for side, inside, outside in (("left", t[0] + inn, o[0] + out), ("right", t[2] - inn, o[2] - out),
                                  ("bottom", t[1] + inn, o[1] + out), ("top", t[3] - inn, o[3] - out)):
        if side in ("left", "right"):
            xi, xo = px(inside, 0)[0], px(outside, 0)[0]
            lo, hi = sorted((px(0, t[1] + inn)[1], px(0, t[3] - inn)[1]))
            pairs = [(pix[xi, y], pix[xo, y]) for y in range(lo, hi)]
        else:
            yi, yo = px(0, inside)[1], px(0, outside)[1]
            lo, hi = px(t[0] + inn, 0)[0], px(t[2] - inn, 0)[0]
            pairs = [(pix[x, yi], pix[x, yo]) for x in range(lo, hi)]
        gaps[side] = long_runs([a < 245 and b > 252 for a, b in pairs], 2 * g.k * sx) / max(1, len(pairs))
    return gaps


def long_runs(flags, minimum):
    """Count flags in unbroken runs of at least `minimum`: letters near the edge are not a missing bleed."""
    total = run_length = 0
    for flag in [*flags, False]:
        if flag:
            run_length += 1
        else:
            total += run_length if run_length >= minimum else 0
            run_length = 0
    return total


def check_bleed_art(rep, geos, rd, spec):
    if spec["bleed_mm"] <= 0:
        return
    todo = [(i, g) for i, g in enumerate(geos) if min(g.bleeds) >= 1]
    if not todo:
        return
    title = "Artwork reaches into the bleed"
    if not (tool("pdftoppm") or tool("gs")):
        rep.add("bleed_art", title, SKIP, "no renderer", "Needs poppler (pdftoppm) or Ghostscript (gs).")
        return
    worst = (0, "", 0)
    for i, g in todo:
        gaps = bleed_gaps(rd.render(i, dpi=capped_dpi(g.mw, g.mh, 150, 8)), g)
        side = max(gaps, key=gaps.get)
        worst = max(worst, (gaps[side], side, i + 1))
    share, side, page = worst
    if share > 0.02:
        rep.add("bleed_art", title, FAIL if share > 0.1 else WARN,
                f"{side} edge of page {page}: {share * 100:.0f} % stops short",
                "The page has room for bleed, but the artwork stops before it: a white edge can show after cutting.",
                "Stretch the background into the bleed area in the design, or crop to the trim and use fix --add-bleed.",
                share=round(share, 3), side=side, page=page)
    else:
        rep.add("bleed_art", title, PASS, "no white gaps at the edges",
                "Wherever colour touches the cut edge it continues outwards (measured on a low-resolution render).")


def visible_images(walks, geos):
    out = []
    for w, g in zip(walks, geos):
        for im in w.images:
            b, m = im["bbox"], g.media
            if b[2] > m[0] and b[0] < m[2] and b[3] > m[1] and b[1] < m[3]:
                out.append(im)
    return out


def check_images(rep, walks, geos, spec):
    every = visible_images(walks, geos)
    # one- or two-pixel images are flat colours or gradient strips: resolution means nothing there
    images = [im for im in every if min(im["pixels"]) > 2]
    lo, hi = spec["min_dpi"], spec["warn_dpi"]
    if not images:
        rep.add("image_resolution", "Image resolution", INFO, "no placed images",
                "Nothing to measure: the page is made of vectors and text only.", images=[])
    else:
        images.sort(key=lambda im: im["dpi"])
        low = [im for im in images if im["dpi"] < lo * 0.99]
        mid = [im for im in images if lo * 0.99 <= im["dpi"] < hi * 0.99]
        worst = images[0]
        listed = "; ".join(f"page {im['page']}: {im['pixels'][0]}x{im['pixels'][1]} px at {dims(*im['placed_mm'])} "
                           f"= {im['dpi']:.0f} dpi" for im in (low or mid or images)[:4])
        status = FAIL if low else WARN if mid else PASS
        value = f"lowest {worst['dpi']:.0f} dpi" + (f", {len(low or mid)} of {plural(len(images), 'image')} below "
                                                    f"{num(lo if low else hi)}" if low or mid else "")
        fix = ""
        if low or mid:
            w, h = (math.ceil(v / 25.4 * (lo if low else hi)) for v in worst["placed_mm"])
            fix = (f"Get the original file of the image (the worst one needs about {w}x{h} px at this size) or place it "
                   "smaller. Upscaling adds pixels, not detail.")
        rep.add("image_resolution", "Image resolution", status, value,
                ("These images will look soft or pixelated in print. " if low else "") + listed + ".", fix,
                lowest_dpi=worst["dpi"], count=len(images),
                images=[{k: im[k] for k in ("page", "name", "pixels", "placed_mm", "dpi", "color")}
                        for im in images[:20]])
    big = [im for im in every if im["pixels"][0] * im["pixels"][1] > 120e6]
    if big:
        mp = max(im["pixels"][0] * im["pixels"][1] for im in big) / 1e6
        rep.add("huge_images", "Very large images", WARN, f"{mp:.0f} megapixels, {pages_text([i['page'] for i in big])}",
                "Some applications silently drop images this large when they write a PDF.",
                "Reduce it to the resolution the job needs, and check the exported PDF in a different program.")
    bad = [im for im in every if im["icc_problem"]]
    if bad:
        kinds = sorted({im["icc_problem"] for im in bad})
        rep.add("icc_profiles", "Damaged colour profile", FAIL if "empty" in kinds else WARN,
                f"{plural(len(bad), 'image')} ({', '.join(kinds)}), {pages_text([i['page'] for i in bad])}",
                "The image can be blank in one program and fine in another: macOS draws an image with an empty "
                "profile as nothing at all.", "Export the file again from the source program, or use fix --to-cmyk, which "
                "drops the embedded profile; then compare the result.")


def check_color(rep, walks, spec):
    vec, img = Counter(), Counter()
    for w in walks:
        vec.update(w.colors)
        img.update(im["color"] for im in w.images if im["color"] != "mask")
    spots = sorted(set().union(*(w.spots for w in walks)))
    names = {"rgb": "RGB", "cmyk": "CMYK", "gray": "gray", "spot": "spot", "lab": "Lab", "unknown": "unknown"}
    parts = [f"images {', '.join(f'{names.get(k, k)} {n}' for k, n in img.most_common())}" if img else "",
             "vector/text " + ", ".join(names.get(k, k) for k, _ in vec.most_common() if k in names) if vec else ""]
    value = "; ".join(p for p in parts if p) or "nothing painted"
    rgb = vec["rgb"] + img["rgb"] > 0
    cmyk = vec["cmyk"] + img["cmyk"] > 0
    data = {"vector": dict(vec), "images": dict(img), "spot_colors": spots}
    want = spec["color"]
    if want == "cmyk" and (rgb or vec["lab"] + img["lab"]):
        rep.add("color", "Colour", FAIL, value, "The file contains RGB (screen) colour, but the job asks for CMYK. "
                "Bright blues, greens and oranges will print duller.",
                "Export as CMYK with the shop's ICC profile, or use fix --to-cmyk, and look at the colours afterwards.", **data)
    elif want == "rgb" and cmyk:
        rep.add("color", "Colour", WARN, value, "The job asks for RGB, but the file contains CMYK.",
                "Export as RGB from the source program.", **data)
    elif rgb and want == "any":
        rep.add("color", "Colour", WARN, value, "The file contains RGB. Many online printers convert it themselves, "
                "others reject it, and bright colours will shift either way.",
                "Ask the shop; if it wants CMYK, check again with --color cmyk.", **data)
    else:
        rep.add("color", "Colour", PASS, value, "Colour matches the request.", **data)
    if spots:
        rep.add("spot_colors", "Spot colours", WARN, ", ".join(spots[:8]),
                "Each spot colour is an extra ink or a special marking such as a cut line.",
                "Keep them only if the shop asked for them; otherwise convert them to CMYK.", names=spots)
    unknown = vec["unknown"] + img["unknown"]
    if unknown:
        rep.add("unknown_color", "Unrecognised colour space", WARN, plural(unknown, "object"),
                "The colour type of these objects could not be determined.", "Check them in the design program.")
    rich = [t for w in walks for t in w.texts
            if t["fill"][0] == "cmyk" and len(t["fill"][1]) == 4 and t["fill"][1][3] > 0.6 and min(t["fill"][1][:3]) > 0.2]
    if rich:
        rep.add("black_text", "Black text in four inks", WARN,
                f"{plural(len(rich), 'text run')}, {pages_text([t['page'] for t in rich])}",
                "Small black text built from C+M+Y+K gets coloured fringes when the plates shift slightly.",
                "Set the text to pure black (0/0/0/100).", sample=rich[0]["text"][:40])


def check_fonts(rep, walks):
    fonts = {}
    for w in walks:
        for f in w.fonts.values():
            fonts.setdefault(f.name, f)
    missing = sorted({f.base for f in fonts.values() if not f.embedded})
    if missing:
        rep.add("fonts", "Fonts", FAIL, f"{len(missing)} of {len(fonts)} not embedded: {', '.join(missing[:6])}",
                "The print shop's computer will replace these fonts, so text can change shape or move.",
                "Export with 'embed all fonts' or convert text to outlines. fix --embed-fonts works only if this "
                "computer has the font.", not_embedded=missing, count=len(fonts))
    elif fonts:
        rep.add("fonts", "Fonts", PASS, f"{len(fonts)} used, all embedded", "Text will print in the intended typeface.",
                not_embedded=[], count=len(fonts))
    else:
        rep.add("fonts", "Fonts", INFO, "no live text", "Text, if any, is outlines or part of an image.",
                not_embedded=[], count=0)


def check_safe(rep, walks, geos, spec):
    near_edge, lost, outside, total = [], [], [], 0
    for w, g in zip(walks, geos):
        t = g.trim
        for item in w.texts:
            total += 1
            b = item["bbox"]
            gap = min(b[0] - t[0], b[1] - t[1], t[2] - b[2], t[3] - b[3]) / g.k
            if b[2] <= t[0] or b[0] >= t[2] or b[3] <= t[1] or b[1] >= t[3]:
                b2, reach = item["bbox"], spec["bleed_mm"] * g.k
                in_bleed = (b2[2] > t[0] - reach and b2[0] < t[2] + reach and b2[3] > t[1] - reach
                            and b2[1] < t[3] + reach)
                (lost if in_bleed else outside).append((gap, item))
            elif gap < spec["safe_mm"] - 0.1:
                near_edge.append((gap, item))
    title = "Safe zone for text (best effort)"
    ref = "the cut edge" if spec["size_mm"] or any(g.has_trimbox for g in geos) else \
        "the page edge (give --size to measure from the cut edge)"
    if lost:
        rep.add("text_cut_off", "Text in the bleed (best effort)", FAIL, f"{plural(len(lost), 'text run')} cut off",
                f"Lies completely outside the cut line: page {lost[0][1]['page']} \"{lost[0][1]['text'].strip()[:40]}\".",
                "Move it inwards in the design. If fix --add-bleed scale pushed it out, use mirror instead.",
                items=[{"page": i["page"], "text": i["text"].strip()[:60]} for _, i in lost[:20]])
    if near_edge:
        near_edge.sort(key=lambda x: x[0])
        listed = "; ".join(f"page {i['page']} \"{i['text'].strip()[:30]}\" " + (
            f"{num(max(gap, 0))} mm from the edge" if gap > 0 else "crosses the edge") for gap, i in near_edge[:4])
        rep.add("safe_zone", title, WARN, f"{plural(len(near_edge), 'text run')} closer than {num(spec['safe_mm'])} mm",
                f"Measured from {ref}: {listed}. It may be cut off.",
                "Move the text inwards in the design. This cannot be fixed mechanically.",
                closest_mm=round(near_edge[0][0], 2),
                items=[{"page": i["page"], "text": i["text"].strip()[:60], "distance_mm": round(gap, 2)}
                       for gap, i in near_edge[:20]])
    elif total > len(outside) + len(lost):
        rep.add("safe_zone", title, PASS, f"{plural(total - len(outside) - len(lost), 'text run')} checked",
                f"Live text keeps {num(spec['safe_mm'])} mm from {ref}. Text inside images or outlines is not seen; "
                "look at the preview.")
    else:
        rep.add("safe_zone", title, SKIP, "no live text inside the trim", "Look at the preview: text in images or outlines is not seen.")
    if outside:
        rep.add("text_outside", "Text outside the trim", INFO, plural(len(outside), "text run"),
                f"For example \"{outside[0][1]['text'].strip()[:30]}\". It will be cut away (fine for printer's marks).")


def ink_stats(img, limit):
    data = img.tobytes()
    hist = Counter(map(sum, zip(data[0::4], data[1::4], data[2::4], data[3::4])))
    over = sum(n for v, n in hist.items() if v / 2.55 > limit + 1)
    return max(hist) / 2.55, over / sum(hist.values())


def add_ink(rep, peak, share, page, limit, estimated):
    note = " The file is not pure CMYK, so this is an estimate using Ghostscript's default profile." if estimated else ""
    value = f"max {peak:.0f} %, {share * 100:.1f} % of the area above {num(limit)} %"
    data = {"max_percent": round(peak, 1), "share_over_limit": round(share, 4), "page": page, "limit": limit}
    if share > 0.0005:
        rep.add("ink", "Total ink coverage", WARN, f"{value} (page {page})",
                "Too much ink dries slowly, smears and sets off onto the next sheet." + note,
                "Lighten the darkest areas or convert with a profile that limits ink. Ask the shop for its limit.", **data)
    else:
        rep.add("ink", "Total ink coverage", PASS, value, "Ink stays within the limit." + note, **data)


def check_ink(rep, geos, walks, rd, spec):
    if not tool("gs"):
        rep.add("ink", "Total ink coverage", SKIP, "skipped: Ghostscript not found", "Install Ghostscript to measure this.")
        return
    worst = (-1.0, 0.0, 0)
    for i, g in enumerate(geos):
        try:
            img = rd.render(i, dpi=capped_dpi(g.mw, g.mh, 72, 2), cmyk=True)
        except ToolError as exc:
            rep.add("ink", "Total ink coverage", WARN, f"page {i + 1} could not be rendered", str(exc))
            return
        peak, share = ink_stats(img, spec["max_ink"])
        worst = max(worst, (share, peak, i + 1))
    estimated = any(w.colors["rgb"] or w.colors["lab"] or any(im["color"] in ("rgb", "lab") for im in w.images)
                    for w in walks)
    add_ink(rep, worst[1], worst[0], worst[2], spec["max_ink"], estimated)


def check_sanity(rep, reader, walks, geos):
    version = str(reader.pdf_header).replace("%PDF-", "")
    rep.add("document", "Document", INFO, f"{plural(len(geos), 'page')}, PDF {version}", "")
    over = [i for i, g in enumerate(geos, 1) if max(g.media[2] - g.media[0], g.media[3] - g.media[1]) > 14400]
    if over:
        rep.add("page_limit", "Page larger than 5.08 m", WARN, pages_text(over),
                "Pages above 14,400 units exceed the classic PDF limit and may not open everywhere.",
                "Deliver at a reduced scale such as 1:10 and write the scale in the order.")
    thin = [(i, w.hairlines) for i, w in enumerate(walks, 1) if w.hairlines]
    if thin:
        rep.add("hairlines", "Hairlines (best effort)", WARN,
                f"{plural(sum(len(h) for _, h in thin), 'line')} under 0.25 pt, {pages_text([i for i, _ in thin])}",
                f"The thinnest is {min(min(h) for _, h in thin):.2f} pt; lines this thin can vanish in print.",
                "Use at least 0.25 pt, more for light colours.")
    kinds = sorted(set().union(*(w.transparency for w in walks)))
    if kinds:
        rep.add("transparency", "Transparency", INFO, ", ".join(kinds),
                "Fine for most shops; ask if they want PDF/X-1a, which does not allow it.")
    annots = 0
    for p in reader.pages:
        for a in resolve(p.get("/Annots")) or []:
            annots += (resolve(a) or {}).get("/Subtype") not in ("/Link", "/Popup", None)
    if annots:
        rep.add("annotations", "Comments or form fields", WARN, plural(annots, "object"),
                "Annotations may not be printed, and this tool does not look inside them.", "Flatten them before export.")
    errors = [e for w in walks for e in w.errors]
    if errors:
        rep.add("parse", "Content that could not be read", WARN, plural(len(errors), "problem"),
                f"First: {errors[0][:160]}. The results above may be incomplete.", "Export the PDF again and compare.")


# ---------------------------------------------------------------- raster files

def open_raster(path):
    try:
        img = Image.open(path)
        img.load()
    except Exception as exc:
        raise ToolError(f"{path}: not a readable image ({type(exc).__name__}: {exc})")
    return img


def raster_fit(pw, ph, target, bleed):
    """Compare the image's proportions with the size incl. bleed and with the bare trim size."""
    def miss(w, h):
        s = max(w / pw, h / ph)
        return max(pw * s - w, ph * s - h)  # mm that would be cut off when the image covers w x h
    return miss(target[0] + 2 * bleed, target[1] + 2 * bleed), miss(*target)


def check_raster(path, spec):
    img = open_raster(path)
    rep = Report(path, "raster", spec)
    turned = img.getexif().get(274) in (5, 6, 7, 8)
    pw, ph = img.size[::-1] if turned else img.size
    rep.pages.append({"page": 1, "pixels": [pw, ph]})
    need = spec["bleed_mm"]
    if spec["size_mm"]:
        want = orient(spec["size_mm"], pw, ph, spec["strict_orientation"])
        fw, fh = want[0] + 2 * need, want[1] + 2 * need
        with_bleed, bare = raster_fit(pw, ph, want, need)
        data = {"needed_mm": [fw, fh], "mismatch_with_bleed_mm": round(with_bleed, 2), "mismatch_trim_mm": round(bare, 2)}
        title = "Proportions and bleed"
        if need > 0 and with_bleed <= TOL and bare <= TOL:
            rep.add("size_bleed", title, WARN, f"{pw}x{ph} px fits {dims(fw, fh)} and {dims(*want)}",
                    "Pixels alone cannot show whether the bleed is already included.",
                    "Ask the designer, or check in the preview that nothing important sits at the edge.", **data)
        elif with_bleed <= TOL:
            rep.add("size_bleed", title, PASS, f"{pw}x{ph} px fits {dims(fw, fh)}",
                    "The proportions match the size " + ("including bleed." if need > 0 else "without bleed."), **data)
        elif bare <= TOL:
            rep.add("size_bleed", title, FAIL, f"{pw}x{ph} px fits {dims(*want)}, no bleed",
                    "The image covers only the finished size, so the smallest cutting error leaves a white edge.",
                    f"Extend the image to {dims(fw, fh)}, or use fix --add-bleed mirror or scale.", **data)
        else:
            rep.add("size_bleed", title, FAIL, f"{pw}x{ph} px does not fit {dims(fw, fh)}",
                    f"The proportions differ: filling the sheet would cut off {num(with_bleed)} mm.",
                    "Recompose the image in the right proportions; do not stretch it.", **data)
        dpi = min(pw / fw, ph / fh) * 25.4
        lo, hi = spec["min_dpi"], spec["warn_dpi"]
        status = FAIL if dpi < lo * 0.99 else WARN if dpi < hi * 0.99 else PASS
        rep.add("image_resolution", "Image resolution", status, f"{dpi:.0f} dpi at {dims(fw, fh)}",
                "Sharp enough for the target." if status == PASS else "The image will look soft or pixelated in print.",
                "" if status == PASS else f"Get a version with at least {math.ceil(fw / 25.4 * lo)}x{math.ceil(fh / 25.4 * lo)}"
                " px. Upscaling adds pixels, not detail.", lowest_dpi=round(dpi, 1))
    else:
        rep.add("size_bleed", "Proportions and bleed", INFO, f"{pw}x{ph} px = {dims(pw / 300 * 25.4, ph / 300 * 25.4)} at 300 dpi",
                "No target size was given, so size and resolution are not judged.", "Run again with --size.")
    family = {"CMYK": "cmyk", "L": "gray", "LA": "gray", "1": "gray", "I;16": "gray"}.get(img.mode, "rgb")
    icc = bool(img.info.get("icc_profile"))
    value = f"{img.mode}, ICC profile {'embedded' if icc else 'missing'}"
    data = {"mode": img.mode, "icc_embedded": icc}
    if spec["color"] == "cmyk" and family == "rgb":
        rep.add("color", "Colour", FAIL, value, "The image is RGB, but the job asks for CMYK.",
                "Convert it with the shop's ICC profile, or use fix --to-cmyk and look at the colours afterwards.", **data)
    elif spec["color"] == "rgb" and family == "cmyk":
        rep.add("color", "Colour", WARN, value, "The job asks for RGB, but the image is CMYK.", "Export as RGB.", **data)
    elif family == "rgb" and spec["color"] == "any":
        rep.add("color", "Colour", WARN, value, "The image is RGB. Many online printers convert it themselves, others "
                "reject it" + ("." if icc else "; without a profile the shop has to guess the colours."),
                "Ask the shop; if it wants CMYK, check again with --color cmyk.", **data)
    else:
        rep.add("color", "Colour", PASS, value, "Colour matches the request.", **data)
    if img.mode in ("RGBA", "LA", "PA") or "transparency" in img.info:
        rep.add("transparency", "Transparency", WARN, "the image has transparent areas",
                "They can turn black or white at the printer.", "Flatten it onto the intended background.")
    if pw * ph > 120e6:
        rep.add("huge_images", "Very large images", WARN, f"{pw * ph / 1e6:.0f} megapixels",
                "Some applications silently drop images this large when they write a PDF.",
                "Reduce it to the resolution the job needs.")
    if img.mode == "CMYK":
        small = img if pw * ph < 2e6 else img.resize([max(1, int(v / math.sqrt(pw * ph / 2e6))) for v in img.size],
                                                     Image.NEAREST)
        add_ink(rep, *ink_stats(small, spec["max_ink"]), 1, spec["max_ink"], False)
    rep.add("safe_zone", "Safe zone for text (best effort)", SKIP, "raster file",
            "Text in an image cannot be located. Look at the preview.")
    return rep


# ---------------------------------------------------------------- fix: building blocks

def stream(data, compress=True, **entries):
    s = DecodedStreamObject()
    s.set_data(data)
    for k, v in entries.items():
        s[NameObject("/" + k)] = v
    return s.flate_encode() if compress else s


def nums(*values):
    return ArrayObject(FloatObject(f"{v:.4f}") for v in values)


def image_xobject(writer, img, jpeg=None):
    """Lossless image XObject; `jpeg` passes the original file bytes through untouched."""
    space = {"RGB": "/DeviceRGB", "L": "/DeviceGray", "CMYK": "/DeviceCMYK"}[img.mode]
    cs = NameObject(space)
    icc = img.info.get("icc_profile")
    if icc and icc[36:40] == b"acsp" and {"RGB": b"RGB ", "L": b"GRAY", "CMYK": b"CMYK"}[img.mode] == icc[16:20]:
        prof = stream(icc, N=NumberObject(len(img.getbands())), Alternate=NameObject(space))
        cs = ArrayObject([NameObject("/ICCBased"), writer._add_object(prof)])
    x = stream(jpeg or img.tobytes(), compress=jpeg is None, Type=NameObject("/XObject"), Subtype=NameObject("/Image"),
               Width=NumberObject(img.width), Height=NumberObject(img.height), BitsPerComponent=NumberObject(8),
               ColorSpace=cs)
    if jpeg:
        x[NameObject("/Filter")] = NameObject("/DCTDecode")
    return writer._add_object(x)


def set_boxes(page, media, trim):
    page[NameObject("/MediaBox")] = page[NameObject("/CropBox")] = page[NameObject("/BleedBox")] = nums(*media)
    page[NameObject("/TrimBox")] = nums(*trim)
    page.pop("/ArtBox", None)


def compose(writer, page, clip, matrix, media, trim, under=()):
    """Replace the page content by: background images, then the old content as one Form XObject.

    A Form XObject is used instead of prepending `cm`, because gradients and tiling patterns are anchored to
    the page, not to the current matrix, and would stay behind.
    """
    contents = page.get_contents()
    form = stream(contents.get_data() if contents is not None else b"", Type=NameObject("/XObject"),
                  Subtype=NameObject("/Form"), BBox=nums(*clip),
                  Resources=resolve(page.get("/Resources")) or DictionaryObject())
    xobjects = DictionaryObject({NameObject("/PrintReadyPage"): writer._add_object(form)})
    ops = []
    for i, (ref, (x0, y0, x1, y1)) in enumerate(under):
        xobjects[NameObject(f"/PrintReadyBleed{i}")] = ref
        ops.append(f"q {x1 - x0:.4f} 0 0 {y1 - y0:.4f} {x0:.4f} {y0:.4f} cm /PrintReadyBleed{i} Do Q")
    ops.append("q " + " ".join(f"{v:.6f}" for v in matrix) + " cm /PrintReadyPage Do Q")
    page[NameObject("/Contents")] = writer._add_object(stream("\n".join(ops).encode()))
    page[NameObject("/Resources")] = DictionaryObject({NameObject("/XObject"): xobjects})
    set_boxes(page, media, trim)
    page.pop("/Annots", None)


def seal_edges(img):
    """Overwrite the outermost pixels with their neighbours: a renderer often covers them only in part."""
    w, h = img.size
    img.paste(img.crop((1, 0, 2, h)), (0, 0))
    img.paste(img.crop((w - 2, 0, w - 1, h)), (w - 1, 0))
    img.paste(img.crop((0, 1, w, 2)), (0, 0))
    img.paste(img.crop((0, h - 2, w, h - 1)), (0, h - 1))
    return img


def mirror_out(img, bx, by):
    """Extend an image by bx/by pixels on each side, mirrored at the edge."""
    w, h = img.size
    big = Image.new(img.mode, (w + 2 * bx, h + 2 * by))
    big.paste(img, (bx, by))
    big.paste(ImageOps.mirror(img.crop((0, 0, bx, h))), (0, by))
    big.paste(ImageOps.mirror(img.crop((w - bx, 0, w, h))), (w + bx, by))
    full = (0, by, big.width, by + by)
    big.paste(ImageOps.flip(big.crop(full)), (0, 0))
    big.paste(ImageOps.flip(big.crop((0, h, big.width, h + by))), (0, h + by))
    return big


def fix_pdf_page(writer, index, spec, method, resize, render_dpi, log):
    page = writer.pages[index]
    g = Geometry(page, spec["size_mm"], spec["strict_orientation"])
    label, need = f"page {index + 1}", spec["bleed_mm"]
    scale = 1.0
    if not g.size_ok:
        rx, ry = g.target[0] / g.tw, g.target[1] / g.th
        if not resize or not near(rx, ry, 0.01 * rx):
            raise ToolError(f"{label}: trim is {dims(g.tw, g.th)} but the target is {dims(*g.target)}. " + (
                "The proportions match: add --resize to scale it." if near(rx, ry, 0.01 * rx) else
                "The proportions differ, so this needs a new layout; it will not be stretched."))
        scale = max(rx, ry)
        log.append(f"{label}: scaled {scale * 100:.1f} % from {dims(g.tw, g.th)} to {dims(*g.target)}")
    tw, th = g.target if g.target else (g.tw, g.th)
    enough = min(g.bleeds) * scale >= need - TOL / 2
    if enough or method == "none":
        if not enough and need > 0:
            log.append(f"{label}: bleed is missing and was not added (use --add-bleed mirror or scale)")
        if scale != 1:
            b = min([need] + [v * scale for v in g.bleeds])
            media = (0, 0, (tw + 2 * b) * g.k, (th + 2 * b) * g.k)
            trim = (b * g.k, b * g.k, (b + tw) * g.k, (b + th) * g.k)
            m = (scale, 0, 0, scale, trim[0] - g.trim[0] * scale, trim[1] - g.trim[1] * scale)
            compose(writer, page, g.media, m, media, trim)
        elif not g.has_trimbox and enough and need > 0:
            page[NameObject("/TrimBox")] = nums(*g.trim)
            page[NameObject("/BleedBox")] = nums(*g.media)
            log.append(f"{label}: bleed was already there; TrimBox and BleedBox set")
        return
    if page.get("/Annots"):
        log.append(f"{label}: links, comments and form fields were removed")
    b, k = need * g.k, g.k
    media = (0, 0, tw * k + 2 * b, th * k + 2 * b)
    trim = (b, b, b + tw * k, b + th * k)
    t = painted_box(writer, index, g)
    if t != g.trim:
        log.append(f"{label}: an unpainted sliver of up to {max(abs(x - y) for x, y in zip(t, g.trim)) / k:.2f} mm at the "
                   "page edge was left out")
    if method == "scale":
        s = max(media[2] / (t[2] - t[0]), media[3] / (t[3] - t[1]))
        m = (s, 0, 0, s, media[2] / 2 - (t[0] + t[2]) / 2 * s, media[3] / 2 - (t[1] + t[3]) / 2 * s)
        compose(writer, page, t, m, media, trim)
        log.append(f"{label}: content enlarged to {s / scale * 100:.1f} % so it fills the bleed. Everything near the edge "
                   f"moved outwards by up to {num(need)} mm, and the outermost strip will be cut off")
        return
    w, h = (t[2] - t[0]) * scale, (t[3] - t[1]) * scale
    x, y = (media[2] - w) / 2, (media[3] - h) / 2
    m = (scale, 0, 0, scale, x - t[0] * scale, y - t[1] * scale)
    reach = max(x, y)  # from the painted edge to the edge of the sheet
    under, dpi = mirror_strips(writer, page, g, t, (x, y, x + w, y + h), reach, render_dpi)
    compose(writer, page, t, m, media, trim, under)
    log.append(f"{label}: {num(need)} mm bleed added by mirroring the edges ({dpi:.0f} dpi raster, bleed only); "
               "the page itself is unchanged and stays vector")


def painted_box(writer, index, g):
    """The trim, minus unpainted slivers under 0.5 mm. Browsers round page sizes up and leave such a white edge."""
    if not (tool("pdftoppm") or tool("gs")):
        return g.trim
    with Renderer(writer) as rd:
        dpi = capped_dpi(g.mw, g.mh, 200, 40)
        img = rd.render(index, dpi=dpi)
    sx, sy = img.width / (g.media[2] - g.media[0]), img.height / (g.media[3] - g.media[1])
    t = g.trim
    box = [round((t[0] - g.media[0]) * sx), round((g.media[3] - t[3]) * sy),
           round((t[2] - g.media[0]) * sx), round((g.media[3] - t[1]) * sy)]
    img = img.crop(box)
    limit, w, h = max(1, int(0.5 / 25.4 * dpi)), *img.size

    def paper(x0, y0, x1, y1):
        """Share of a one-pixel line that is not fully painted, judged by near-white pixels."""
        strip = img.crop((x0, y0, x1, y1)).convert("L").histogram()
        return sum(strip[250:]) / sum(strip)
    cut = []
    for line in (lambda i: (i, 0, i + 1, h), lambda i: (0, h - 1 - i, w, h - i),
                 lambda i: (w - 1 - i, 0, w - i, h), lambda i: (0, i, w, i + 1)):
        n = 0
        while n <= limit and paper(*line(n)) > 0.99:
            n += 1
        # white further in as well: that is a white page margin, not a sliver
        cut.append(n + 1 if 0 < n <= limit else 0)
    return (t[0] + cut[0] / sx, t[1] + cut[1] / sy, t[2] - cut[2] / sx, t[3] - cut[3] / sy) if any(cut) else t


def mirror_strips(writer, page, g, clip, placed, reach, render_dpi):
    """Render the `clip` area, mirror its edges, return four images that surround `placed` by `reach` (page units)."""
    wmm, hmm = (placed[2] - placed[0]) / g.k, (placed[3] - placed[1]) / g.k
    dpi = capped_dpi(wmm, hmm, render_dpi, 80)
    px = max(8, round(wmm / 25.4 * dpi)), max(8, round(hmm / 25.4 * dpi))
    ux, uy = (placed[2] - placed[0]) / px[0], (placed[3] - placed[1]) / px[1]  # page units per pixel
    bx, by = math.ceil(reach / ux), math.ceil(reach / uy)
    if bx > px[0] or by > px[1]:
        raise ToolError("the bleed is larger than the page itself")
    single = PdfWriter()
    copy = single.add_page(page)
    copy[NameObject("/MediaBox")] = copy[NameObject("/CropBox")] = nums(*clip)
    copy.pop("/Annots", None)
    walker = Walker(single, copy, 1, g.unit)
    kinds = set(walker.colors) | {im["color"] for im in walker.images}
    # a CMYK page needs CMYK strips, or the bleed would not match the page next to it
    cmyk = bool(tool("gs")) and "rgb" not in kinds and "lab" not in kinds and bool(kinds & {"cmyk", "spot"})
    with Renderer(single) as rd:
        big = mirror_out(seal_edges(rd.render(0, px=px, cmyk=cmyk)), bx, by)
    over = max(1, round(0.25 / 25.4 * dpi))  # reach slightly under the page so no light seam shows
    W, H = big.size
    left, bottom = placed[0] - bx * ux, placed[1] - by * uy
    out = []
    for x0, y0, x1, y1 in ((0, 0, W, by + over), (0, H - by - over, W, H),
                           (0, by, bx + over, H - by), (W - bx - over, by, W, H - by)):
        out.append((image_xobject(writer, big.crop((x0, y0, x1, y1))),
                    (left + x0 * ux, bottom + (H - y1) * uy, left + x1 * ux, bottom + (H - y0) * uy)))
    return out, dpi


def raster_to_pdf(path, spec, method, log):
    img = open_raster(path)
    icc = img.info.get("icc_profile")
    untouched = img.format == "JPEG" and img.mode in ("RGB", "L") and img.getexif().get(274, 1) == 1
    img = ImageOps.exif_transpose(img)
    if img.mode in ("RGBA", "LA", "PA") or "transparency" in img.info:
        rgba = img.convert("RGBA")
        img = Image.alpha_composite(Image.new("RGBA", img.size, "white"), rgba).convert("RGB")
        log.append("transparent areas were placed on white")
    elif img.mode not in ("RGB", "L", "CMYK"):
        img = img.convert("L" if img.mode in ("1", "I;16") else "RGB")
    if icc:
        img.info["icc_profile"] = icc
    need = spec["bleed_mm"]
    tw, th = orient(spec["size_mm"], *img.size, spec["strict_orientation"])
    with_bleed, bare = raster_fit(*img.size, (tw, th), need)
    fw, fh = tw + 2 * need, th + 2 * need
    if with_bleed > TOL and bare > TOL:
        raise ToolError(f"the image is {img.width}x{img.height} px; filling {dims(fw, fh)} would cut off "
                        f"{num(with_bleed)} mm. Recompose it in the right proportions; it will not be stretched or cropped.")
    if with_bleed > TOL or (method != "none" and bare <= TOL):
        if method == "none":
            raise ToolError(f"the image fits {dims(tw, th)} but has no bleed. Add --add-bleed mirror or scale.")
        if method == "mirror":
            bx, by = round(need / tw * img.width), round(need / th * img.height)
            img = mirror_out(img, bx, by)
            if icc:
                img.info["icc_profile"] = icc
            untouched = False
            log.append(f"{num(need)} mm bleed added by mirroring the image edges")
        else:
            log.append(f"image enlarged to {fw / tw * 100:.1f} % so it fills the bleed; the outer {num(need)} mm will be cut off")
    writer = PdfWriter()
    page = writer.add_blank_page(fw * MM, fh * MM)
    s = max(fw * MM / img.width, fh * MM / img.height)
    w, h = img.width * s, img.height * s
    ref = image_xobject(writer, img, Path(path).read_bytes() if untouched else None)
    page[NameObject("/Resources")] = DictionaryObject(
        {NameObject("/XObject"): DictionaryObject({NameObject("/Im0"): ref})})
    page[NameObject("/Contents")] = writer._add_object(stream(
        f"q {w:.4f} 0 0 {h:.4f} {(fw * MM - w) / 2:.4f} {(fh * MM - h) / 2:.4f} cm /Im0 Do Q".encode()))
    set_boxes(page, (0, 0, fw * MM, fh * MM), (need * MM, need * MM, (need + tw) * MM, (need + th) * MM))
    log.append(f"image placed on a {dims(fw, fh)} page, TrimBox {dims(tw, th)}")
    return writer


def rgb_black_to_gray(writer):
    """Rewrite pure RGB black fills and strokes as gray 0, which Ghostscript keeps as black ink only."""
    done, count = set(), 0

    def process(holder, res, depth, is_page=False):
        nonlocal count
        res = res or {}
        content = holder.get_contents() if is_page else holder
        if depth > 12 or content is None or (not is_page and id(content) in done):
            return
        if not is_page:  # page content is a temporary object, so its id would be reused
            done.add(id(content))
        cs = ContentStream(content, writer, "bytes")
        out, stack, changed = [], [], False
        spaces = {False: None, True: None}   # colour space operand set by cs/CS, per fill/stroke
        lost = {False: False, True: False}   # True after we replaced scn: the space must be restored
        for args, op in cs.operations:
            stroke = op.isupper()
            if op == b"q":
                stack.append((dict(spaces), dict(lost)))
            elif op == b"Q" and stack:
                spaces, lost = stack.pop()
            elif op in (b"g", b"G", b"rg", b"RG", b"k", b"K"):
                spaces[stroke], lost[stroke] = None, False
                if op in (b"rg", b"RG") and all(float(a) == 0 for a in args):
                    args, op, changed = [NumberObject(0)], (b"G" if stroke else b"g"), True
                    count += 1
            elif op in (b"cs", b"CS"):
                spaces[stroke], lost[stroke] = args[0], False
            elif op in (b"sc", b"scn", b"SC", b"SCN") and spaces[stroke] is not None:
                numeric = not any(isinstance(a, NameObject) for a in args)
                if numeric and len(args) == 3 and all(float(a) == 0 for a in args) \
                        and color_space(spaces[stroke], res)[0] == "rgb":
                    args, op, changed = [NumberObject(0)], (b"G" if stroke else b"g"), True
                    lost[stroke] = True
                    count += 1
                elif lost[stroke]:
                    out.append(([spaces[stroke]], b"CS" if stroke else b"cs"))
                    lost[stroke] = False
            elif op == b"Do":
                x = resolve((resolve(res.get("/XObject")) or {}).get(args[0]))
                if x is not None and x.get("/Subtype") == "/Form":
                    process(x, resolve(x.get("/Resources")) or res, depth + 1)
            out.append((args, op))
        if changed:
            cs.operations = out
            data = cs.get_data()
            if is_page:
                holder[NameObject("/Contents")] = writer._add_object(stream(data))
            else:
                holder.set_data(data) if hasattr(holder, "set_data") else setattr(holder, "_data", data)

    for page in writer.pages:
        process(page, resolve(page.get("/Resources")), 0, True)
    return count


def rgb_gradients_to_cmyk(writer, icc_args):
    """Give linear and radial RGB gradients a CMYK colour ramp. Returns (converted, left_alone).

    When Ghostscript converts an RGB gradient itself it writes a coarse bitmap instead of a vector gradient.
    The ramp is sampled by rendering it as a 256-pixel strip, so every kind of colour function works.
    """
    found, seen = {}, set()

    def collect(res, depth=0):
        res = resolve(res) or {}
        if depth > 12 or id(res) in seen:
            return
        seen.add(id(res))
        shadings = list((resolve(res.get("/Shading")) or {}).values())
        for pat in (resolve(res.get("/Pattern")) or {}).values():
            pat = resolve(pat)
            if pat.get("/PatternType") == 2:
                shadings.append(pat.get("/Shading"))
            else:
                collect(pat.get("/Resources"), depth + 1)
        for sh in map(resolve, shadings):
            if color_space(sh.get("/ColorSpace"), res)[0] in ("rgb", "lab"):
                found[id(sh)] = sh, res
        for x in (resolve(res.get("/XObject")) or {}).values():
            if resolve(x).get("/Subtype") == "/Form":
                collect(resolve(x).get("/Resources"), depth + 1)

    for page in writer.pages:
        collect(page.get("/Resources"))
    left = 0
    with tempfile.TemporaryDirectory(prefix="print-ready-") as tmp:
        for sh, res in found.values():
            if sh.get("/ShadingType") not in (2, 3) or "/Background" in sh or "/Function" not in sh:
                left += 1
                continue
            space = resolve(sh["/ColorSpace"])
            named = resolve(res.get("/ColorSpace")) or {}
            strip = PdfWriter()
            page = strip.add_blank_page(256, 4)
            ramp = DictionaryObject({NameObject("/ShadingType"): NumberObject(2), NameObject("/Coords"): nums(0, 0, 256, 0),
                                     NameObject("/ColorSpace"): resolve(named[space]) if space in named else space,
                                     NameObject("/Function"): resolve(sh["/Function"]),
                                     NameObject("/Extend"): ArrayObject([BooleanObject(True)] * 2)})
            domain = [float(resolve(v)) for v in resolve(sh.get("/Domain", [0, 1]))]
            ramp[NameObject("/Domain")] = nums(*domain)
            page[NameObject("/Resources")] = DictionaryObject(
                {NameObject("/Shading"): DictionaryObject({NameObject("/S"): ramp.clone(strip)})})
            page[NameObject("/Contents")] = strip._add_object(stream(b"/S sh"))
            strip.write(Path(tmp) / "ramp.pdf")
            run([tool("gs"), "-q", "-dNOPAUSE", "-dBATCH", "-dSAFER", "-sDEVICE=tiff32nc", "-r72", *icc_args,
                 "-o", Path(tmp) / "ramp.tif", Path(tmp) / "ramp.pdf"])
            with Image.open(Path(tmp) / "ramp.tif") as img:
                samples = img.crop((0, 2, 256, 3)).tobytes()
            fn = stream(samples, FunctionType=NumberObject(0), Domain=nums(*domain), Range=nums(*[0, 1] * 4),
                        Size=ArrayObject([NumberObject(256)]), BitsPerSample=NumberObject(8))
            sh[NameObject("/Function")] = writer._add_object(fn)
            sh[NameObject("/ColorSpace")] = NameObject("/DeviceCMYK")
    return len(found) - left, left


def icc_arguments(icc):
    """Ghostscript options for a CMYK output profile, after checking that it is one."""
    if not icc:
        return []
    icc = Path(icc).resolve()
    if not icc.is_file():
        raise ToolError(f"{icc}: no such ICC profile")
    head = icc.read_bytes()[:128]
    if head[36:40] != b"acsp" or head[16:20] != b"CMYK":
        raise ToolError(f"{icc}: not a CMYK ICC profile")
    return [f"--permit-file-read={icc}", f"-sOutputICCProfile={icc}"]


def need_ghostscript():
    if not tool("gs"):
        raise ToolError("--to-cmyk and --embed-fonts need Ghostscript (gs), which was not found. "
                        "Install it (brew install ghostscript / apt install ghostscript) or export from the design program.")


def ghostscript(src, dst, to_cmyk, icc, embed, log):
    """Run pdfwrite. Returns fonts that were replaced by something else."""
    cmd = [tool("gs"), "-dNOPAUSE", "-dBATCH", "-dSAFER", "-sDEVICE=pdfwrite", "-dAutoRotatePages=/None",
           # keep every pixel: no downsampling, and lossless storage wherever gs has to re-encode
           "-dDownsampleColorImages=false", "-dDownsampleGrayImages=false", "-dDownsampleMonoImages=false",
           "-dAutoFilterColorImages=false", "-dColorImageFilter=/FlateEncode",
           "-dAutoFilterGrayImages=false", "-dGrayImageFilter=/FlateEncode"]
    if to_cmyk:
        cmd += ["-sColorConversionStrategy=CMYK", "-dProcessColorModel=/DeviceCMYK", *icc_arguments(icc)]
    cmd += ["-o", dst]
    if embed:
        cmd += ["-c", "<</NeverEmbed [ ]>> setdistillerparams", "-f"]
    out = run(cmd + [src])
    replaced = []
    if embed:
        for name, source in dict.fromkeys(re.findall(r"Loading font (\S+) \(or substitute\) from (.+)", out)):
            name = re.sub(r"^[A-Z]{6}\+", "", name)
            stem = Path(source.strip()).stem
            simple = [re.sub(r"[^a-z0-9]", "", s.lower()) for s in (name, stem)]
            if simple[0] == simple[1]:
                log.append(f"font {name} embedded from {source.strip()}")
            else:
                log.append(f"font {name} was not in the file; {stem} was embedded in its place")
                if not BASE_FONTS.match(name):
                    replaced.append(f"{name} -> {stem}")
    if to_cmyk:
        log.append(f"colours converted to CMYK with {Path(icc).name if icc else 'the default profile of Ghostscript'}")
    return replaced


# ---------------------------------------------------------------- fix: second-renderer verification

EDGE = 3  # pixels ignored at every border: engines round and antialias page and image edges differently


def spread(img, box):
    """How much an area varies: 0 is one flat colour. None when the area is too small to judge."""
    box = (max(0, box[0]) + EDGE, max(0, box[1]) + EDGE, min(img.width, box[2]) - EDGE, min(img.height, box[3]) - EDGE)
    if box[2] - box[0] < 8 or box[3] - box[1] < 8:
        return None
    return max(ImageStat.Stat(img.crop(box)).stddev)


def verify_render(path, use=None):
    """Draw every page with two PDF engines and compare. Returns (status, value, message)."""
    use = (use or engines())[:2]
    if len(use) < 2:
        return SKIP, "only one renderer" if use else "no renderer", \
            "A second PDF engine is needed to catch images that one engine draws and another leaves blank."
    reader, _ = open_pdf(path)
    problems, notes, checked = [], [], 0
    with Renderer(reader) as rd:
        for i, page in enumerate(reader.pages):
            g = Geometry(page)
            dpi = min(100, max(20, capped_dpi(g.mw, g.mh, 100, 3)))
            shots = {e: rd.render(i, dpi=dpi, engine=e) for e in use}
            a, b = (shots[e] for e in use)
            for e, other in (use, use[::-1]):
                mine, theirs = (spread(shots[x], (0, 0, *a.size)) for x in (e, other))
                if mine is not None and mine < 1 and theirs > 4:
                    problems.append(f"page {i + 1} is blank in {e} but not in {other}")
            for im in Walker(reader, page, i + 1, g.unit).images:
                x0, y0, x1, y1 = im["bbox"]
                sx, sy = a.width / (g.media[2] - g.media[0]), a.height / (g.media[3] - g.media[1])
                box = (math.ceil((x0 - g.media[0]) * sx), math.ceil((g.media[3] - y1) * sy),
                       int((x1 - g.media[0]) * sx), int((g.media[3] - y0) * sy))
                sa, sb = spread(a, box), spread(b, box)
                if sa is None or sb is None:
                    continue
                checked += 1
                for e, mine, other, theirs in ((use[0], sa, use[1], sb), (use[1], sb, use[0], sa)):
                    if theirs > 4 and mine < max(1, theirs * 0.1):
                        problems.append(f"page {i + 1}: image {im['name']} is blank in {e} but not in {other}")
            # brightness only: engines legitimately show the same CMYK values as different colours
            small = [s.convert("L").resize((48, 48), Image.BOX) for s in (a, b)]
            diff = ImageStat.Stat(ImageChops.difference(*small)).mean[0]
            if diff > 25:
                notes.append(f"page {i + 1} differs clearly between the two (mean {diff:.0f}/255)")
    names = " and ".join(use)
    if problems:
        return FAIL, f"{names} disagree", "; ".join(dict.fromkeys(problems[:5])) + ". Do not send this file."
    if notes:
        return WARN, f"{names} differ", "; ".join(notes[:5]) + ". Compare both by eye."
    return PASS, f"{names} agree", f"{plural(len(reader.pages), 'page')} and {plural(checked, 'placed image')} compared."


def verify_against_source(src, out):
    """Look for content of the original PDF that is missing from the result, drawn by the same engine.

    Two engines can agree on a page from which Ghostscript has already dropped something.
    """
    engine = next((e for e in engines() if e != "macos"), None)
    if engine is None:
        return SKIP, "no renderer", "Needs poppler (pdftoppm) or Ghostscript (gs)."
    old, _ = open_pdf(src)
    new, _ = open_pdf(out)
    lost, shifted, cells = [], [], (12, 16)
    with Renderer(old) as ra, Renderer(new) as rb:
        for i, (p, q) in enumerate(zip(old.pages, new.pages)):
            shots = []
            for rd, page in ((ra, p), (rb, q)):
                # compare what lies inside the trim; the result knows its trim, the original may have only a page
                box = raw_box(page, "/TrimBox") or raw_box(page, "/MediaBox")
                g = Geometry(page)
                dpi = min(100, max(20, capped_dpi(g.mw, g.mh, 100, 3)))
                img = rd.render(i, dpi=dpi, engine=engine)
                sx, sy = img.width / (g.media[2] - g.media[0]), img.height / (g.media[3] - g.media[1])
                img = img.crop((round((box[0] - g.media[0]) * sx), round((g.media[3] - box[3]) * sy),
                                round((box[2] - g.media[0]) * sx), round((g.media[3] - box[1]) * sy)))
                shots.append(img.resize((cells[0] * 24, cells[1] * 24), Image.BOX))
            gone = 0
            for cx in range(cells[0]):
                for cy in range(cells[1]):
                    box = (cx * 24 + 3, cy * 24 + 3, cx * 24 + 21, cy * 24 + 21)
                    a, b = (ImageStat.Stat(s.crop(box)) for s in shots)
                    # painted before, bare paper now
                    gone += min(a.mean) < 235 and min(b.mean) > 252 and max(b.stddev) < 1
            if gone > cells[0] * cells[1] * 0.02:
                lost.append(f"page {i + 1}: {gone / (cells[0] * cells[1]) * 100:.0f} % of the page was painted and is now white")
            gray = [ImageStat.Stat(s.convert("L").resize((24, 32), Image.BOX)).mean[0] for s in shots]
            if abs(gray[0] - gray[1]) > 40:
                shifted.append(f"page {i + 1} is much {'darker' if gray[1] < gray[0] else 'lighter'} than before")
    if len(old.pages) != len(new.pages):
        lost.append(f"{len(old.pages)} pages went in, {len(new.pages)} came out")
    if lost:
        return FAIL, "content is missing", "; ".join(lost[:5]) + ". Do not send this file."
    if shifted:
        return WARN, "brightness changed", "; ".join(shifted[:5]) + ". Compare both by eye."
    return PASS, "nothing disappeared", f"Compared with the original in {engine}."


# ---------------------------------------------------------------- commands

def emit_json(data):
    print(json.dumps(data, indent=2, ensure_ascii=False))


def cmd_check(a):
    rep = check_file(a.file, make_spec(a))
    emit_json(rep.as_dict()) if a.json else print(rep.text())
    return 2 if rep.verdict == FAIL else 0


def cmd_fix(a):
    spec = make_spec(a)
    src, out = Path(a.file), Path(a.output)
    before = check_file(src, spec)
    raster = before.kind == "raster"
    if out.suffix.lower() != ".pdf":
        raise ToolError("the output of fix is always a PDF: use -o something.pdf")
    if out.exists() and out.resolve() == src.resolve():
        raise ToolError("the output must be a different file; the original is never overwritten")
    if not a.size and (raster or a.add_bleed != "none" or a.resize):
        raise ToolError("--size is required here: the finished size has to come from the print shop, not from a guess")
    if not raster and not a.size and not (a.to_cmyk or a.embed_fonts):
        raise ToolError("nothing to do: give --size with --add-bleed, or --to-cmyk, or --embed-fonts")
    if a.icc and not a.to_cmyk:
        raise ToolError("--icc only makes sense together with --to-cmyk")
    log, replaced = [], []
    with tempfile.TemporaryDirectory(prefix="print-ready-") as tmp:
        step = Path(tmp) / "a.pdf"
        needs_gs = a.to_cmyk or a.embed_fonts
        if needs_gs:
            need_ghostscript()

        def convert(path):
            done = Path(tmp) / "gs.pdf"
            replaced.extend(ghostscript(path, done, a.to_cmyk, a.icc, a.embed_fonts, log))
            return done
        if raster:
            writer = raster_to_pdf(src, spec, a.add_bleed, log)
            writer.pdf_header = "%PDF-1.4"
            writer.write(step)
            step = convert(step) if needs_gs else step
        else:
            reader, enc = open_pdf(src)
            if enc:
                raise ToolError(f"the PDF is {enc}; export it without protection first")
            writer = PdfWriter(clone_from=reader)
            if a.to_cmyk and not a.keep_rgb_black:
                n = rgb_black_to_gray(writer)
                if n:
                    log.append(f"{plural(n, 'pure RGB black colour setting')} changed to black ink only (K), not four-colour black")
            if a.to_cmyk:
                converted, left = rgb_gradients_to_cmyk(writer, icc_arguments(a.icc))
                if converted:
                    log.append(f"{plural(converted, 'RGB gradient')} converted to CMYK and kept as vector")
                if left:
                    log.append(f"{plural(left, 'RGB gradient')} of a complex type: Ghostscript may turn these into coarse "
                               "bitmaps. Look closely, or export as CMYK from the design program")
            if needs_gs:
                writer.write(step)
                writer = PdfWriter(clone_from=PdfReader(convert(step)))
                step = Path(tmp) / "b.pdf"
            if a.size:
                for i in range(len(writer.pages)):
                    fix_pdf_page(writer, i, spec, a.add_bleed, a.resize, a.render_dpi, log)
            writer.pdf_header = max("%PDF-1.4", str(reader.pdf_header)[:8])  # pypdf would write 1.3
            writer.write(step)
        out.parent.mkdir(parents=True, exist_ok=True)
        partial = out.with_name(out.name + ".partial")
        shutil.copyfile(step, partial)
        os.replace(partial, out)
    after = check_file(out, spec)
    if replaced:
        after.add("font_replaced", "Fonts replaced by a different typeface", FAIL, ", ".join(replaced[:5]),
                  "This computer does not have the original font, so the text now looks different although every font "
                  "counts as embedded.", "Export from the source program with fonts embedded or as outlines.")
    if a.no_verify:
        after.add("second_renderer", "Second renderer", SKIP, "turned off", "--no-verify was given.")
    else:
        after.add("second_renderer", "Second renderer", *verify_render(out))
        if not raster:
            after.add("same_as_original", "Compared with the original", *verify_against_source(src, out))
    if a.json:
        emit_json({"tool": "print-ready", "version": VERSION, "schema": SCHEMA, "output": str(out), "actions": log,
                   "before": before.as_dict(), "after": after.as_dict()})
    else:
        print(f"print-ready fix: {src} -> {out}")
        for line in log:
            print(wrap(line, 4).replace("    ", "  - ", 1))
        old = {c["id"]: c for c in before.checks}
        new = {c["id"]: c for c in after.checks}
        print("\n  before -> after")
        for cid in dict.fromkeys([*old, *new]):
            c = new.get(cid) or old[cid]
            b = old[cid]["status"] if cid in old else "-"
            print(f"  {b:<8}-> {new[cid]['status'] if cid in new else 'gone':<8}{c['title']}: "
                  f"{new[cid]['value'] if cid in new else 'no longer reported'}")
        for c in after.checks:
            if c["status"] == FAIL:
                print(f"\n  Still failing: {c['title']}: {c['value']}\n" + wrap(f"{c['message']} {c['fix']}", 4))
        print(f"\n  Verdict: {before.verdict} -> {after.verdict}. Now run preview and look at the result.")
    return 2 if after.verdict == FAIL else 0


def cmd_preview(a):
    spec = make_spec(a)
    src = Path(a.file)
    if not src.is_file():
        raise ToolError(f"{src}: no such file")
    out = Path(a.output)
    if out.exists() and out.resolve() == src.resolve():
        raise ToolError("the output must be a different file; the original is never overwritten")
    rotate = 0
    if src.suffix.lower() in RASTER:
        img = ImageOps.exif_transpose(open_raster(src)).convert("RGB")
        if not spec["size_mm"]:
            raise ToolError("preview of an image needs --size")
        tw, th = orient(spec["size_mm"], *img.size, spec["strict_orientation"])
        with_bleed, _bare = raster_fit(*img.size, (tw, th), spec["bleed_mm"])
        b = spec["bleed_mm"] if with_bleed <= TOL else 0
        size = [max(1, round((v + 2 * b) / 25.4 * a.dpi)) for v in (tw, th)]
        img = ImageOps.fit(img, size)
        per_mm = a.dpi / 25.4
        trim = (b * per_mm, b * per_mm, img.width - b * per_mm, img.height - b * per_mm)
        bleeds = [b]
    else:
        reader, enc = open_pdf(src)
        if reader is None:
            raise ToolError(f"the PDF is {enc}")
        if not 1 <= a.page <= len(reader.pages):
            raise ToolError(f"page {a.page} does not exist; the file has {plural(len(reader.pages), 'page')}")
        g = Geometry(reader.pages[a.page - 1], spec["size_mm"], spec["strict_orientation"])
        dpi = capped_dpi(g.mw, g.mh, a.dpi, 40)
        with Renderer(reader) as rd:
            img = rd.render(a.page - 1, dpi=dpi)
        per_mm, rotate, bleeds = dpi / 25.4, g.rotate, g.bleeds
        trim = tuple((v - o) / g.k * per_mm for v, o in zip(g.trim, g.media[:2] * 2))
        trim = (trim[0], img.height - trim[3], trim[2], img.height - trim[1])
    out.parent.mkdir(parents=True, exist_ok=True)
    draw_overlay(img, trim, spec["safe_mm"] * per_mm, spec, bleeds, rotate).save(out, "PNG")
    print(f"{out}: magenta line = cut, red tint = bleed (cut away), blue dashes = {num(spec['safe_mm'])} mm safe zone")
    if min(bleeds) < 0.05:
        print("  this page has no bleed: the cut line sits on the page edge")
    return 0


def draw_overlay(img, trim, safe, spec, bleeds, rotate):
    x0, y0, x1, y1 = (round(v) for v in trim)
    tint = Image.new("RGB", img.size, (255, 60, 60))
    mask = Image.new("L", img.size, 70)
    ImageDraw.Draw(mask).rectangle((x0, y0, x1, y1), fill=0)
    img = Image.composite(Image.blend(img, tint, 0.35), img, mask.point(lambda v: 255 if v else 0))
    d = ImageDraw.Draw(img)
    line = max(1, round(img.width / 900))
    x1, y1 = min(x1, img.width - 1), min(y1, img.height - 1)
    d.rectangle((x0 + line, y0 + line, x1 - line, y1 - line), outline="white", width=line)  # visible on any colour
    d.rectangle((x0, y0, x1, y1), outline=(255, 0, 200), width=line)
    sx0, sy0, sx1, sy1 = x0 + safe, y0 + safe, x1 - safe, y1 - safe
    step = max(6, line * 6)
    d.rectangle((sx0, sy0, sx1, sy1), outline="white", width=line)
    for a, b, horizontal in ((sx0, sx1, True), (sy0, sy1, False)):
        for fixed in ((sy0, sy1) if horizontal else (sx0, sx1)):
            pos = a
            while pos < b:
                end = min(pos + step, b)
                d.line((pos, fixed, end, fixed) if horizontal else (fixed, pos, fixed, end), fill=(0, 90, 255), width=line)
                pos += step * 2
    img = img.rotate(-rotate, expand=True) if rotate else img
    text = f"cut line {'at page edge: NO BLEED' if min(bleeds) < 0.05 else f'| bleed {num(min(bleeds))} mm'} | safe {num(spec['safe_mm'])} mm"
    try:
        font = ImageFont.load_default(max(10, min(18, img.width // 32)))
    except (TypeError, OSError):
        font = ImageFont.load_default()
    sheet = Image.new("RGB", (img.width + 24, img.height + 48), (120, 120, 120))
    sheet.paste(img, (12, 12))
    ImageDraw.Draw(sheet).text((12, img.height + 20), text, fill="white", font=font)
    return sheet


def build_parser():
    p = argparse.ArgumentParser(prog="preflight.py", description="Check, fix and preview files for print.")
    p.add_argument("--version", action="version", version=f"print-ready {VERSION}")
    sub = p.add_subparsers(dest="command", required=True)
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("file")
    common.add_argument("--size", type=parse_size, help=f"finished size after cutting: {', '.join(SIZES)} or WxH in mm")
    common.add_argument("--bleed", type=float, help="required bleed per side in mm (default 3)")
    common.add_argument("--safe", type=float, help="distance text must keep from the cut edge in mm (default 3)")
    common.add_argument("--min-dpi", type=float, help="images below this fail (default 300)")
    common.add_argument("--warn-dpi", type=float, help="images between --min-dpi and this only warn")
    common.add_argument("--color", choices=("cmyk", "rgb", "any"), default="any", help="what the print shop asks for")
    common.add_argument("--max-ink", type=float, default=300, help="total ink limit in percent (default 300)")
    common.add_argument("--strict-orientation", action="store_true", help="do not accept the size turned by 90 degrees")

    c = sub.add_parser("check", parents=[common], help="measure the file and report PASS/WARN/FAIL")
    c.add_argument("--json", action="store_true")
    c.set_defaults(func=cmd_check)

    f = sub.add_parser("fix", parents=[common], help="apply mechanical fixes, then check again")
    f.add_argument("-o", "--output", required=True)
    f.add_argument("--add-bleed", choices=("mirror", "scale", "none"), default="none")
    f.add_argument("--resize", action="store_true", help="scale in proportion to --size when only the size differs")
    f.add_argument("--render-dpi", type=float, default=300, help="resolution of the mirrored bleed (default 300)")
    f.add_argument("--to-cmyk", action="store_true", help="convert colours with Ghostscript")
    f.add_argument("--icc", help="CMYK ICC profile from the print shop, for --to-cmyk")
    f.add_argument("--keep-rgb-black", action="store_true", help="let RGB black become four-colour black")
    f.add_argument("--embed-fonts", action="store_true", help="embed missing fonts with Ghostscript")
    f.add_argument("--no-verify", action="store_true", help="skip the comparisons with a second PDF engine and with the original")
    f.add_argument("--json", action="store_true")
    f.set_defaults(func=cmd_fix)

    v = sub.add_parser("preview", parents=[common], help="PNG with cut line, bleed and safe zone drawn on it")
    v.add_argument("-o", "--output", required=True)
    v.add_argument("--page", type=int, default=1)
    v.add_argument("--dpi", type=float, default=100)
    v.set_defaults(func=cmd_preview)
    return p


def main(argv=None):
    try:
        args = build_parser().parse_args(argv)
    except SystemExit as exc:  # argparse uses 2, which here means "file failed the check"
        return 1 if exc.code else 0
    try:
        return args.func(args)
    except ToolError as exc:
        print(f"error: {exc}", file=sys.stderr)
    except OSError as exc:
        print(f"error: {exc}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
