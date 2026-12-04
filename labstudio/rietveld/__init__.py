"""Rietveld powder refinement and crystal visualization."""
from pathlib import Path


PROJECT_SUFFIX = '.rietveld.json'
LEGACY_PROJECT_SUFFIXES = ('.xrefine.json',)
PROJECT_SUFFIXES = (PROJECT_SUFFIX, *LEGACY_PROJECT_SUFFIXES)

__all__ = ('core', 'structure3d', 'PROJECT_SUFFIX', 'LEGACY_PROJECT_SUFFIXES', 'PROJECT_SUFFIXES', 'is_project_file')


def is_project_file(path) -> bool:
    return Path(path).name.lower().endswith(PROJECT_SUFFIXES)
