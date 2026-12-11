"""Fab and assembly house rules: cited, per tier and IPC class, built from the house's own documents.

    from edaloop.houserules import select
    rules = select("summit/advanced/class2")
    rules.via_geometry(); rules.router_constraints(); rules.cite("drill.mech.min")

No package ships with edaloop; `edaloop rules build <house>` makes one from your copy of the house's document.
See docs/house-rules.md.
"""
from .model import Package, Rules, RulesError, list_packages, load_package, select

__all__ = ["Package", "Rules", "RulesError", "list_packages", "load_package", "select"]
