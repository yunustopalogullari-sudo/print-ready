# Changelog

The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and versions follow
[Semantic Versioning](https://semver.org/).

## [0.1.0] - 2026-12-31

First version.

### Added

- `check`: page size and bleed, artwork in the bleed, image resolution, colour, black text in four inks, font
  embedding, safe zone for text (best effort), total ink coverage, damaged colour profiles, and document checks such as
  encryption, mixed page sizes and hairlines. PDF, JPG, PNG and TIFF input.
- `fix`: add bleed (mirror or scale), convert to CMYK, embed fonts; writes a new file and compares it with the original
  in a second renderer.
- `preview`: PNG of a page with the cut line, bleed and safe zone drawn on it.
- JSON output for `check` and `fix`, and exit codes 0, 1 and 2.
- Agent skill (`SKILL.md`) and Claude Code plugin manifest.
- Test suite and CI on Linux and macOS.
