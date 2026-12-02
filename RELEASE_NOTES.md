## Lab Plot Toolbox 0.1.9

**New fifth tool — XRefine (native multi-phase Rietveld & Le Bail refinement, quantitative phase analysis, and 3D crystal structure viewer) — plus faster previews, 300-DPI clipboard copy, and reliability hardening across all five tools.**

Stacked XRD patterns with phase identification, **XRefine** powder structure refinement & QPA, TEM scale bars and size distributions, UV-Vis spectra, and NMR spectra — one lightweight window (~58 MB, zero external crystallography runtime required).

### Downloads

| System | File |
|---|---|
| Windows 10 / 11 (64-bit) | `LabPlotToolbox-0.1.9-Windows-x64.exe` (single file) or `…-Windows-x64.zip` (folder, starts faster) |
| macOS 11+ on Apple silicon (M1–M4) | `LabPlotToolbox-0.1.9-macOS-arm64.dmg` |
| macOS 11+ on Intel | `LabPlotToolbox-0.1.9-macOS-x86_64.dmg` |

Every package was started once on its build machine and passed an automatic self-test of all five tools.

**macOS:** the app is not notarized by Apple. On first launch, right-click the app → **Open** → **Open**
(or System Settings → Privacy & Security → **Open Anyway**).

**Windows:** SmartScreen may warn about an unknown publisher; choose **More info** → **Run anyway**.

Installed 0.1.8 apps offer this version at startup (Settings → Updates).

### New tool: XRefine (Powder XRD Refinement, QPA & 3D Crystal Viewer)

- **Staged adaptive Rietveld & Le Bail refinement (`S0 → S5`)**: variable-projection Chebyshev (`0–24` order) or Whittaker background + active-set non-negative scale factors, zero/sample displacement, symmetry-constrained unit cells across all seven crystal systems, Thompson–Cox–Hastings Pseudo-Voigt peak profiles with 8-node Finger–Cox–Jephcoat low-angle axial divergence (`SH/L`) and coarse-bin quadrature, March–Dollase preferred orientation, Wyckoff-stabilizer-subspace atomic coordinates, and `Uiso` thermal parameters with physical acceptance gates and cooperative `Stop`
- **Quantitative Phase Analysis (`wt% ± σ`)**: Hill & Howard weight fractions and full coupled Jacobian covariance uncertainties, automatic rank-deficiency detection, and coherent domain size / microstrain estimates
- **Broad crystallography format support**: 2-, 3- and 5-column powder patterns (`.csv`, `.xy`, `.xye`, `.dat`, `.txt`, `.asc`), classic GSAS `.XRA` (`BANK/CONST/STD`) and `.PRM` files, GSAS-II `.instprm` (`PXC`, `Z`, `Azimuth`), multi-block `.cif` files, ionic scattering factors (`Fe3+`, `Ca2+`, `O2-`) with Cromer–Liberman anomalous dispersion, and anisotropic `Uij → Ueq` conversion
- **Interactive 3D crystal structure viewer**: smooth mouse-drag rotation and scroll zoom (fast interactive pass + 2× supersampled still/export rendering), exact direct-lattice `[100] / [010] / [001] / [111]` viewing alignment for triclinic/monoclinic/hexagonal cells, pie-sector rendering for disordered co-occupied sites, `1×1×1` / `2×2×2` supercells, and a symmetry-unique coordination bond-length table
- **One-click XRD → XRefine workflow**: send the selected sample pattern and visible `.cif` cards directly from XRD to XRefine with automatic Cu / Mo / Co Kα₁/Kα₂ doublet preservation, and export publication 3-panel Rietveld figures (`PNG/PDF/SVG/TIFF`), refined `.cif` structures, and reproducible CSV bundles

### Performance, clipboard & reliability improvements across all tools

- **One-shortcut 300-DPI Copy Image (`Ctrl+Shift+C` / `⇧⌘C`)** across XRD, XRefine, TEM, UV-Vis and NMR
- **Faster interactive previews**: lazy `pdfplumber` import for faster cold start, Tk font metric caching, viewport-cropped TEM RGBA preview rendering, min-max envelope decimation for dense XRD / UV-Vis / NMR curves, and cached multi-phase Rietveld Jacobians
- **TEM & data safety**: *Apply Current Style to All* batch synchronization, proper handling of 16-bit / float / `MINISWHITE` / palette TIFF micrographs, lossless multi-round `EN ↔ 中文` language switching across unvisited background tools, and atomic file exports
