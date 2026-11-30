## Lab Plot Toolbox 0.1.8

**Drag-and-drop anywhere, redesigned XRD Layers, faster previews, and native macOS polish.**

TEM scale bars and size distributions, stacked XRD patterns with phase identification, UV-Vis spectra and NMR spectra — one window.

### Downloads

| System | File |
|---|---|
| Windows 10 / 11 (64-bit) | `LabPlotToolbox-0.1.8-Windows-x64.exe` (single file) or `…-Windows-x64.zip` (folder, starts faster) |
| macOS 11+ on Apple silicon (M1–M4) | `LabPlotToolbox-0.1.8-macOS-arm64.dmg` |
| macOS 11+ on Intel | `LabPlotToolbox-0.1.8-macOS-x86_64.dmg` |

Every package was started once on its build machine and passed an automatic self-test of all four tools.

**macOS:** the app is not notarized by Apple. On first launch, right-click the app → **Open** → **Open**
(or System Settings → Privacy & Security → **Open Anyway**).

**Windows:** SmartScreen may warn about an unknown publisher; choose **More info** → **Run anyway**.

Installed 0.1.7 apps offer this version at startup (Settings → Updates).

### Drag & drop and file formats

- Drop files or folders directly into the window on both Windows (native OLE `IDropTarget`) and macOS (native Cocoa + Dock icon / Finder *Open With*), with live hover highlights and cross-tool routing
- XRD now imports standard 2-column patterns (`.csv`, `.txt`, `.dat`, `.xy`, `.asc` without a background column) in addition to 3-column Rietveld CSVs

### Interface & workflow polish

- **XRD Layers**: embedded dashed drop zone when empty, live layer counter with quick *Show all / Hide all / Clear* links, distinct 3-stick badges for reference cards, click-swatch recoloring, context menu, and an inline selected-layer style bar
- **Interactive empty states**: quick-action cards across XRD, TEM, UV-Vis and NMR, hiding inactive toolbars until data is loaded
- **Progressive disclosure & validation**: TEM histogram-overlay and zoomed-inset detail panels expand only when enabled; invalid numeric fields highlight inline without modal interruptions; unselected NMR detail forms disable cleanly
- **Lossless language switching**: switching between English and Chinese preserves open patterns, images, spectra, NMR documents and settings
- **Native dark/light window chrome**: title bars match the active theme on Windows 10/11 and macOS Aqua

### macOS adaptation & performance

- Native macOS menu bar (*Settings…* `⌘,`, safe *Quit* `⌘Q`, *Edit* / *View* / *Window* menus, `⌘R` refresh, `⌘1`–`⌘4` tool switching), two-finger / `Control`-click context menus, smooth trackpad zooming in TEM, `⌘`+scroll scaling in NMR, iCloud Drive dataless placeholder detection without blocking scans, and a double-clickable `启动.command` launcher
- Faster theme/scale switching via 9-slice shape caching, cached XRD sample reads with Figure reuse, asynchronous NMR folder scanning, and cancellable TEM batch exports
