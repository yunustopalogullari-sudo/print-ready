# print-ready

**Checks PDFs and images before they go to a print shop, fixes what is mechanical and shows you the cut line.**

[![Tests](https://github.com/yunustopalogullari-sudo/print-ready/actions/workflows/test.yml/badge.svg)](https://github.com/yunustopalogullari-sudo/print-ready/actions/workflows/test.yml)
[![Licence: MIT](https://img.shields.io/badge/licence-MIT-blue)](LICENSE)
![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-blue)

![Terminal output: check reports no bleed and a 192 dpi image; after fix the bleed passes and the image still fails](docs/demo.svg)

Real output, trimmed: a test flyer without bleed and with one small image.

![A flyer preview with a magenta cut line, red tinted bleed and a blue dashed safe zone](docs/preview.png)

`preview` of the same flyer after the fix: the magenta line is the cut, the red tint is bleed that gets cut away, and the
blue dashes mark the 3 mm safe zone.

Your print shop rejected the PDF: no bleed, images too low, RGB instead of CMYK, fonts not embedded. `print-ready` tells
you what is wrong, in millimetres and dpi, and repairs what can be repaired.

Flyers, menus, posters and stickers now often come out of AI tools, HTML exports and coding agents. They look right on
screen and fail at the printer. `print-ready` is a skill for AI agents (Claude Code, or any agent that reads `SKILL.md`)
and also a plain command-line tool. It runs on your computer and makes no network calls.

## Example

Real output for a test flyer (A5, made with this repository's test fixtures):

```text
$ preflight.py check flyer.pdf --size A5 --color cmyk

print-ready check: flyer.pdf
  target: 148 x 210 mm, bleed 3 mm, images >= 300 dpi, safe zone 3 mm, colour cmyk
  assumed, not confirmed by a print shop: bleed 3 mm, 300 dpi minimum, safe zone 3 mm

  FAIL    Page size and bleed: 148 x 210 mm, no bleed
          The page ends exactly where the paper is cut, so the smallest cutting error leaves a white
          edge.
          Fix: Extend the background 3 mm past every edge (154 x 216 mm), or use fix --add-bleed
          mirror or scale.

  FAIL    Image resolution: lowest 192 dpi, 1 of 2 images below 300
          These images will look soft or pixelated in print. page 1: 240x240 px at 31.7 x 31.7 mm =
          192 dpi.
          Fix: Get the original file of the image (the worst one needs about 375x375 px at this
          size) or place it smaller. Upscaling adds pixels, not detail.

  FAIL    Colour: images RGB 2; vector/text RGB
          The file contains RGB (screen) colour, but the job asks for CMYK. Bright blues, greens and
          oranges will print duller.
          Fix: Export as CMYK with the shop's ICC profile, or use fix --to-cmyk, and look at the
          colours afterwards.

  FAIL    Fonts: 1 of 2 not embedded: Helvetica
          The print shop's computer will replace these fonts, so text can change shape or move.
          Fix: Export with 'embed all fonts' or convert text to outlines. fix --embed-fonts works
          only if this computer has the font.

  WARN    Safe zone for text (best effort): 1 text run closer than 3 mm
          Measured from the cut edge: page 1 "www.example.org" 1.2 mm from the edge. It may be cut
          off.
          Fix: Move the text inwards in the design. This cannot be fixed mechanically.

  PASS    Total ink coverage: max 297 %, 0.0 % of the area above 300 %
          Ink stays within the limit. The file is not pure CMYK, so this is an estimate using
          Ghostscript's default profile.

  INFO    Document: 1 page, PDF 1.7

  Verdict: FAIL (4 FAIL, 1 WARN, 1 PASS, 1 INFO)
```

```text
$ preflight.py fix flyer.pdf -o flyer-print.pdf --size A5 --add-bleed mirror --to-cmyk --embed-fonts --color cmyk

print-ready fix: flyer.pdf -> flyer-print.pdf
  - 2 pure RGB black colour settings changed to black ink only (K), not four-colour black
  - 1 RGB gradient converted to CMYK and kept as vector
  - font Helvetica was not in the file; NimbusSans-Regular was embedded in its place
  - colours converted to CMYK with the default profile of Ghostscript
  - page 1: 3 mm bleed added by mirroring the edges (300 dpi raster, bleed only); the page itself is
    unchanged and stays vector

  before -> after
  FAIL    -> PASS    Page size and bleed: trim 148 x 210 mm, bleed 3 mm
  FAIL    -> FAIL    Image resolution: lowest 192 dpi, 1 of 6 images below 300
  FAIL    -> PASS    Colour: images CMYK 6; vector/text gray, CMYK
  FAIL    -> PASS    Fonts: 2 used, all embedded
  WARN    -> WARN    Safe zone for text (best effort): 1 text run closer than 3 mm
  PASS    -> PASS    Total ink coverage: max 297 %, 0.0 % of the area above 300 %
  INFO    -> INFO    Document: 1 page, PDF 1.7
  -       -> PASS    Artwork reaches into the bleed: no white gaps at the edges
  -       -> PASS    Second renderer: poppler and macos agree
  -       -> PASS    Compared with the original: nothing disappeared

  Still failing: Image resolution: lowest 192 dpi, 1 of 6 images below 300
    These images will look soft or pixelated in print. page 1: 240x240 px at 31.7 x 31.7 mm = 192
    dpi. Get the original file of the image (the worst one needs about 375x375 px at this size) or
    place it smaller. Upscaling adds pixels, not detail.

  Verdict: FAIL -> FAIL. Now run preview and look at the result.
```

Bleed, colour and fonts are fixed. The small image stays a FAIL, because no tool can add detail that is not in the file.

## What it checks

| Check | How it is measured |
|---|---|
| Page size and bleed | MediaBox, TrimBox and BleedBox of every page against your finished size, 0.5 mm tolerance |
| Artwork reaches into the bleed | low-resolution render: does colour at the cut edge continue outwards, or is the bleed empty? |
| Image resolution | effective dpi of every placed image, from its pixels and its real size on the page, also inside nested groups |
| Colour | RGB, CMYK, gray and spot colours in images, vectors and text |
| Black text in four inks | text set in C+M+Y+K instead of pure black |
| Fonts | every font used on a page is embedded, or listed by name |
| Safe zone for text (best effort) | distance of live text from the cut edge; text that will be cut off |
| Total ink coverage | highest C+M+Y+K sum and the share of the area above the limit (needs Ghostscript) |
| Damaged colour profiles | empty, truncated or mismatched ICC profiles, which can make images vanish in some programs |
| Other | encryption, mixed page sizes, hairlines under 0.25 pt, images above 120 megapixels, pages above 5.08 m, transparency, form fields |

JPG, PNG and TIFF files are checked for proportions, resolution at the printed size, colour mode, ICC profile and
transparency.

## Install

**Claude Code**

```text
/plugin marketplace add yunustopalogullari-sudo/print-ready
/plugin install print-ready@print-ready
```

**Any other agent, or by hand:** copy the folder `skills/print-ready` into your agent's skills folder, for example
`~/.claude/skills/`.

**Without an agent:**

```bash
pip install pypdf Pillow
python3 skills/print-ready/scripts/preflight.py check flyer.pdf --size A5
```

Python 3.10 or newer. Two optional programs add more: **poppler** (`pdftoppm`) for previews and mirrored bleed, and
**Ghostscript** (`gs`) for CMYK conversion, font embedding and ink coverage; Ghostscript can also stand in for poppler.
macOS: `brew install poppler ghostscript`. Debian/Ubuntu: `apt install poppler-utils ghostscript`. Without them the tool
still runs and says which checks it skipped.

## Usage

With an agent, just say what you need: "make this flyer print-ready, A5, the shop wants 3 mm bleed and CMYK".

```bash
# measure
preflight.py check menu.pdf --size A4 --bleed 3 --min-dpi 300 --color cmyk
preflight.py check card.png --size 85x55

# repair; the original file is never overwritten
preflight.py fix menu.pdf -o menu-print.pdf --size A4 --add-bleed mirror
preflight.py fix menu.pdf -o menu-print.pdf --size A4 --add-bleed scale --to-cmyk --icc shop-profile.icc
preflight.py fix photo.jpg -o poster.pdf --size A3 --add-bleed mirror

# look at it: cut line, bleed and safe zone drawn on the page
preflight.py preview menu-print.pdf -o preview.png --size A4 --page 1
```

`--size` is the finished size after cutting: A0 to A7, DL (99x210), Letter, Legal, Tabloid, or width x height in mm.
Either orientation is accepted unless you add `--strict-orientation`. Values you do not give (3 mm bleed, 300 dpi, 3 mm
safe zone) are listed in the output as assumptions. Your print shop's data sheet is the authority, not these defaults.

**Two ways to add bleed.** `mirror` leaves the page exactly as it is and mirrors its edges into the bleed as an image.
`scale` enlarges the content until it covers the bleed: it stays pure vector, but everything near the edge moves outwards
by up to the bleed width.

**Exit codes:** 0 = no FAIL, 2 = at least one FAIL, 1 = usage or file error.

### JSON output

`check --json` prints:

```text
tool, version, schema   "print-ready", "0.1.0", 1 (schema changes only when a field changes meaning or disappears)
file, kind              path; "pdf" or "raster"
verdict                 "PASS", "WARN" or "FAIL"
spec                    size_mm, bleed_mm, min_dpi, warn_dpi, safe_mm, color, max_ink, strict_orientation, assumed[]
pages[]                 PDF: page, media_mm, trim_mm, has_trimbox, bleed_mm{left,bottom,right,top}, rotate
                        image: page, pixels
checks[]                id, title, status, value, message, fix, measured{}
```

`status` is `PASS`, `WARN`, `FAIL`, `INFO` or `SKIPPED`. Checks that do not apply are left out. The ids are:
`encryption`, `size_bleed`, `mixed_sizes`, `cropbox`, `bleed_art`, `image_resolution`, `huge_images`, `icc_profiles`,
`color`, `spot_colors`, `unknown_color`, `black_text`, `fonts`, `text_cut_off`, `safe_zone`, `text_outside`, `ink`,
`document`, `page_limit`, `hairlines`, `transparency`, `annotations`, `parse`.
`fix --json` prints `tool`, `version`, `schema`, `output`, `actions[]`, `before` and `after`; the last two have the
structure above, and `after` can also contain `second_renderer`, `same_as_original` and `font_replaced`.

## Symptoms this addresses

- "Your file has no bleed" / "bleed missing" / "Beschnitt fehlt" / "Anschnitt fehlt"
- white edge or thin white line after cutting ("Blitzer")
- "image resolution too low", "low resolution warning", "Bildauflösung zu gering", pixelated or blurry print
- "file is RGB, please send CMYK", "RGB statt CMYK", colours print dull or different from the screen
- "fonts not embedded", "Schriften nicht eingebettet", wrong font in the printed piece
- "wrong page size", "Falsches Format", "Datenformat stimmt nicht"
- text cut off at the edge, text too close to the trim
- "ink coverage too high", "Farbauftrag zu hoch"
- black text with coloured fringes
- PDF looks fine in one viewer, but images are blank in macOS Preview or at the printer
- making a PDF from HTML, Chrome, an AI image or a design tool print-ready ("druckfertig")

## Limits

**It is not a PDF/X validator** and does not replace the print shop's own preflight or a proof print. It has not been
tested against the systems of any particular print shop.

**Best effort:**

- The safe zone check sees live text only. Text in images or turned into outlines is invisible to it, as are logos.
  Letter heights are estimated. Text hidden behind other objects or by a clipping path is still counted.
- Hairlines: stroked lines only, not thin filled shapes.
- Images inside soft masks, Type 3 fonts, annotations and form fields are not measured. Hidden layers are treated as visible.
- Overprint, trapping, folds, die lines and white ink are not checked.
- Ink coverage is measured on a small render. For files containing RGB it is an estimate with Ghostscript's profile.

**What Ghostscript does.** These are observations from Ghostscript 10.07.1 on macOS; other versions may differ.

- *Black text.* `-sColorConversionStrategy=CMYK` turned RGB black (0,0,0) into four-colour black, 72/68/67/88 %. Gray and
  K-only black stayed black ink only. So `--to-cmyk` first rewrites pure RGB black in text and vectors to gray, which
  prints as black ink only. Dark gray such as #222222 still becomes four-colour, and so does black inside images. Large
  black areas also become K-only and can look less deep. `--keep-rgb-black` turns this off.
- *Why not `-dBlackText`?* It turned red text black as well.
- *Gradients.* Ghostscript replaced an RGB gradient on a full A5 page with a 262x186 pixel bitmap. `--to-cmyk` therefore
  converts linear and radial gradients to CMYK itself and keeps them as vectors. Mesh gradients are left to Ghostscript,
  and the tool says so. Raising `MaxShadingBitmapSize` is no way out: the gradient disappeared completely.
- *Images* keep their pixel count and are stored without loss after conversion, so files can grow a lot.
- *Fonts.* A font that is not installed is replaced by another one, and Ghostscript stores the replacement under the
  original name, so the file claims to be fine. The tool reads Ghostscript's log and reports a FAIL. For the standard fonts
  (Helvetica, Arial, Times, Courier) it embeds a similar free font and only mentions it.
- The result is plain CMYK without an output intent. Soft proofing is up to you.

**Second look after every fix.** One PDF engine can draw a page correctly while another shows blank images. In our tests an
image with an empty ICC profile was fine in poppler and Ghostscript and missing in the macOS engine. `fix` therefore
renders the output in two engines (on macOS poppler and the system engine through `sips`, elsewhere poppler and
Ghostscript) and compares it with the original. This finds blank pages, blank images and vanished areas. It does not find
small differences. `--no-verify` skips it.

**Tested so far:** the test suite on macOS with Python 3.10 and 3.14, pypdf 5.0 to 7.4 and Pillow 10.1 to 13.0, and one
flyer printed from HTML with Chrome. Exports from InDesign, Illustrator, Canva or Word have not been tested.
Expect a few seconds per page for `fix`.

## Contributing

The most useful reports:

- **A file that fooled the check:** passed here and was rejected, or the other way round. Attach the smallest PDF that
  shows it (no private data) and the printer's message.
- **A print shop's specification** the options cannot express, with a link to the public data sheet.

Tests build their own PDFs and need no fixtures: `python3 -m unittest discover -s tests -v`. Please add one for every fix.
More in [CONTRIBUTING.md](CONTRIBUTING.md). Changes are listed in [CHANGELOG.md](CHANGELOG.md); report security problems
as described in [SECURITY.md](SECURITY.md).

## Licence

[MIT](LICENSE) © 2026 Yunus Emre Topaloğulları
