"""Tests for preflight.py. Every fixture is built here; nothing is downloaded and no system font is needed."""
import contextlib
import importlib.util
import io
import json
import shutil
import tempfile
import unittest
import zlib
from pathlib import Path
from unittest import mock

from PIL import Image, ImageCms, ImageDraw, ImageFont, ImageOps
from pypdf import PdfReader, PdfWriter

SCRIPT = Path(__file__).resolve().parents[1] / "skills" / "print-ready" / "scripts" / "preflight.py"
_spec = importlib.util.spec_from_file_location("preflight", SCRIPT)
pf = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(pf)

MM = 72 / 25.4
HAS_GS = bool(shutil.which("gs"))
HAS_POPPLER = bool(shutil.which("pdftoppm"))
needs_gs = unittest.skipUnless(HAS_GS, "Ghostscript not installed")
needs_render = unittest.skipUnless(HAS_GS or HAS_POPPLER, "no PDF renderer installed")
needs_two = unittest.skipUnless(len(pf.engines()) >= 2, "needs two PDF renderers")


def pdf_bytes(objects):
    out, offsets = b"%PDF-1.7\n%\xe2\xe3\xcf\xd3\n", []
    for i, body in enumerate(objects, 1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % i + body + b"\nendobj\n"
    start = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1)
    out += b"".join(b"%010d 00000 n \n" % o for o in offsets)
    return out + b"trailer\n<</Size %d/Root 1 0 R>>\nstartxref\n%d\n%%%%EOF\n" % (len(objects) + 1, start)


def stream(entries, data):
    data = zlib.compress(data)
    return b"<<" + entries + b"/Filter/FlateDecode/Length %d>>\nstream\n" % len(data) + data + b"\nendstream"


def picture(w, h, mode="RGB"):
    """A gradient with structure in every channel, so a blank rendering is easy to tell apart."""
    g = Image.linear_gradient("L").resize((w, h))
    r = Image.radial_gradient("L").resize((w, h))
    bands = [g, r, ImageOps.flip(g), Image.new("L", (w, h), 0)]
    return Image.merge(mode, bands[:len(mode)])


class Doc:
    """One-page PDF builder. Objects 1-4 are catalog, pages, page and content."""

    def __init__(self, w=148, h=210):
        self.w, self.h, self.extra = w, h, []
        self.fonts, self.xobjects, self.patterns = b"", b"", b""
        self.content, self.page = b"", b""

    def obj(self, body):
        self.extra.append(body)
        return 4 + len(self.extra)

    def image(self, name, img, icc=None):
        space = {"RGB": b"/DeviceRGB", "CMYK": b"/DeviceCMYK", "L": b"/DeviceGray"}[img.mode]
        if icc is not None:
            space = b"[/ICCBased %d 0 R]" % self.obj(stream(b"/N %d" % len(img.getbands()), icc))
        ref = self.obj(stream(b"/Type/XObject/Subtype/Image/BitsPerComponent 8/Width %d/Height %d/ColorSpace" % img.size
                              + space, img.tobytes()))
        self.xobjects += b"/%s %d 0 R" % (name, ref)

    def form(self, name, matrix, content, resources=b""):
        ref = self.obj(stream(b"/Type/XObject/Subtype/Form/BBox[0 0 5000 5000]/Matrix[%s]/Resources<<%s>>"
                              % (matrix, resources), content))
        self.xobjects += b"/%s %d 0 R" % (name, ref)

    def font(self, name, base, embedded=False):
        if not embedded:
            self.fonts += b"/%s<</Type/Font/Subtype/Type1/BaseFont/%s/Encoding/WinAnsiEncoding>>" % (name, base)
            return
        source = ImageFont.load_default(12).path  # Pillow carries a small TrueType font as a file object
        data = source.getvalue()
        face = ImageFont.truetype(io.BytesIO(data), 1000)
        widths = b" ".join(b"%d" % round(face.getlength(chr(c))) for c in range(32, 127))
        file = self.obj(stream(b"/Length1 %d" % len(data), data))
        desc = self.obj(b"<</Type/FontDescriptor/FontName/%s/Flags 32/FontBBox[0 -200 1000 900]/ItalicAngle 0/Ascent 900"
                        b"/Descent -200/CapHeight 700/StemV 80/FontFile2 %d 0 R>>" % (base, file))
        self.fonts += (b"/%s<</Type/Font/Subtype/TrueType/BaseFont/%s/Encoding/WinAnsiEncoding/FirstChar 32/LastChar 126"
                       b"/Widths[%s]/FontDescriptor %d 0 R>>" % (name, base, widths, desc))

    def box(self, key, inset):
        x = inset * MM
        self.page += b"/%s[%.3f %.3f %.3f %.3f]" % (key, x, x, self.w * MM - x, self.h * MM - x)

    def save(self, path):
        page = (b"<</Type/Page/Parent 2 0 R/MediaBox[0 0 %.3f %.3f]/Contents 4 0 R/Resources<</Font<<%s>>/XObject<<%s>>"
                b"/Pattern<<%s>>>>%s>>" % (self.w * MM, self.h * MM, self.fonts, self.xobjects, self.patterns, self.page))
        path.write_bytes(pdf_bytes([b"<</Type/Catalog/Pages 2 0 R>>", b"<</Type/Pages/Kids[3 0 R]/Count 1>>",
                                    page, stream(b"", self.content), *self.extra]))
        return path


def fill(color, doc):
    return b"%s 0 0 %.3f %.3f re f " % (color, doc.w * MM, doc.h * MM)


GRADIENT = (b"/P1<</PatternType 2/Shading<</ShadingType 2/ColorSpace/DeviceRGB/Coords[0 0 %.3f 0]/Function<</FunctionType 2"
            b"/Domain[0 1]/C0[1 0 0]/C1[0 0 1]/N 1>>/Extend[false false]>>>>")


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)

    def cli(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = pf.main([str(a) for a in args])
        return code, out.getvalue(), err.getvalue()

    def check(self, path, *args):
        code, out, err = self.cli("check", path, "--json", *args)
        self.assertEqual(err, "")
        data = json.loads(out)
        self.assertEqual(code, 2 if data["verdict"] == "FAIL" else 0)
        return {c["id"]: c for c in data["checks"]}

    def status(self, path, cid, *args):
        return self.check(path, *args)[cid]["status"]

    def doc(self, w=148, h=210, content=b"0 0 0 1 k 100 200 100 50 re f"):
        d = Doc(w, h)
        d.content = content
        return d


class SizeAndBleed(Base):
    def test_no_bleed_fails(self):
        c = self.check(self.doc().save(self.dir / "a.pdf"), "--size", "A5")["size_bleed"]
        self.assertEqual(c["status"], "FAIL")
        self.assertIn("no bleed", c["value"])

    def test_bleed_without_trimbox_passes(self):
        c = self.check(self.doc(154, 216).save(self.dir / "a.pdf"), "--size", "A5")["size_bleed"]
        self.assertEqual(c["status"], "PASS")
        self.assertAlmostEqual(c["measured"]["min_bleed_mm"], 3, places=1)

    def test_bleed_with_trimbox_passes(self):
        d = self.doc(154, 216)
        d.box(b"TrimBox", 3)
        self.assertEqual(self.status(d.save(self.dir / "a.pdf"), "size_bleed", "--size", "A5"), "PASS")

    def test_crop_mark_margin_uses_bleedbox(self):
        d = self.doc(168, 230)
        d.box(b"TrimBox", 10)
        d.box(b"BleedBox", 9)
        c = self.check(d.save(self.dir / "a.pdf"), "--size", "A5")["size_bleed"]
        self.assertEqual(c["status"], "FAIL")
        self.assertIn("only 1 mm", c["value"])

    def test_too_little_bleed_fails(self):
        self.assertEqual(self.status(self.doc(151, 213).save(self.dir / "a.pdf"), "size_bleed", "--size", "A5"), "FAIL")

    def test_wrong_size_fails_and_names_both_sizes(self):
        c = self.check(self.doc(210, 210).save(self.dir / "a.pdf"), "--size", "A5")["size_bleed"]
        self.assertEqual(c["status"], "FAIL")
        self.assertIn("210 x 210", c["value"])

    def test_orientation(self):
        p = self.doc(216, 154).save(self.dir / "a.pdf")
        self.assertEqual(self.status(p, "size_bleed", "--size", "A5"), "PASS")
        self.assertEqual(self.status(p, "size_bleed", "--size", "A5", "--strict-orientation"), "FAIL")

    def test_rotated_page_counts_as_seen_in_strict_mode(self):
        d = self.doc(154, 216)
        d.page += b"/Rotate 90"
        p = d.save(self.dir / "a.pdf")
        self.assertEqual(self.status(p, "size_bleed", "--size", "210x148", "--strict-orientation"), "PASS")
        self.assertEqual(self.status(p, "size_bleed", "--size", "148x210", "--strict-orientation"), "FAIL")

    def test_without_size_only_reports(self):
        c = self.check(self.doc().save(self.dir / "a.pdf"))["size_bleed"]
        self.assertEqual(c["status"], "INFO")
        self.assertIn("A5", c["value"])

    def test_mixed_sizes_warn(self):
        w = PdfWriter()
        for i, size in enumerate(((154, 216), (216, 303))):
            w.append(self.doc(*size).save(self.dir / f"{i}.pdf"))
        w.write(self.dir / "m.pdf")
        self.assertEqual(self.status(self.dir / "m.pdf", "mixed_sizes"), "WARN")

    def test_defaults_are_reported_as_assumptions(self):
        p = self.doc().save(self.dir / "a.pdf")
        _, out, _ = self.cli("check", p, "--size", "A5")
        self.assertIn("assumed, not confirmed", out)
        _, out, _ = self.cli("check", p, "--size", "A5", "--bleed", 3, "--min-dpi", 300, "--safe", 3)
        self.assertNotIn("assumed, not confirmed", out)

    @needs_render
    def test_white_bleed_is_found(self):
        d = self.doc(154, 216)
        d.box(b"TrimBox", 3)
        d.content = b"0 0 1 rg %.3f %.3f %.3f %.3f re f" % tuple(v * MM for v in (3, 3, 148, 210))
        self.assertEqual(self.status(d.save(self.dir / "a.pdf"), "bleed_art", "--size", "A5"), "FAIL")
        d.content = fill(b"0 0 1 rg", d)
        self.assertEqual(self.status(d.save(self.dir / "b.pdf"), "bleed_art", "--size", "A5"), "PASS")


class ImageResolution(Base):
    def lowest(self, doc, *args):
        return self.check(doc.save(self.dir / "i.pdf"), "--size", "A5", *args)["image_resolution"]

    def test_72_and_300_dpi(self):
        d = self.doc(154, 216, b"q 144 0 0 144 50 50 cm /Lo Do Q q 72 0 0 72 250 50 cm /Hi Do Q")
        d.image(b"Lo", picture(144, 144))
        d.image(b"Hi", picture(300, 300))
        c = self.lowest(d)
        self.assertEqual(c["status"], "FAIL")
        self.assertEqual([im["dpi"] for im in c["measured"]["images"]], [72, 300])
        self.assertEqual(c["measured"]["images"][0]["placed_mm"], [50.8, 50.8])
        self.assertNotIn("just upscale", c["fix"].lower())

    def test_nested_cm(self):
        d = self.doc(154, 216, b"q 2 0 0 2 10 10 cm q 0.5 0 0 0.5 0 0 cm 72 0 0 72 0 0 cm /Hi Do Q Q")
        d.image(b"Hi", picture(300, 300))
        c = self.lowest(d)
        self.assertEqual((c["status"], c["measured"]["lowest_dpi"]), ("PASS", 300))

    def test_rotated_image(self):
        d = self.doc(154, 216, b"q 0 72 -72 0 200 100 cm /Hi Do Q")
        d.image(b"Hi", picture(300, 300))
        self.assertEqual(self.lowest(d)["measured"]["lowest_dpi"], 300)

    def test_inside_form_xobject_with_matrix(self):
        d = self.doc(154, 216, b"q 2 0 0 2 0 0 cm /Fm Do Q")
        d.image(b"Hi", picture(300, 300))
        d.form(b"Fm", b"2 0 0 2 0 0", b"q 72 0 0 72 5 5 cm /Hi Do Q", b"/XObject<<" + d.xobjects + b">>")
        c = self.lowest(d)
        self.assertEqual((c["status"], c["measured"]["lowest_dpi"]), ("FAIL", 75))

    def test_warn_band(self):
        d = self.doc(154, 216, b"q 72 0 0 72 50 50 cm /I Do Q")
        d.image(b"I", picture(200, 200))
        self.assertEqual(self.lowest(d, "--min-dpi", 150, "--warn-dpi", 250)["status"], "WARN")

    def test_flat_colour_pixel_is_ignored(self):
        d = self.doc(154, 216, b"q 400 0 0 400 0 0 cm /I Do Q")
        d.image(b"I", Image.new("RGB", (1, 1), "red"))
        self.assertEqual(self.lowest(d)["status"], "INFO")

    def test_inline_image(self):
        d = self.doc(154, 216, b"q 72 0 0 72 50 50 cm BI /W 10 /H 10 /BPC 8 /CS /G ID " + b"\x40" * 100 + b"\nEI Q")
        self.assertEqual(self.lowest(d)["measured"]["lowest_dpi"], 10)


class ColourFontsText(Base):
    def test_rgb_and_cmyk_images(self):
        for mode, want in (("RGB", "FAIL"), ("CMYK", "PASS")):
            d = self.doc(154, 216, b"q 72 0 0 72 50 50 cm /I Do Q")
            d.image(b"I", picture(300, 300, mode))
            p = d.save(self.dir / f"{mode}.pdf")
            self.assertEqual(self.status(p, "color", "--color", "cmyk"), want)
        self.assertEqual(self.status(self.dir / "RGB.pdf", "color"), "WARN")

    def test_vector_rgb_and_spot(self):
        p = self.doc(content=b"1 0 0 rg 0 0 50 50 re f").save(self.dir / "a.pdf")
        self.assertEqual(self.status(p, "color", "--color", "cmyk"), "FAIL")
        cs = pf.ArrayObject([pf.NameObject("/Separation"), pf.NameObject("/CutContour"), pf.NameObject("/DeviceCMYK")])
        self.assertEqual(pf.color_space(cs, {})[:2], ("spot", ["CutContour"]))
        cs[1] = pf.NameObject("/Black")
        self.assertEqual(pf.color_space(cs, {})[0], "cmyk")

    def test_unembedded_font_fails(self):
        d = self.doc(content=b"BT /F1 12 Tf 100 200 Td (Hello) Tj ET")
        d.font(b"F1", b"Helvetica")
        c = self.check(d.save(self.dir / "a.pdf"))["fonts"]
        self.assertEqual((c["status"], c["measured"]["not_embedded"]), ("FAIL", ["Helvetica"]))

    def test_embedded_font_passes(self):
        d = self.doc(content=b"BT /F1 12 Tf 100 200 Td (Hello) Tj ET")
        d.font(b"F1", b"ABCDEF+Demo", embedded=True)
        self.assertEqual(self.status(d.save(self.dir / "a.pdf"), "fonts"), "PASS")

    def test_type0_descendant(self):
        n, dic = pf.NameObject, pf.DictionaryObject
        for key, embedded in (("/FontFile3", True), ("/Flags", False)):
            child = dic({n("/FontDescriptor"): dic({n(key): pf.NumberObject(4)}),
                         n("/W"): pf.ArrayObject([pf.NumberObject(3), pf.ArrayObject([pf.NumberObject(250)])])})
            f = pf.Font(dic({n("/Subtype"): n("/Type0"), n("/BaseFont"): n("/X"), n("/DescendantFonts"): pf.ArrayObject([child])}))
            self.assertEqual(f.embedded, embedded)
            self.assertEqual((f.widths[3], f.codes(b"\0\3")), (250, [3]))

    def test_safe_zone(self):
        for x, want in ((3 + 1, "WARN"), (3 + 20, "PASS")):
            d = self.doc(154, 216, b"BT /F1 12 Tf %.3f 200 Td (Edge) Tj ET" % (x * MM))
            d.font(b"F1", b"Demo", embedded=True)
            c = self.check(d.save(self.dir / "a.pdf"), "--size", "A5")["safe_zone"]
            self.assertEqual(c["status"], want)
        self.assertIn("best effort", c["title"])

    def test_safe_zone_sees_the_right_end_of_a_line(self):
        d = self.doc(154, 216, b"BT /F1 20 Tf %.3f 200 Td (A long line of text) Tj ET" % (95 * MM))
        d.font(b"F1", b"Demo", embedded=True)
        c = self.check(d.save(self.dir / "a.pdf"), "--size", "A5")["safe_zone"]
        self.assertEqual(c["status"], "WARN")
        self.assertEqual(c["measured"]["items"][0]["text"], "A long line of text")

    def test_letters_written_one_by_one_are_joined(self):
        d = self.doc(content=b"BT /F1 12 Tf 100 200 Td (H) Tj (i) Tj ( ) Tj (you) Tj 0 -60 Td (Next) Tj ET")
        d.font(b"F1", b"Demo", embedded=True)
        r = PdfReader(d.save(self.dir / "a.pdf"))
        self.assertEqual([t["text"] for t in pf.Walker(r, r.pages[0], 1, 1).texts], ["Hi you", "Next"])

    def test_text_in_the_bleed_is_cut_off(self):
        d = self.doc(154, 216, b"BT /F1 6 Tf 100 1.5 Td (www.example.org) Tj ET")
        d.font(b"F1", b"Demo", embedded=True)
        c = self.check(d.save(self.dir / "a.pdf"), "--size", "A5")
        self.assertEqual((c["text_cut_off"]["status"], c["safe_zone"]["status"]), ("FAIL", "SKIPPED"))

    def test_black_text_in_four_inks(self):
        d = self.doc(content=b"BT /F1 12 Tf 0.7 0.6 0.6 0.9 k 100 200 Td (Hello) Tj ET")
        d.font(b"F1", b"Demo", embedded=True)
        self.assertEqual(self.status(d.save(self.dir / "a.pdf"), "black_text"), "WARN")

    def test_hairline_scaled_by_ctm(self):
        p = self.doc(content=b"0.1 0 0 0.1 0 0 cm 1 w 0 0 m 500 500 l S").save(self.dir / "a.pdf")
        self.assertEqual(self.status(p, "hairlines"), "WARN")
        p = self.doc(content=b"1 w 0 0 m 500 500 l S").save(self.dir / "b.pdf")
        self.assertNotIn("hairlines", self.check(p))

    def test_empty_icc_profile_is_reported(self):
        d = self.doc(154, 216, b"q 72 0 0 72 50 50 cm /I Do Q")
        d.image(b"I", picture(300, 300), icc=b"")
        self.assertEqual(self.status(d.save(self.dir / "a.pdf"), "icc_profiles"), "FAIL")
        d = self.doc(154, 216, b"q 72 0 0 72 50 50 cm /I Do Q")
        d.image(b"I", picture(300, 300), icc=ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes())
        self.assertNotIn("icc_profiles", self.check(d.save(self.dir / "b.pdf")))

    @needs_gs
    def test_ink(self):
        for color, want, peak in ((b"1 1 1 1 k", "WARN", 400), (b"0 0 0 1 k", "PASS", 100)):
            d = self.doc()
            d.content = fill(color, d)
            c = self.check(d.save(self.dir / "a.pdf"))["ink"]
            self.assertEqual(c["status"], want)
            self.assertAlmostEqual(c["measured"]["max_percent"], peak, delta=2)

    def test_missing_tools_degrade(self):
        d = self.doc(154, 216)
        with mock.patch.object(pf, "tool", lambda name: None):
            c = self.check(d.save(self.dir / "a.pdf"), "--size", "A5")
        self.assertEqual((c["ink"]["status"], c["bleed_art"]["status"]), ("SKIPPED", "SKIPPED"))
        self.assertIn("Ghostscript not found", c["ink"]["value"])


class FilesAndErrors(Base):
    def encrypted(self, user):
        w = PdfWriter(clone_from=self.doc().save(self.dir / "plain.pdf"))
        w.encrypt(user, "owner", algorithm="RC4-128")
        w.write(self.dir / "enc.pdf")
        return self.dir / "enc.pdf"

    def test_encrypted(self):
        self.assertEqual(list(self.check(self.encrypted("secret"))), ["encryption"])
        c = self.check(self.encrypted(""))
        self.assertEqual(c["encryption"]["status"], "FAIL")
        self.assertIn("size_bleed", c)

    def test_exit_codes(self):
        self.assertEqual(self.cli("check", self.dir / "none.pdf")[0], 1)
        self.assertEqual(self.cli("check", self.doc().save(self.dir / "a.pdf"), "--size", "banana")[0], 1)
        (self.dir / "t.txt").write_text("hi")
        self.assertEqual(self.cli("check", self.dir / "t.txt")[0], 1)
        self.assertEqual(self.cli("check", self.dir / "a.pdf", "--size", "A5")[0], 2)
        self.assertEqual(self.cli("check", self.doc(154, 216).save(self.dir / "b.pdf"), "--size", "A5")[0], 0)

    def test_sizes(self):
        self.assertEqual(pf.parse_size("a5"), (148, 210))
        self.assertEqual(pf.parse_size("85x55"), (85, 55))
        self.assertEqual(pf.parse_size("99.5 x 210 mm"), (99.5, 210))

    def test_raster(self):
        full, bare, wrong = self.dir / "full.jpg", self.dir / "bare.png", self.dir / "wrong.png"
        picture(1819, 2551).save(full, icc_profile=ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes())
        picture(1748, 2480).save(bare)
        picture(1000, 1000).save(wrong)
        c = self.check(full, "--size", "A5")
        self.assertEqual((c["size_bleed"]["status"], c["image_resolution"]["status"]), ("PASS", "PASS"))
        self.assertTrue(c["color"]["measured"]["icc_embedded"])
        c = self.check(bare, "--size", "A5")
        self.assertIn("no bleed", c["size_bleed"]["value"])
        c = self.check(wrong, "--size", "A5")
        self.assertEqual((c["size_bleed"]["status"], c["image_resolution"]["status"]), ("FAIL", "FAIL"))
        self.assertIn("does not fit", c["size_bleed"]["value"])


class Fix(Base):
    def boxes(self, path):
        g = pf.Geometry(PdfReader(path).pages[0])
        return [round(v, 1) for v in (g.mw, g.mh, g.tw, g.th)]

    def shot(self, path, dpi=72):
        with pf.Renderer(PdfReader(path)) as rd:
            return rd.render(0, dpi=dpi)

    def gradient_doc(self):
        d = self.doc()
        d.patterns = GRADIENT % (d.w * MM)
        d.content = b"/Pattern cs /P1 scn 0 0 %.3f %.3f re f" % (d.w * MM, d.h * MM)
        return d.save(self.dir / "g.pdf")

    def test_scale_sets_boxes_and_moves_gradients_along(self):
        out = self.dir / "o.pdf"
        code, _, err = self.cli("fix", self.gradient_doc(), "-o", out, "--size", "A5", "--add-bleed", "scale")
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(self.boxes(out), [154, 216, 148, 210])
        if HAS_GS or HAS_POPPLER:
            img = self.shot(out)
            left, right = img.getpixel((2, 100)), img.getpixel((img.width - 3, 100))
            self.assertGreater(left[0], 220)
            self.assertGreater(right[2], 220)  # white here means the gradient stayed behind
            self.assertLess(right[0], 40)

    @needs_render
    def test_mirror_keeps_the_page_in_place(self):
        d = self.doc()
        # yellow page, blue mark 20 mm in; the mark must stay 20 mm from the cut
        d.content = fill(b"1 1 0 rg", d) + b"0 0 1 rg %.3f 200 30 30 re f" % (20 * MM)
        out = self.dir / "o.pdf"
        code, text, err = self.cli("fix", d.save(self.dir / "a.pdf"), "-o", out, "--size", "A5", "--add-bleed", "mirror")
        self.assertEqual((code, err), (0, ""), text)
        self.assertEqual(self.boxes(out), [154, 216, 148, 210])
        img = self.shot(out, 254)  # 10 px per mm
        y = img.height - round((3 + 200 / MM + 5) * 10)
        self.assertEqual(img.getpixel((228, y)), (255, 255, 0))
        self.assertEqual(img.getpixel((232, y)), (0, 0, 255))
        for x in (0, 15, 28, 29, 30, 31, img.width - 1):  # bleed and seam: no white line
            self.assertLess(img.getpixel((x, 1000))[2], 40, x)

    @needs_gs
    def test_mirror_of_cmyk_page_stays_cmyk(self):
        d = self.doc()
        d.content = fill(b"1 0.5 0 0 k", d)
        out = self.dir / "o.pdf"
        self.cli("fix", d.save(self.dir / "a.pdf"), "-o", out, "--size", "A5", "--add-bleed", "mirror")
        c = self.check(out, "--size", "A5", "--color", "cmyk")
        self.assertEqual((c["color"]["status"], c["bleed_art"]["status"]), ("PASS", "PASS"))

    @needs_render
    def test_unpainted_sliver_is_not_mirrored(self):
        d = self.doc(148.2, 210)  # what a browser makes of 148 mm: the artwork ends 0.2 mm before the page does
        d.content = b"0 0 1 rg 0 0 %.3f %.3f re f" % (148 * MM, 210 * MM)
        out = self.dir / "o.pdf"
        for method in ("mirror", "scale"):
            code, text, _ = self.cli("fix", d.save(self.dir / "a.pdf"), "-o", out, "--size", "A5", "--add-bleed", method)
            self.assertEqual(code, 0, text)
            self.assertIn("unpainted sliver", text)
            row = self.shot(out, 254).crop((0, 1000, 1540, 1001))
            self.assertLess(row.crop((1, 0, 1539, 1)).getextrema()[0][1], 30, method)

    @needs_render
    def test_white_margin_is_not_a_sliver(self):
        d = self.doc(content=b"0 0 1 rg 100 100 100 100 re f")
        w = PdfWriter(clone_from=d.save(self.dir / "a.pdf"))
        g = pf.Geometry(w.pages[0])
        self.assertEqual(pf.painted_box(w, 0, g), g.trim)

    def test_mirror_out_pixels(self):
        img = Image.new("RGB", (4, 3))
        img.putdata([(x * 10, y * 10, 0) for y in range(3) for x in range(4)])
        big = pf.mirror_out(img, 2, 1)
        self.assertEqual(big.size, (8, 5))
        self.assertEqual([big.getpixel((x, 1))[0] for x in range(8)], [10, 0, 0, 10, 20, 30, 30, 20])
        self.assertEqual([big.getpixel((2, y))[1] for y in range(5)], [0, 0, 10, 20, 20])

    def test_seal_edges(self):
        img = Image.new("L", (6, 6), 50)
        ImageDraw.Draw(img).rectangle((0, 0, 5, 5), outline=255)
        self.assertEqual(pf.seal_edges(img).getextrema(), (50, 50))

    def test_long_runs_ignore_letters(self):
        self.assertEqual(pf.long_runs([1, 1, 0, 1, 1, 1, 1, 1], 4), 5)

    def test_existing_bleed_only_gets_boxes(self):
        out = self.dir / "o.pdf"
        d = self.doc(154, 216)
        d.content = fill(b"0 0 0 0.2 k", d)
        code, text, _ = self.cli("fix", d.save(self.dir / "a.pdf"), "-o", out, "--size", "A5", "--add-bleed", "mirror")
        self.assertEqual(code, 0)
        self.assertIn("bleed was already there", text)
        self.assertTrue(pf.Geometry(PdfReader(out).pages[0]).has_trimbox)

    def test_wrong_proportions_are_refused(self):
        p = self.doc(200, 200).save(self.dir / "a.pdf")
        code, _, err = self.cli("fix", p, "-o", self.dir / "o.pdf", "--size", "A5", "--add-bleed", "scale", "--resize")
        self.assertEqual(code, 1)
        self.assertIn("will not be stretched", err)
        self.assertFalse((self.dir / "o.pdf").exists())

    def test_resize_needs_the_flag(self):
        d = self.doc(210, 297)
        d.content = fill(b"0 0 0 0.2 k", d)
        p, out = d.save(self.dir / "a.pdf"), self.dir / "o.pdf"
        args = ("fix", p, "-o", out, "--size", "A5", "--add-bleed", "scale")
        self.assertEqual(self.cli(*args)[0], 1)
        self.assertEqual(self.cli(*args, "--resize")[0], 0)
        self.assertEqual(self.boxes(out), [154, 216, 148, 210])

    def test_never_overwrites_the_input(self):
        p = self.doc().save(self.dir / "a.pdf")
        self.assertEqual(self.cli("fix", p, "-o", p, "--size", "A5", "--add-bleed", "scale")[0], 1)

    def test_raster_to_pdf(self):
        jpg, png, out = self.dir / "a.jpg", self.dir / "a.png", self.dir / "o.pdf"
        picture(1819, 2551).save(jpg, quality=90)
        self.assertEqual(self.cli("fix", jpg, "-o", out, "--size", "A5")[0], 0)
        self.assertEqual(self.boxes(out), [154, 216, 148, 210])
        x = PdfReader(out).pages[0]["/Resources"]["/XObject"]["/Im0"]
        self.assertEqual(x._data, jpg.read_bytes())  # the JPEG goes in untouched
        picture(1748, 2480).save(png)
        self.assertEqual(self.cli("fix", png, "-o", out, "--size", "A5")[0], 1)
        for method in ("mirror", "scale"):
            code, text, err = self.cli("fix", png, "-o", out, "--size", "A5", "--add-bleed", method, "--min-dpi", 285)
            self.assertEqual((code, err), (0, ""), text)
            self.assertEqual(self.boxes(out), [154, 216, 148, 210])

    def cmyk(self, d, *args):
        return self.cli_cmyk(d.save(self.dir / "a.pdf"), *args)

    def cli_cmyk(self, path, *args):
        out = self.dir / "o.pdf"
        code, text, err = self.cli("fix", path, "-o", out, "--to-cmyk", "--color", "cmyk", *args)
        self.assertEqual(err, "")
        return out, text, code

    @needs_gs
    def test_to_cmyk_keeps_rgb_black_text_pure_black(self):
        d = self.doc(content=b"BT /F1 20 Tf 0 0 0 rg 100 300 Td (Black) Tj 1 0 0 rg 0 -40 Td (Red) Tj ET")
        d.font(b"F1", b"Demo", embedded=True)
        out, text, code = self.cmyk(d)
        self.assertEqual(code, 0, text)
        page = PdfReader(out).pages[0]
        fills = {t["text"]: t["fill"] for t in pf.Walker(PdfReader(out), page, 1, 1).texts}
        self.assertEqual(fills["Black"], ("gray", (0.0,)))
        self.assertEqual(fills["Red"][0], "cmyk")
        out, text, _ = self.cmyk(d, "--keep-rgb-black")
        fills = {t["text"]: t["fill"] for t in pf.Walker(PdfReader(out), PdfReader(out).pages[0], 1, 1).texts}
        self.assertEqual(fills["Black"][0], "cmyk")
        self.assertGreater(min(fills["Black"][1]), 0.5)
        self.assertIn("Black text in four inks", text)

    def test_black_rewrite_reaches_every_page(self):
        src = self.doc(content=b"0 0 0 rg 0 0 10 10 re f").save(self.dir / "a.pdf")
        w = PdfWriter()
        for _ in range(12):
            w.append(src)
        self.assertEqual(pf.rgb_black_to_gray(w), 12)
        self.assertEqual({w.pages[i].get_contents().get_data().split()[1] for i in range(12)}, {b"g"})

    def test_black_rewrite_restores_the_colour_space(self):
        icc = ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes()
        d = self.doc()
        ref = d.obj(stream(b"/N 3", icc))
        d.page = b""
        d.content = b"/C cs 0 0 0 scn 0 0 10 10 re f 1 0 0 scn 20 0 10 10 re f"
        d.patterns += b">>/ColorSpace<</C[/ICCBased %d 0 R]" % ref
        w = PdfWriter(clone_from=d.save(self.dir / "a.pdf"))
        self.assertEqual(pf.rgb_black_to_gray(w), 1)
        data = b" ".join(w.pages[0].get_contents().get_data().split())
        self.assertEqual(data, b"/C cs 0 g 0 0 10 10 re f /C cs 1 0 0 scn 20 0 10 10 re f")

    @needs_gs
    def test_to_cmyk_keeps_gradients_as_vectors(self):
        out, text, code = self.cli_cmyk(self.gradient_doc(), "--size", "A5", "--add-bleed", "mirror")
        self.assertEqual(code, 0, text)
        self.assertIn("1 RGB gradient converted", text)
        r = PdfReader(out)
        w = pf.Walker(r, r.pages[0], 1, 1)
        self.assertEqual(len(w.images), 4)  # the four bleed strips, no bitmap in place of the gradient
        self.assertEqual((w.colors["rgb"], w.colors["cmyk"] > 0), (0, True))
        img = self.shot(out)
        left, right = img.getpixel((12, 100)), img.getpixel((img.width - 13, 100))
        self.assertGreater(left[0] - left[2], 150)
        self.assertGreater(right[2] - right[0], 60)

    @needs_gs
    def test_content_lost_in_conversion_is_caught(self):
        """MaxShadingBitmapSize made a gradient vanish in Ghostscript 10.07.1; both renderers agreed on the empty page."""
        src, empty = self.gradient_doc(), self.doc(content=b"").save(self.dir / "empty.pdf")
        self.assertEqual(pf.verify_against_source(src, empty)[0], "FAIL")
        self.assertEqual(pf.verify_against_source(src, src)[0], "PASS")

    @needs_gs
    def test_to_cmyk_images_and_boxes(self):
        d = self.doc(154, 216, b"q 200 0 0 200 100 200 cm /I Do Q")
        d.box(b"TrimBox", 3)
        d.image(b"I", picture(900, 900), icc=ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes())
        out, text, code = self.cmyk(d, "--size", "A5")
        self.assertEqual(code, 0, text)
        c = self.check(out, "--size", "A5", "--color", "cmyk")
        self.assertEqual((c["size_bleed"]["status"], c["color"]["status"]), ("PASS", "PASS"))
        self.assertEqual(c["image_resolution"]["measured"]["images"][0]["pixels"], [900, 900])

    @needs_gs
    def test_embed_fonts_reports_a_substituted_typeface(self):
        for base, want in ((b"Helvetica", 0), (b"NoSuchBrandFont", 2)):
            d = self.doc(content=b"BT /F1 20 Tf 100 300 Td (Hello) Tj ET")
            d.font(b"F1", base)
            code, text, err = self.cli("fix", d.save(self.dir / "a.pdf"), "-o", self.dir / "o.pdf", "--embed-fonts")
            self.assertEqual((code, err), (want, ""), text)
            self.assertEqual(self.status(self.dir / "o.pdf", "fonts"), "PASS")
        self.assertIn("Fonts replaced by a different typeface", text)

    def test_ghostscript_missing_is_a_clear_error(self):
        p = self.doc().save(self.dir / "a.pdf")
        with mock.patch.object(pf, "tool", lambda name: None):
            code, _, err = self.cli("fix", p, "-o", self.dir / "o.pdf", "--to-cmyk")
        self.assertEqual(code, 1)
        self.assertIn("need Ghostscript", err)


class SecondRenderer(Base):
    def photo(self, icc):
        d = self.doc(154, 216, b"q 300 0 0 300 60 200 cm /I Do Q")
        d.image(b"I", picture(1300, 1300), icc=icc)
        return d.save(self.dir / "p.pdf")

    @needs_two
    def test_good_file_passes(self):
        good = ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes()
        self.assertEqual(pf.verify_render(self.photo(good))[0], "PASS")

    @unittest.skipUnless("macos" in pf.engines() and len(pf.engines()) >= 2, "needs the macOS PDF engine")
    def test_blank_in_macos_is_caught(self):
        status, _, message = pf.verify_render(self.photo(b""))
        self.assertEqual(status, "FAIL")
        self.assertIn("blank in macos", message)

    @needs_two
    def test_blank_image_and_blank_page_are_caught(self):
        real, victim = pf.Renderer.render, pf.engines()[1]

        def broken(whole):
            def render(self, index, engine=None, **kw):
                img = real(self, index, engine=engine, **kw)
                if engine == victim:
                    box = (0, 0, *img.size) if whole else (0, 0, img.width, img.height * 3 // 4)
                    ImageDraw.Draw(img).rectangle(box, fill="white")
                return img
            return render
        path = self.photo(ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes())
        for whole in (True, False):
            with mock.patch.object(pf.Renderer, "render", broken(whole)):
                self.assertEqual(pf.verify_render(path)[0], "FAIL")

    def test_one_renderer_is_a_skip(self):
        self.assertEqual(pf.verify_render(self.doc().save(self.dir / "a.pdf"), ["poppler"])[0], "SKIPPED")


@needs_render
class Preview(Base):
    def test_overlay_position(self):
        d = self.doc(154, 216)
        d.content = fill(b"0 0 0 0 k", d)
        out = self.dir / "o.png"
        code, _, err = self.cli("preview", d.save(self.dir / "a.pdf"), "-o", out, "--size", "A5", "--dpi", 254)
        self.assertEqual((code, err), (0, ""))
        img = Image.open(out)
        self.assertEqual(img.size, (1540 + 24, 2160 + 48))
        self.assertEqual(img.getpixel((12 + 30, 1000)), (255, 0, 200))  # cut line 3 mm in
        self.assertNotEqual(img.getpixel((12 + 10, 1000)), (255, 255, 255))  # bleed is tinted
        self.assertEqual(img.getpixel((12 + 45, 1000)), (255, 255, 255))

    def test_page_out_of_range(self):
        p = self.doc().save(self.dir / "a.pdf")
        self.assertEqual(self.cli("preview", p, "-o", self.dir / "o.png", "--page", 9)[0], 1)


if __name__ == "__main__":
    unittest.main()
