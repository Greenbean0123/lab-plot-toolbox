## Lab Plot Toolbox 0.1.11

**Added two new plotting tools: `GC-MS` (Agilent `.D` / `DATA.MS` & CSV chromatograms + mass spectra) and `CSV` (generic multi-column delimited data plotter).**

Stacked XRD patterns with phase identification, **Rietveld** powder structure refinement & QPA, TEM scale bars and size distributions, UV-Vis spectra, Bruker NMR spectra, **GC-MS** chromatograms & mass spectra, and **CSV** general XY plotting — one lightweight desktop window with English / Chinese interface and light / dark themes.

### Downloads

| System | File |
|---|---|
| Windows 10 / 11 (64-bit) | `LabPlotToolbox-0.1.11-Windows-x64.exe` (single file) or `…-Windows-x64.zip` (folder, starts faster) |
| macOS 11+ on Apple silicon (M1–M4) | `LabPlotToolbox-0.1.11-macOS-arm64.dmg` |
| macOS 11+ on Intel | `LabPlotToolbox-0.1.11-macOS-x86_64.dmg` |

Every package is started once on its build machine and passes an automatic self-test of all seven tools.

**macOS:** the app is not notarized by Apple. On first launch, right-click the app → **Open** → **Open**
(or System Settings → Privacy & Security → **Open Anyway**).

**Windows:** SmartScreen may warn about an unknown publisher; choose **More info** → **Run anyway**.

Installed `0.1.10` (and earlier) apps offer this update automatically at startup (or via **Settings → Check for updates**).

### New: GC-MS Chromatograms & Mass Spectra (`Ctrl+6` / `⌘6`)

- **Native Agilent ChemStation `.D` & CSV support**: drag-and-drop or import `.D` folders (`DATA.MS` + TIC CSV with automatic `tic_front.csv`/`tic_back.csv` deduplication), batch directories, standalone `DATA.MS`, or exported TIC / EIC / MS CSV/TXT files (zero `scipy`/`pandas` dependencies)
- **Publication multi-panel grids, stacked & overlay layouts**: automatic panel labels (`a)`, `b)`, `c)`…), column-major pairing for temperature/condition comparisons (`25°C` vs `130°C`), corner condition badges, open L-axes, outward major/minor ticks, and optional hidden Y tick labels
- **One-click peak RT toggle (`Show peak RT` / `Hide peak RT`)**: toggle collision-avoidant peak retention-time labels on or off directly from the preview bar or Data tab, with configurable RT format, relative height threshold, manual formula annotations, and peak area table export
- **EIC extraction & bottom mass spectrum panel**: switch or duplicate any `.D`/`DATA.MS` trace into an extracted ion chromatogram (`m/z ± tol`), and inspect the mass spectrum stick plot at any peak RT by clicking the chromatogram or peak table
- **Processing & export**: SNIP / linear / minimum baseline subtraction, Savitzky-Golay smoothing, normalization, and publication PNG / PDF / SVG + processed CSV + peak-table CSV export

### New: Generic CSV Data Plotter (`Ctrl+7` / `⌘7`)

- **Automatic delimited-table parser**: reads multi-column CSV, TSV, TXT, DAT, and XY files across UTF-8, GB18030, and UTF-16 encodings while skipping instrument preambles and comments
- **Flexible column mapping & styles**: pick X and Y columns per series, add extra Y columns from the same file, choose **Line**, **Scatter**, **Line + markers**, **Stem / stick**, or **Area fill** (globally or per series), and switch between **Overlay**, **Stacked**, and **Grid** layouts
- **Signal processing & axes**: baseline subtraction (SNIP / linear / min), smoothing, normalization (`max = 1`, `100%`, `min-max`, `z-score`, range), linear/log scales, inverted axes, and PNG / PDF / SVG / processed CSV export

### Integration & Quality

- Added monochrome vector sidebar icons for **GC-MS** and **CSV**, expanded `Ctrl+1–7` / `⌘1–7` shortcuts, smart drag-and-drop routing for `.D` folders and `.ms` files, full English/Chinese i18n coverage (1,027 strings), language-switch state preservation, and automated `--self-test` + CI test suites (`test_gcms.py`, `test_csvplot.py`)
