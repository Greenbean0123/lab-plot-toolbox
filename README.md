# Lab Plot Toolbox

Lab Plot Toolbox is a Windows and macOS desktop app for TEM scale bars and particle-size distributions, stacked XRD
patterns with phase identification, UV-Vis spectra, Bruker NMR referencing and integration, Rietveld powder refinement,
GC-MS chromatograms and mass spectra, and generic multi-column CSV plotting.
It has an English and Chinese interface and light and dark themes.

Lab Plot Toolbox combines three earlier standalone programs —
[TEM-graph-tool](https://github.com/Greenbean0123/TEM-graph-tool), [xrd-plotter](https://github.com/Greenbean0123/xrd-plotter)
and [uvvis-plotter](https://github.com/Greenbean0123/uvvis-plotter) — into a single app.

## Download

Get the latest version from [Releases](https://github.com/Greenbean0123/lab-plot-toolbox/releases/latest):

| System | File |
|---|---|
| Windows 10 / 11 (64-bit) | `LabPlotToolbox-<version>-Windows-x64.exe` (single file) or `…-Windows-x64.zip` (folder, starts faster) |
| macOS 11+ on Apple silicon (M1–M4) | `LabPlotToolbox-<version>-macOS-arm64.dmg` |
| macOS 11+ on Intel | `LabPlotToolbox-<version>-macOS-x86_64.dmg` |

- **macOS:** the app is not notarized by Apple. On first launch, right-click the app → **Open** → **Open**
  (or System Settings → Privacy & Security → **Open Anyway**).
- **Windows:** SmartScreen may warn about an unknown publisher; choose **More info** → **Run anyway**.
- The `…-XRD-Plotter-update.zip` files are only used by XRD Plotter's built-in updater; you don't need them.

Every package is started once on its build machine and passes a self-test of all five tools (`--self-test`).

## Updates

The app checks for new versions at startup and asks before installing (Settings → Updates). Updates are signed
(Ed25519) and checked by size and SHA-256 before anything is replaced; a failed update rolls back automatically.
Existing XRD Plotter installations on Windows and macOS are offered Lab Plot Toolbox through XRD Plotter's own updater.

## Features

| Tool | What it does |
|---|---|
| **XRD** | Stack sample patterns with reference cards (PDF / CIF / XY / CSV); drag to reorder and toggle layers; label styles, palettes, line widths; export figures and processed data; auto-load a startup folder |
| **XRD phase ID** | Multi-phase matching with (hkl) assignment; Scherrer crystallite size; draw reference cards as nanocrystal-broadened peaks for a chosen size |
| **TEM** | Read and recalibrate the original scale bar automatically; draggable new scale bar; zoomed inset; diameter histogram with Gaussian fit, optionally overlaid on the image; batch export; project files |
| **UV-Vis** | Import multiple spectra; three normalization modes; export figures and data |
| **NMR** | Scan a folder of Bruker experiments (1H, 13C, DEPT, 77Se …); automatic solvent referencing and DEPT phase check; stacked traces with broken axes, colour windows and letter labels; drag labels and traces in the preview; automatic peak picking and integration ranges with multiplicity, relative integrals (nuclei or mmol against an internal standard) and CSV export; overlap warnings; settings saved as JSON |
| **Rietveld** | Refine several CIF phases against a measured powder pattern with staged Rietveld or Le Bail fits, quantify Rietveld phase fractions with uncertainties, inspect a periodic 3D ball-and-stick structure, and export fit data and refined CIFs (`.rietveld.json`, also reads legacy `.xrefine.json`) |
| **GC-MS** | Import Agilent `.D` folders (`DATA.MS` + TIC CSV) or exported CSV chromatograms; stack, overlay, or pair traces in publication multi-panel grids (`a)`, `b)`…); one-click peak RT labels on/off, peak area integration, EIC extraction, bottom mass spectrum stick view, manual annotations, and PNG / PDF / SVG / CSV export |
| **CSV** | Import any multi-column CSV / TSV / TXT file with automatic delimiter, header, and preamble detection; choose X/Y columns per series, line/scatter/stem/area styles, overlay/stack/grid layouts, normalization, SNIP baseline, smoothing, log/inverted axes, and export figures and processed CSV |

`tests/test_equivalence.py` compares the existing plotting tools with the original programs pixel by pixel.
The Rietveld workbench uses the toolbox's existing Gemmi, NumPy, Matplotlib and Pillow dependencies. The bundled PbSO₄ example
includes a measured pattern, a CIF and a GSAS instrument file.

## Run from source

On Windows, double-click **`启动.bat`**; on macOS, double-click **`启动.command`** (if needed, run `chmod +x 启动.command` once). The first run creates `.venv` and installs dependencies automatically. Or manually:

```sh
python -m venv .venv
# Windows:
.venv\Scripts\python -m pip install -r requirements.txt
.venv\Scripts\python main.py          # optionally pass xrd | rietveld | tem | uvvis | nmr | gcms | csvplot
# macOS / Linux:
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python main.py              # optionally pass xrd | rietveld | tem | uvvis | nmr | gcms | csvplot
```

Requires Python 3.9+ with Tkinter. Runtime dependencies are about 150 MB; SciPy is not needed.

## Build

```sh
pip install -r requirements-build.txt
python packaging/build.py            # Windows: single exe; macOS: .app → .zip + .dmg
python packaging/build.py --onedir   # Windows: folder version as a zip
```

Every push to `main` is tested, packaged and self-tested by GitHub Actions on Windows, macOS (Apple silicon) and
macOS (Intel). Pushing a `v*` tag that matches the version in `labstudio/paths.py` publishes a release.

## Tests

```sh
python tests/test_gui.py          # interface actions and exports
python tests/test_phase.py        # phase matching and Scherrer size
python tests/test_rietveld.py     # measured PbSO4 refinement, QPA, CIF and crystal rendering
python tests/test_nmr.py          # NMR reader, referencing and preview interactions
python tests/test_i18n.py         # every interface string has an English translation
python tests/test_updates.py      # signed updates, install and rollback
pip install -r requirements-dev.txt
python tests/test_numerics.py     # compare with SciPy
python tests/test_equivalence.py  # compare with the original programs (needs them in sibling folders)
```

## Language and settings

English by default. The sidebar footer provides a one-click light/dark theme switch, keyboard shortcuts (`Ctrl+/` / `⌘/`), and Settings (`Ctrl+,` / `⌘,`): theme, interface size, language
and updates. Preferences are stored in `%LOCALAPPDATA%\LabPlotStudio` (macOS: `~/Library/Application Support/LabPlotStudio`),
never in the program folder.

Shortcuts: `Ctrl+O` / `⌘O` open · `Ctrl+S` / `⌘S` export · `Ctrl+Shift+C` / `⇧⌘C` copy image · `F5` / `⌘R` refresh preview · `Ctrl+Z` / `⌘Z` undo · `Ctrl+1–7` / `⌘1–7` switch tools · `Ctrl+/` / `⌘/` shortcut reference · in the TEM preview, scroll/trackpad to zoom and secondary-drag to pan · drag files or folders directly into the window (or onto the macOS Dock icon) to load them.

MIT License.
