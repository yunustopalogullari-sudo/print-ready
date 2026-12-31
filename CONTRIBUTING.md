# Contributing

## Tests

```sh
pip install pypdf Pillow
python3 -m unittest discover -s tests -v
```

The tests build their own PDFs. Some are skipped if Ghostscript or poppler is not installed; install both to run
everything. Add a test with every fix.

## A useful report

- The exact command and the full output.
- What you expected, and why: the printer's message or the shop's data sheet.
- The smallest file that shows the problem, with no private data.
- Operating system and the versions of Python, pypdf, Pillow, Ghostscript and poppler.

## Good first contributions

- A print shop's published specification turned into a documented example command, with a link to the source.
- A file that fooled a check, reduced to a minimal reproducer (ideally built in the test file).
- Support for a new raster format, with tests.
