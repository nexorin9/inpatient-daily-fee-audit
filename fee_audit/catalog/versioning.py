"""核查目录与口径参数的版本化与留痕。

目录与口径是**版本化资产**：每次医保办调整口径都会发新版本（``catalog_version``，
如 2026-12-01）。历史批次结论必须能按**当时的版本**复核，而不是用新口径重算。

落地：
  · 快照目录 ``fee_audit/catalog/versions/<version>.json``，每个版本一份完整目录 + 口径；
  · ``load_version(version)`` 只按指定版本加载：版本号缺失/格式非法/不存在一律报错，
    并列出可用版本，**绝不静默回退到最新版**；
  · ``replay_batch(batch_dir, version=...)``：用该版本口径重跑批次上游取数产物，
    与已落盘 conclusion.json 逐字段比对（键序无关）。
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any

from ..engine.aggregator import aggregate, compare_conclusions
from ..engine.audit import audit_batch
from .schema import Catalog, CatalogError, load_catalog

VERSIONS_DIR = Path(__file__).with_name("versions")
VERSION_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


class VersionError(CatalogError):
    """口径版本缺失、格式非法或不存在。"""


def list_versions(versions_dir: str | Path | None = None) -> list[str]:
    """可用版本列表（升序）。"""
    root = Path(versions_dir) if versions_dir else VERSIONS_DIR
    if not root.exists():
        return []
    return sorted(p.stem for p in root.glob("*.json") if VERSION_RE.match(p.stem))


def validate_version(version: Any) -> str:
    """校验版本号格式：必须形如 2026-12-01。"""
    text = str(version or "").strip()
    if not text:
        raise VersionError("catalog_version 缺失：每个批次、每条结论都必须写入口径版本号")
    if not VERSION_RE.match(text):
        raise VersionError(f"catalog_version 格式非法（应为 YYYY-MM-DD）：{text!r}")
    return text


def snapshot_path(version: str, versions_dir: str | Path | None = None) -> Path:
    ver = validate_version(version)
    root = Path(versions_dir) if versions_dir else VERSIONS_DIR
    return root / f"{ver}.json"


def load_version(version: Any, versions_dir: str | Path | None = None) -> Catalog:
    """按指定版本加载目录快照；不存在时报错并给出可用版本列表，不回退最新版。"""
    ver = validate_version(version)
    path = snapshot_path(ver, versions_dir)
    if not path.exists():
        available = list_versions(versions_dir)
        raise VersionError(
            f"口径版本 {ver} 不存在；可用版本：{'、'.join(available) if available else '（无）'}"
        )
    catalog = load_catalog(path)
    if catalog.catalog_version != ver:
        raise VersionError(
            f"版本快照 {path.name} 内记录的 catalog_version={catalog.catalog_version!r} 与文件名 {ver} 不一致"
        )
    return catalog


def write_snapshot(catalog: Catalog, versions_dir: str | Path | None = None) -> Path:
    """把目录写成版本快照（已存在相同内容则幂等；同版本不同内容拒绝覆盖）。"""
    ver = validate_version(catalog.catalog_version)
    root = Path(versions_dir) if versions_dir else VERSIONS_DIR
    root.mkdir(parents=True, exist_ok=True)
    path = root / f"{ver}.json"
    payload = catalog_to_json(catalog)
    if path.exists():
        existing = json.loads(path.read_text(encoding="utf-8"))
        if existing != payload:
            raise VersionError(f"版本 {ver} 的快照已存在且内容不同：版本号不可复用，请发新版本")
        return path
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return path


def catalog_to_json(catalog: Catalog) -> dict[str, Any]:
    """Catalog → 目录 JSON 结构（用于快照比对）。"""
    return {
        "catalog_version": catalog.catalog_version,
        "title": catalog.title,
        "owner": catalog.owner,
        "caliber": catalog.caliber.to_dict(),
        "severity_thresholds": catalog.severity_thresholds,
        "daily_items": dict(catalog.daily_items),
        "entries": [
            {
                "id": e.id, "kind": e.kind, "source": e.source, "operator": e.operator,
                "basis": e.basis, "severity_weight": e.severity_weight,
                "output_type": e.output_type, "field_map": dict(e.field_map),
            }
            for e in catalog.entries
        ],
    }


def replay_batch(
    batch_dir: str | Path,
    *,
    version: str | None = None,
    versions_dir: str | Path | None = None,
) -> dict[str, Any]:
    """按指定版本口径重跑批次并逐字段比对已落盘结论。

    返回 {batch, version, stored_version, equal, diffs}；版本不存在抛 VersionError。
    """
    root = Path(batch_dir)
    manifest = json.loads((root / "run_manifest.json").read_text(encoding="utf-8"))
    stored_version = manifest.get("catalog_version")
    target = validate_version(version if version is not None else stored_version)
    catalog = load_version(target, versions_dir)

    step1 = json.loads((root / "steps" / "step_1.json").read_text(encoding="utf-8"))
    stays = step1.get("step_1") or []
    stored = json.loads((root / "conclusion.json").read_text(encoding="utf-8"))
    recomputed = aggregate(audit_batch(stays, catalog))

    diffs: list[dict[str, Any]] = []
    for key in sorted(set(stored) | set(recomputed)):
        before, after = stored.get(key), recomputed.get(key)
        if before != after:
            fields = sorted(
                f for f in set((before or {}).keys()) | set((after or {}).keys())
                if (before or {}).get(f) != (after or {}).get(f)
            )
            diffs.append({"key": key, "fields": fields})
    return {
        "batch": manifest.get("batch") or root.name,
        "version": target,
        "stored_version": stored_version,
        "equal": compare_conclusions(stored, recomputed),
        "stored_count": len(stored),
        "recomputed_count": len(recomputed),
        "diffs": diffs,
    }
