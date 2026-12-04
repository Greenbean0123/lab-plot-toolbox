## Lab Plot Toolbox 0.1.10

**Minimalist UI & UX refresh across all five tools, plus full rename of the powder refinement workbench to `Rietveld` (with seamless legacy `.xrefine.json` compatibility).**

Stacked XRD patterns with phase identification, **Rietveld** powder structure refinement & QPA, TEM scale bars and size distributions, UV-Vis spectra, and NMR spectra — one lightweight desktop window with English / Chinese interface and light / dark themes.

### Downloads

| System | File |
|---|---|
| Windows 10 / 11 (64-bit) | `LabPlotToolbox-0.1.10-Windows-x64.exe` (single file) or `…-Windows-x64.zip` (folder, starts faster) |
| macOS 11+ on Apple silicon (M1–M4) | `LabPlotToolbox-0.1.10-macOS-arm64.dmg` |
| macOS 11+ on Intel | `LabPlotToolbox-0.1.10-macOS-x86_64.dmg` |

Every package is started once on its build machine and passes an automatic self-test of all five tools.

**macOS:** the app is not notarized by Apple. On first launch, right-click the app → **Open** → **Open**
(or System Settings → Privacy & Security → **Open Anyway**).

**Windows:** SmartScreen may warn about an unknown publisher; choose **More info** → **Run anyway**.

Installed `0.1.9` (and earlier) apps offer this update automatically at startup (or via **Settings → Check for updates**).

### Minimalist UI & UX Refresh

- **Soft-elevated cards & decluttered tables**: subtle ambient elevation on white cards, borderless embedded lists with crisp 1 px heading hairlines, 1 px split dividers, soft gallery shadows behind plot previews, sleek rounded vertical & horizontal scrollbars, and adaptive low-glare curve color chips in dark mode
- **Compact monochrome sidebar**: single-line tool rows (~50 px narrower for wider plots), custom 1.5 px monochrome vector line icons, clean single active pill indicator, plus a bottom utility dock with **Settings**, **one-click light/dark theme toggle**, and a **keyboard shortcuts reference modal (`Ctrl+/` / `⌘/`)**
- **Unified headers & micro-controls**: consistent single rightmost primary action button (automatically disabled when no data is loaded), secondary/overflow actions grouped cleanly into `Project ▾` / `More ▾` / `···` menus, centered floating capsule plot toolbars with quick **Copy**, Apple-style pill **Toggle switches** replacing `Yes/No` dropdowns in TEM, vector undo/redo/copy icons in NMR, and verbose card hints moved into hover `?` tooltips
- **Cross-platform keyboard shortcuts & recent files**: `Ctrl+1–5` / `⌘1–5` quick tool switching across Windows, macOS and Linux, and atomic **Open recent** menus in both **Rietveld** and **NMR**
- **Compact Settings window**: streamlined from 5 tall cards into 3 compact grouped row cards with instant-apply behavior

### Rename: XRefine → Rietveld (with full backward compatibility)

- Renamed package, module, sidebar tool, demo dataset, default project extension (`.rietveld.json`), and exported CSV/CIF/manifest prefix (`rietveld_*`) from `XRefine` to **`Rietveld`**
- **Full legacy compatibility**: seamlessly opens existing `.xrefine.json` project files via dialog or drag-and-drop (including automatic remapping of old bundled `demo-data/xrefine/` paths), migrates saved `tool: "xrefine"` preferences, and accepts the legacy `xrefine` CLI argument
- **Refinement UX & visual polish**: rounded KPI metric tiles (`Rwp`, `Rp`, `Rexp`, `GoF / χ²`) with tabular monospace numerals, semantic **fit quality diagnostic banner** with actionable suggestions (`summarize_fit_quality`), refined 3-panel Rietveld plot framing, and background-stroked 3D crystal atom labels with soft depth attenuation
