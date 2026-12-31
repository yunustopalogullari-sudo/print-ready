---
name: print-ready
description: Check and fix files before they go to a print shop. Use whenever someone needs a print-ready PDF, says the printer rejected their file, or mentions bleed, crop or trim, safe margin, 300 dpi, image resolution, convert to CMYK, RGB instead of CMYK, fonts not embedded, or ink coverage. Also use before handing over any flyer, menu, poster, business card, brochure, banner, sticker or label for print, including ones you just generated from HTML, an image model or a design tool. German terms - Druckdaten, druckfertig, Beschnitt, Anschnitt, Endformat, Schriften einbetten, Druckerei.
---

# print-ready

Measure the file, fix what is mechanical, look at the result, and tell the user what is left.
Never call a file print-ready because it looks fine on screen.

The tool is `scripts/preflight.py`, next to this file. Below, `$PF` stands for its full path.
It needs Python 3.10+ with `pypdf` and `Pillow` (`pip install pypdf Pillow`). Ghostscript (`gs`) and
poppler (`pdftoppm`) are optional: without them some checks report SKIPPED, and CMYK conversion, font
embedding and previews are not available. Tell the user when a check was skipped.

## 1. Get the print shop's spec first

Find out: finished size after cutting, bleed, colour (CMYK, RGB, a named ICC profile), minimum resolution,
file type, printer's marks or none. Read the shop's data sheet for this exact product or ask the user.
Folded, die-cut and large-format products have their own templates.

Never assume the size. If the rest is unknown, use 3 mm bleed and 300 dpi, and say in your answer that
these are assumptions. The tool lists assumed values in its output.

## 2. Check

```bash
python3 "$PF" check flyer.pdf --size A5 --bleed 3 --min-dpi 300 --color cmyk
```

- `--size` is the finished size: A0-A7, DL (99x210), or WxH in mm such as `85x55`. Do not add the bleed to it.
- `--color cmyk` only if the shop asks for CMYK. The default `any` reports RGB as a warning.
- `--min-dpi 250 --warn-dpi 300` fails below 250 and warns up to 300.
- `--json` gives the same results for further processing.
- Exit code: 0 no FAIL, 2 at least one FAIL, 1 the tool could not run.

Explain every FAIL to the user in one plain sentence, with the measured number.

## 3. Fix what is mechanical

```bash
python3 "$PF" fix flyer.pdf -o flyer-print.pdf --size A5 --add-bleed mirror --to-cmyk --color cmyk
```

The original is never overwritten. Use only the options the check calls for:

| Option | Use it when | Side effect to mention |
|---|---|---|
| `--add-bleed mirror` | background or photo runs to the edge | edge content is mirrored in the strip that gets cut off; the page itself does not change |
| `--add-bleed scale` | mirroring would look wrong (frames, patterns) and nothing important is near the edge | content grows about 4 % on A5; the outermost strip is cut off |
| `--to-cmyk` | the shop wants CMYK | bright colours get duller; add `--icc FILE` if the shop names a profile |
| `--embed-fonts` | fonts are missing and installed here | a missing font may be replaced; the tool fails loudly if so |
| `--resize` | same proportions, wrong size | everything scales, small text too |

If you still have the design source (HTML, SVG, code), fix it there instead: a page of trim plus bleed with
the background drawn into the bleed beats any repair afterwards.

**Not mechanical, so hand it back to the user with the exact numbers:** low-resolution images (say how many
pixels are needed), text in the cut zone, wrong proportions. Do not upscale, stretch or crop silently.

## 4. Check the result and look at it

`fix` runs the check again, prints before and after, and compares the output in a second PDF engine and with
the original. Then draw the preview and open the PNG yourself:

```bash
python3 "$PF" preview flyer-print.pdf -o preview.png --size A5
```

Magenta line = cut. Red tint = bleed, cut away. Dashed line = safe zone. Look for: text or logos outside the
dashed line, white gaps in the bleed, missing images, changed fonts, odd colours. Check every page
(`--page 2`). Text inside images is invisible to the tool, so only this look will find it.

## 5. Report

Tell the user: the spec used and which parts were assumed, the measured values, what was changed and its side
effects, what is still open, which checks were skipped. Recommend a proof print for expensive jobs. This is
not a PDF/X validation and does not replace the shop's own preflight.

## Failure, meaning, fix

| Check says | Meaning | Fix |
|---|---|---|
| no bleed | page ends at the cut; white edge after cutting | `--add-bleed`, or extend the background at the source |
| artwork stops short | page has bleed, but it is empty | extend the background; new page boxes alone do not help |
| lowest N dpi | too few pixels for the printed size | better original, or print the image smaller |
| contains RGB | screen colours | ask the shop, then `--to-cmyk` |
| not embedded | the shop's computer will substitute the font | embed or outline at the source, else `--embed-fonts` |
| fonts replaced by a different typeface | the text now looks different | export again where the font is installed |
| closer than 3 mm / cut off | text may be or will be trimmed | move it in the design |
| black text in four inks | coloured fringes on small text | set it to 0/0/0/100 |
| ink above 300 % | smearing, slow drying | lighten dark areas, or use the shop's profile |
| damaged colour profile | image may be blank in some programs | export again, or `--to-cmyk` |
| second renderer FAIL | one engine draws the page, another leaves parts blank | do not send it; export again |

## Large format

- Banners and posters are seen from a distance: 100-150 dpi at full size is normal, very large ones need less.
  Ask the shop, then pass `--min-dpi 100`.
- Bleed is often larger (10 mm or more), and hems and eyelets need extra margin. Use `--bleed` and `--safe`.
- PDF pages have a classic limit of 5.08 m, so big jobs are often built at 1:10. At 1:10, check with a tenth
  of the size and bleed and ten times the resolution (3000x1000 mm at 100 dpi: `--size 300x100 --bleed 1
  --min-dpi 1000`), and write the scale in the order.

## Two lessons behind the second look

- A PDF rewritten by Ghostscript looked right in poppler while macOS Preview showed every image blank, because
  the ICC profiles were broken. One viewer proves nothing: always confirm in a second, different engine.
- A design app silently dropped a 144-megapixel image on PDF export, and reopening the file in that same app
  looked fine. Check the exported file, never the app's own view of it.
