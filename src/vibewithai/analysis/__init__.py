"""Static analysis: local, deterministic, and always run before the AI.

Import from this package rather than its submodules::

    from vibewithai.analysis import analyze_project, register_analyzer
"""

from __future__ import annotations

from vibewithai.analysis.base import (
    Analyzer,
    all_analyzers,
    available_analyzers,
    get_analyzer,
    register_analyzer,
    severity_from,
)
from vibewithai.analysis.builtin import AstAnalyzer, SecretAnalyzer, StructureAnalyzer
from vibewithai.analysis.external import BanditAnalyzer, RadonAnalyzer, RuffAnalyzer
from vibewithai.analysis.pipeline import AnalysisReport, analyze_project, run_analysis

__all__ = [
    "AnalysisReport",
    "Analyzer",
    "AstAnalyzer",
    "BanditAnalyzer",
    "RadonAnalyzer",
    "RuffAnalyzer",
    "SecretAnalyzer",
    "StructureAnalyzer",
    "all_analyzers",
    "analyze_project",
    "available_analyzers",
    "get_analyzer",
    "register_analyzer",
    "run_analysis",
    "severity_from",
]
