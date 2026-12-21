from __future__ import annotations

import copy
import csv
import hashlib
import inspect
import io
import json
import os
import re
import subprocess
import sys
import shutil
import tempfile
import threading
from collections import Counter
from datetime import datetime, timedelta
from functools import wraps
from pathlib import Path
from uuid import uuid4

import gradio as gr
from fastapi import APIRouter, Body, Depends, FastAPI
from fastapi.responses import JSONResponse
from gradio.context import Context
from starlette.concurrency import run_in_threadpool

from modules import script_callbacks, shared


TAB_TITLE = "Style Order Manager"
TAB_ID = "style_order_manager"
API_PREFIX = "/style-order-manager/v1"
CSV_FIELDS = ("name", "prompt", "negative_prompt")
BACKUP_FOLDER_NAME = "styles_backups"
PRESET_PATH = Path(__file__).resolve().parents[1] / "presets" / "style-sets.json"
BUNDLE_FORMAT = "Style Order Manager"
SAVE_LOCK = threading.Lock()
# Gradio 3's multiselect uses the displayed string as its submitted value.
_PLAIN_STYLE_CHOICES = gr.__version__.split(".")[0] == "3"


def _style_path() -> Path:
    prompt_styles = getattr(shared, "prompt_styles", None)
    default_path = getattr(prompt_styles, "default_path", None)
    if default_path:
        return Path(default_path)

    configured = getattr(shared, "styles_filename", "styles.csv")
    if isinstance(configured, (list, tuple)):
        configured = configured[0] if configured else "styles.csv"
    path = Path(configured)
    if not path.is_absolute():
        path = Path(getattr(shared, "data_path", Path.cwd())) / path
    return path


def _backup_dir(style_path: Path) -> Path:
    return PRESET_PATH.parent / "backups" if PRESET_PATH else style_path.parent / BACKUP_FOLDER_NAME


def _resolve_backup_dir(style_path: Path, configured: str | None = None) -> Path:
    raw_path = str(configured or "").strip()
    if not raw_path or raw_path == BACKUP_FOLDER_NAME:
        return _backup_dir(style_path)

    path = Path(raw_path).expanduser()
    return path if path.is_absolute() else style_path.parent / path


def _read_styles(style_path: Path) -> list[dict[str, str]]:
    if not style_path.is_file():
        raise FileNotFoundError(f"styles.csv not found: {style_path}")

    return _parse_styles(style_path.read_bytes())


def _parse_styles(content: bytes) -> list[dict[str, str]]:
    with io.StringIO(content.decode("utf-8-sig"), newline="") as file:
        reader = csv.DictReader(file)
        if tuple(reader.fieldnames or ()) != CSV_FIELDS:
            raise ValueError("CSV header must be name,prompt,negative_prompt")

        styles = []
        for row in reader:
            if row.get(None):
                raise ValueError("CSV contains an unexpected extra column")
            values = {field: row.get(field) or "" for field in CSV_FIELDS}
            if not any(value.strip() for value in values.values()):
                continue
            styles.append(values)
        return styles


def _revision(style_path: Path) -> str:
    try:
        return hashlib.sha256(style_path.read_bytes()).hexdigest()
    except FileNotFoundError:
        return "missing"


def _styles_snapshot(style_path: Path) -> dict:
    try:
        content = style_path.read_bytes()
    except FileNotFoundError:
        return {"styles": [], "revision": "missing", "missing_file": True}
    return {"styles": _parse_styles(content), "revision": hashlib.sha256(content).hexdigest()}


class RevisionConflict(ValueError):
    pass


def _check_revision(style_path: Path, expected) -> None:
    if not isinstance(expected, str) or expected != _revision(style_path):
        raise RevisionConflict("styles.csv changed or revision is missing. Reload before saving or restoring.")


def _write_styles(style_path: Path, styles: list[dict[str, str]], expected_revision=None) -> str:
    file_descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{style_path.name}.",
        suffix=".tmp",
        dir=style_path.parent,
    )
    try:
        with os.fdopen(file_descriptor, "w", encoding="utf-8-sig", newline="") as file:
            writer = csv.DictWriter(file, fieldnames=CSV_FIELDS, lineterminator="\n")
            writer.writeheader()
            writer.writerows(styles)
            file.flush()
            os.fsync(file.fileno())
        revision = _revision(Path(temporary_name))
        if expected_revision is not None:
            _check_revision(style_path, expected_revision)
        os.replace(temporary_name, style_path)
        return revision
    finally:
        if os.path.exists(temporary_name):
            os.unlink(temporary_name)


def _style_name_key(name: str) -> str:
    # Preserve whitespace and existing CSV names; casefold is the final identity.
    return name.casefold()


def _next_style_name(base, names) -> str:
    if not isinstance(base, str) or not base.strip() or "\x00" in base:
        raise ValueError("Invalid new style base name")
    if not isinstance(names, list) or any(not isinstance(name, str) for name in names):
        raise ValueError("Style names must be a list of strings")
    existing = {_style_name_key(name) for name in names}
    candidate = base
    suffix = 2
    while _style_name_key(candidate) in existing:
        candidate = f"{base} {suffix}"
        suffix += 1
    return candidate


def _normalise_styles(raw_styles) -> list[dict[str, str]]:
    if not isinstance(raw_styles, list):
        raise ValueError("styles must be a list")

    styles = []
    seen_names = set()
    for index, item in enumerate(raw_styles, start=1):
        if not isinstance(item, dict):
            raise ValueError(f"Style {index} is invalid")

        values = {}
        for field in CSV_FIELDS:
            value = item.get(field, "")
            if value is None:
                value = ""
            if not isinstance(value, str):
                value = str(value)
            if "\x00" in value:
                raise ValueError(f"Style {index} contains an invalid character")
            values[field] = value

        if not values["name"].strip():
            raise ValueError(f"Style {index} has an empty name")
        name_key = _style_name_key(values["name"])
        if name_key in seen_names:
            raise ValueError(f"Duplicate style name: {values['name']}")
        seen_names.add(name_key)
        styles.append(values)
    return styles


def _legacy_catalog_path(path):
    return path.with_name(path.name + ".sets.json")


def _catalog_path(path):
    return PRESET_PATH or _legacy_catalog_path(path)


def _store_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=".style-sets-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(value, stream, ensure_ascii=False, indent=2)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


def _empty_catalog():
    return {"active": "first", "version": None, "sets": {"first": {"name": None}}}


def _recover_catalog(path, catalog_path, catalog):
    if "pending" not in catalog:
        return catalog
    pending = catalog.pop("pending")
    revision = _revision(path)
    if revision == pending["after"]:
        catalog = pending["catalog"]
    elif revision != pending["before"]:
        raise ValueError(f"CSV changed during interrupted set switch. Preserve both files for recovery: {catalog_path}")
    _store_json(catalog_path, catalog)
    return catalog


def _legacy_catalog(path):
    legacy = _legacy_catalog_path(path)
    try:
        catalog = json.loads(legacy.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return _empty_catalog()
    return _recover_catalog(path, legacy, catalog)


def _host_key(path):
    return hashlib.sha256(os.path.normcase(str(path.resolve())).encode()).hexdigest()


def _bundle(catalog, rows):
    return {"format": BUNDLE_FORMAT, "schema": 1, "active": catalog["active"], "sets": {
        key: {"name": item["name"], "styles": rows if key == catalog["active"] else item["styles"]}
        for key, item in catalog["sets"].items()
    }}


def _decode_bundle(bundle):
    if (not isinstance(bundle, dict) or bundle.get("format") != BUNDLE_FORMAT
            or bundle.get("schema") != 1 or not isinstance(bundle.get("sets"), dict)):
        raise ValueError("Invalid Style Order Manager preset file")
    sets = {}
    active = bundle.get("active")
    if not isinstance(active, str) or active not in bundle["sets"]:
        raise ValueError("Invalid active style set")
    for key, item in bundle["sets"].items():
        if not isinstance(key, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", key) or key in ("all", "active"):
            raise ValueError("Invalid style set ID")
        if not isinstance(item, dict) or "name" not in item or not isinstance(item.get("styles"), list):
            raise ValueError("Invalid style set")
        label = item["name"]
        if label is not None and (not isinstance(label, str) or not label.strip() or "\x00" in label):
            raise ValueError("Invalid style set name")
        rows = item["styles"]
        for row in rows:
            # Accept legacy duplicate names so a full backup round-trips every row.
            if (not isinstance(row, dict) or set(row) != set(CSV_FIELDS)
                    or any(not isinstance(value, str) or "\x00" in value for value in row.values())):
                raise ValueError("Invalid style row")
        sets[key] = {"name": label, "styles": rows}
    return {"active": active, "version": None, "sets": sets}, sets[active].pop("styles")


def _set_portable_rows(path, catalog, rows, revision):
    if PRESET_PATH:
        catalog.update(format=BUNDLE_FORMAT, schema=1, host=_host_key(path), csv_revision=revision)
        catalog["sets"][catalog["active"]]["styles"] = rows


def _catalog(path):
    if PRESET_PATH is None:
        return _legacy_catalog(path)
    try:
        catalog = json.loads(PRESET_PATH.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        catalog = _legacy_catalog(path)
        snapshot = _styles_snapshot(path)
        _set_portable_rows(path, catalog, snapshot["styles"], snapshot["revision"])
        _store_json(PRESET_PATH, catalog)
        return catalog

    host = _host_key(path)
    if not isinstance(catalog, dict):
        raise ValueError("Invalid portable style sets")
    pending = catalog.get("pending")
    if catalog.get("host") == host or (pending and pending["catalog"].get("host") == host):
        catalog = _recover_catalog(path, PRESET_PATH, catalog)
    if catalog.get("host") != host:
        # A copied folder brings all sets, including the previously active CSV rows.
        imported, rows = _decode_bundle(catalog)
        snapshot = _styles_snapshot(path)
        if not snapshot.get("missing_file"):
            _create_backup(path, _backup_dir(path), "pre_restore", _legacy_catalog(path))
        _commit_set_change(path, catalog, imported, snapshot, rows, {"backup_enabled": False})
        if shared.prompt_styles is not None:
            shared.prompt_styles.reload()
        return imported
    snapshot = _styles_snapshot(path)
    if catalog.get("csv_revision") != snapshot["revision"]:
        if snapshot.get("missing_file"):
            # Recover the native mirror from the last saved portable data.
            rows = catalog["sets"][catalog["active"]]["styles"]
            _commit_set_change(path, copy.deepcopy(catalog), catalog, snapshot, rows, {"backup_enabled": False})
            if shared.prompt_styles is not None:
                shared.prompt_styles.reload()
        else:
            _set_portable_rows(path, catalog, snapshot["styles"], snapshot["revision"])
            _store_json(PRESET_PATH, catalog)
    return catalog


def _sync_portable_warning(path):
    if PRESET_PATH:
        try:
            _catalog(path)
        except (OSError, ValueError) as error:
            return str(error)
    return None


def _check_catalog(catalog, payload):
    if catalog["version"] != payload.get("sets_revision"):
        raise RevisionConflict("Style sets changed. Reload before continuing.")


def _set_summary(catalog):
    return {
        "active_set": catalog["active"], "sets_revision": catalog["version"],
        "sets": [{"id": key, "name": item["name"]} for key, item in catalog["sets"].items()],
    }


def _commit_set_change(path, original, catalog, snapshot, rows, payload):
    catalog["version"] = uuid4().hex
    catalog_path = _catalog_path(path)
    if rows == snapshot["styles"] and not (PRESET_PATH and snapshot.get("missing_file")):
        _set_portable_rows(path, catalog, rows, snapshot["revision"])
        _check_revision(path, snapshot["revision"])
        _store_json(catalog_path, catalog)
        return snapshot["revision"], None, None

    backup = None
    count = int(payload.get("backup_count", 10))
    if not 1 <= count <= 100:
        raise ValueError("backup_count must be between 1 and 100")
    folder = _resolve_backup_dir(path, payload.get("backup_folder"))
    with tempfile.TemporaryDirectory(dir=path.parent, prefix=".style-sets-") as directory:
        staged = Path(directory) / "styles.csv"
        revision = _write_styles(staged, rows)
        _set_portable_rows(path, catalog, rows, revision)
        if path.is_file() and payload.get("backup_enabled", True):
            backup = _create_backup(path, folder, catalog=original)
        _check_revision(path, snapshot["revision"])
        pending = {"before": snapshot["revision"], "after": revision, "catalog": catalog}
        _store_json(catalog_path, {**original, "pending": pending})
        try:
            _check_revision(path, snapshot["revision"])
            os.replace(staged, path)
        except (OSError, RevisionConflict):
            _store_json(catalog_path, original)
            raise
        catalog_warning = None
        try:
            _store_json(catalog_path, catalog)
        except OSError as error:
            # The durable pending record and installed CSV already identify the committed set.
            catalog_warning = str(error)
    warning = _cleanup_backups_warning(folder, path, count, backup) if backup else None
    return revision, warning, catalog_warning


def _transfer_rows(source, destination, payload):
    indices = payload.get("indices")
    if not isinstance(indices, list) or not indices or any(
        type(i) is not int or not 0 <= i < len(source) for i in indices
    ):
        raise ValueError("Invalid selection")
    decisions = payload.get("names", {})
    if not isinstance(decisions, dict):
        raise ValueError("Invalid names")
    used = {_style_name_key(row["name"]) for row in destination}
    moved = set()
    conflicts = []
    for index in sorted(set(indices)):
        row = source[index]
        name = decisions.get(str(index), row["name"])
        if name is None:
            continue
        if not isinstance(name, str) or not name.strip() or "\x00" in name:
            raise ValueError("Invalid style name")
        key = _style_name_key(name)
        if key in used:
            conflicts.append({"index": index, "name": name, "suggested": _next_style_name(name, list(used))})
            continue
        used.add(key)
        moved.add(index)
        destination.append({**row, "name": name})
    return moved, conflicts


def _change_set(path, payload):
    original = _catalog(path)
    _check_catalog(original, payload)
    catalog = copy.deepcopy(original)
    sets = catalog["sets"]
    active = catalog["active"]
    action = payload.get("action")
    target = payload.get("target")
    if action == "reorder":
        order = payload.get("order")
        if (not isinstance(order, list) or len(order) != len(sets)
                or not all(isinstance(key, str) for key in order) or set(order) != set(sets)):
            raise ValueError("Invalid set order")
        if order != list(sets):
            catalog["sets"] = {key: sets[key] for key in order}
            catalog["version"] = uuid4().hex
            _store_json(_catalog_path(path), catalog)
        return _set_summary(catalog)
    snapshot = _styles_snapshot(path)
    rows = snapshot["styles"]
    if action in ("move", "copy") or "draft" in payload:
        _check_revision(path, payload.get("revision"))
    if "draft" in payload:
        rows = _normalise_styles(payload["draft"])
    new_destination = action in ("move", "copy") and target is None and "name" in payload
    if action in ("create", "rename") or new_destination:
        name = payload.get("name")
        if not isinstance(name, str) or not name.strip() or "\x00" in name:
            raise ValueError("Invalid set name")
        existing_names = {label.casefold() for key, item in sets.items()
                          if action != "rename" or key != active
                          for label in ([item["name"]] if item["name"] else ["Set 1", "セット1"])}
        if name.strip().casefold() in existing_names:
            raise ValueError("Set name already exists")
        if action == "rename":
            sets[active]["name"] = name.strip()
        else:
            target = uuid4().hex
            sets[target] = {"name": name.strip(), "styles": []}
    if action in ("switch", "create", "copy", "move"):
        if not isinstance(target, str) or target not in sets or target == active:
            raise ValueError("Invalid destination set")
        if action in ("switch", "create"):
            sets[active]["styles"] = rows
            rows = sets[target].pop("styles")
            catalog["active"] = target
        else:
            moved, conflicts = _transfer_rows(rows, sets[target]["styles"], payload)
            if conflicts:
                return {"conflicts": conflicts}
            if action == "move":
                rows = [row for i, row in enumerate(rows) if i not in moved]
    elif action != "rename":
        raise ValueError("Invalid set action")
    revision, warning, catalog_warning = _commit_set_change(path, original, catalog, snapshot, rows, payload)
    refresh = action in ("switch", "create") or revision != snapshot["revision"]
    reload_warning = _reload_host_styles() if refresh else None
    return {**_set_summary(catalog), "styles": rows, "revision": revision,
            "refresh": refresh, "restart_required": bool(reload_warning), "cleanup_warning": warning,
            "catalog_warning": catalog_warning, "destination": target, "transferred": len(moved) if action in ("move", "copy") else 0}


def _backup_created(style_path: Path, name: str) -> datetime | None:
    # Exact historical formats only; the prefix alone is not proof of a backup.
    match = re.fullmatch(
        re.escape(style_path.stem) + r"_(\d{8}_\d{6}_(?:\d{3}|\d{6}))(?:_(manual|pre_restore))?\.csv",
        name,
    )
    match = match or re.fullmatch(r"style-sets_(\d{8}_\d{6}_\d{6})(?:_(manual|pre_restore))?\.json", name)
    if match:
        try:
            return datetime.strptime(match[1], "%Y%m%d_%H%M%S_%f")
        except ValueError:
            pass
    return None


def _backup_files(backup_dir: Path, style_path: Path) -> list[Path]:
    if not backup_dir.is_dir():
        return []
    backups = [path for path in backup_dir.iterdir()
               if not path.is_symlink() and path.is_file() and _backup_created(style_path, path.name)]
    return sorted(backups, key=lambda path: (_backup_created(style_path, path.name), path.name), reverse=True)


def _cleanup_backups(backup_dir: Path, style_path: Path, keep_count: int, protected: Path) -> None:
    backups = _backup_files(backup_dir, style_path)
    # A newly created/safety backup must survive even if the clock moved backwards.
    protected = protected.resolve()
    others = [path.resolve() for path in backups if path.resolve() != protected]
    retained = {protected, *others[:keep_count - 1]}
    for path in backups:
        if path.resolve() not in retained:
            path.unlink()
    if not protected.is_file():
        raise OSError("The newly created backup was not retained")



def _cleanup_backups_warning(backup_dir: Path, style_path: Path, keep_count: int, protected: Path) -> str | None:
    # Copy/replacement is already committed. Retention failure cannot undo it.
    try:
        _cleanup_backups(backup_dir, style_path, keep_count, protected)
    except (OSError, ValueError) as error:
        return str(error) or type(error).__name__
    return None

def _create_backup(style_path: Path, backup_dir: Path, kind: str = "", catalog=None) -> Path:
    backup_dir.mkdir(parents=True, exist_ok=True)
    backups = _backup_files(backup_dir, style_path)
    created = datetime.now()
    if backups:
        created = max(created, _backup_created(style_path, backups[0].name) + timedelta(microseconds=1))
    suffix = f"_{kind}" if kind else ""
    full = PRESET_PATH is not None and catalog is not None
    content = json.dumps(_bundle(catalog, _styles_snapshot(style_path)["styles"]),
                         ensure_ascii=False, indent=2).encode("utf-8") if full else None
    stem, extension = ("style-sets", "json") if full else (style_path.stem, "csv")
    while True:
        path = backup_dir / f"{stem}_{created:%Y%m%d_%H%M%S_%f}{suffix}.{extension}"
        try:
            output = path.open("xb")
            break
        except FileExistsError:
            created += timedelta(microseconds=1)
    try:
        with output:
            if content is not None:
                output.write(content)
            else:
                with style_path.open("rb") as source:
                    shutil.copyfileobj(source, output)
            output.flush()
            os.fsync(output.fileno())
    except BaseException:
        path.unlink(missing_ok=True)
        raise
    return path


def _restore_atomic(backup_path: Path, style_path: Path, expected_revision=None) -> tuple[list[dict[str, str]], str]:
    descriptor, temporary_name = tempfile.mkstemp(prefix=f".{style_path.name}.", suffix=".tmp", dir=style_path.parent)
    try:
        with os.fdopen(descriptor, "wb") as output, backup_path.open("rb") as source:
            shutil.copyfileobj(source, output)
            output.flush()
            os.fsync(output.fileno())
        restored = _normalise_styles(_read_styles(Path(temporary_name)))
        revision = _revision(Path(temporary_name))
        if expected_revision is not None:
            _check_revision(style_path, expected_revision)
        os.replace(temporary_name, style_path)
        return restored, revision
    finally:
        if os.path.exists(temporary_name):
            os.unlink(temporary_name)


def _list_backups(backup_dir: Path, style_path: Path) -> list[dict]:
    backups = _backup_files(backup_dir, style_path)
    return [
        {
            "name": path.name,
            "modified": int(_backup_created(style_path, path.name).timestamp() * 1000),
            "size": path.stat().st_size,
        }
        for path in backups
    ]


def _selected_backup_path(backup_dir: Path, style_path: Path, backup_name: str) -> Path:
    name = str(backup_name or "")
    candidate = (backup_dir / name).resolve()
    if (
        not name
        or Path(name).name != name
        or _backup_created(style_path, name) is None
        or (backup_dir / name).is_symlink()
        or candidate.parent != backup_dir.resolve()
        or not candidate.is_file()
    ):
        raise ValueError("Invalid backup file")
    return candidate


def _pick_backup_folder(initial_dir: Path) -> str:
    import tkinter as tk
    from tkinter import filedialog

    root = tk.Tk()
    root.withdraw()
    root.attributes("-topmost", True)
    try:
        return filedialog.askdirectory(
            initialdir=str(initial_dir),
            mustexist=True,
            title="Style Order Manager バックアップ保存先",
        )
    finally:
        root.destroy()


def _error(message: str, status_code: int = 400):
    return JSONResponse({"error": message}, status_code=status_code)


class _GenerationStyles(dict):
    """Keep cross-set lookups available without adding entries to Forge's CSV writers."""

    def __missing__(self, key):
        reference = self.generation_styles[key]
        if isinstance(reference, str):
            # The native pencil replaces or removes this row before its UI refresh.
            row = dict.get(self, reference)
            if row is None or str(row.path) != self.primary_path:
                raise KeyError(key)
            return row
        return reference

    def get(self, key, default=None):
        try:
            return self[key]
        except KeyError:
            return default


def _all_generation_choices(db, catalog, view_set=None, selected=()):
    # The active set already lives in the host. Preserve other configured CSVs too.
    active = catalog["active"]
    entries = []
    primary = str(db.default_path)
    for key, item in catalog["sets"].items():
        if key == active:
            rows = [row for row in db.styles.values() if str(row.path) == primary]
        else:
            rows = [db.no_style._replace(name=row["name"], prompt=row["prompt"], negative_prompt=row["negative_prompt"])
                    for row in item["styles"] if not row["name"].startswith("#")]
        entries.extend((key, item["name"] or "Set 1", row) for row in rows)
    entries.extend((None, Path(row.path or primary).name, row) for row in db.styles.values()
                   if str(row.path) != primary)

    counts = Counter(row.name for _, _, row in entries)
    reserved = set(counts)
    labels = []
    for _, set_name, row in entries:
        label = row.name
        if counts[label] > 1:
            base = f"{label}  [{set_name}]"
            label = base
            number = 2
            while label in reserved:
                label = f"{base} ({number})"
                number += 1
            reserved.add(label)
        labels.append(label)

    choices = []
    virtual = {}
    active_values = {}
    for (key, _, row), label in zip(entries, labels):
        name = row.name
        value = name
        if key is not None:
            value = f"som-set/{key}/{name}"
            while value in reserved or value in virtual:
                value = "/" + value
            virtual[value] = name if key == active else row
            if key == active:
                active_values[name] = value
        if _PLAIN_STYLE_CHOICES and label != value:
            # The native generation and Apply-styles callbacks receive these labels.
            # Keep their lookups virtual so the CSV writer only sees native rows.
            virtual[label] = virtual[value] if key is not None else row
        # Gradio needs selected values in choices to retain chips from other sets.
        if view_set is None or key in (view_set, None) or value in selected or (key == active and name in selected):
            choices.append((label, value))

    lookup = db.styles if isinstance(db.styles, _GenerationStyles) else _GenerationStyles(db.styles)
    lookup.primary_path = primary
    lookup.generation_styles = virtual
    lookup.active_values = active_values
    db.styles = lookup
    return choices


def _generation_refresh(selected, view_request):
    with SAVE_LOCK:
        db = shared.prompt_styles
        if not view_request.endswith("/native"):
            db.reload()
        catalog = _catalog(_style_path())
        view_set = view_request.partition("/")[0]
        if view_set not in catalog["sets"]:
            view_set = catalog["active"] if view_set == "active" else None
        choices = _all_generation_choices(db, catalog, view_set, set(selected or []))
        valid = {value for _, value in choices}
        kept = []
        for value in selected or []:
            if value not in valid:
                value = getattr(db.styles, "active_values", {}).get(value)
            if value in valid:
                kept.append(value)
        update = gr.update(choices=choices)
        if selected:
            update["value"] = kept
        return update, gr.update(choices=list(db.styles))


def _plain_generation_refresh(selected, view_request, previous_keys):
    # Each browser keeps the stable keys for the labels it was actually shown.
    keys = [previous_keys.get(label, label) for label in selected or []]
    update, editor = _generation_refresh(keys, view_request)
    pairs = update["choices"]
    label_to_key = dict(pairs)
    update["choices"] = list(label_to_key)
    if "value" in update:
        key_to_label = {key: label for label, key in pairs}
        update["value"] = [key_to_label[key] for key in update["value"]]
    return update, editor, label_to_key


_generation_dropdowns = {}


def _native_edit_completion(button, tab):
    # Forge registers button.click(write).then(refresh_styles) after building
    # its controls. Extend just that chain, preserving its write and confirmation.
    original_click = button.click

    def register(*args, **kwargs):
        dependency = original_click(*args, **kwargs)
        if getattr(kwargs.get("fn"), "__name__", "") not in {"save_style", "delete_style"}:
            return dependency
        button.click = original_click
        original_then = dependency.then

        def follow(fn=None, *args, **options):
            outputs = options.get("outputs") or []
            if (args or getattr(fn, "__name__", "") != "refresh_styles" or not isinstance(outputs, (list, tuple))
                    or [getattr(c, "elem_id", None) for c in outputs] != [f"{tab}_styles", f"{tab}_styles_edit_select"]):
                return original_then(fn, *args, **options)

            @wraps(fn)
            def editor_choices():
                # Keep the current chips and filtered choices until the normal
                # per-tab refresh can reconcile both in one Gradio update.
                _, editor_update = fn()
                return gr.update(), editor_update

            refreshed = original_then(editor_choices, **options)
            js_arg = "js" if "js" in inspect.signature(refreshed.then).parameters else "_js"
            refreshed.then(fn=None, api_name=False, **{js_arg: '() => { document.dispatchEvent(new Event("som-native-styles-written")); return []; }'})
            return refreshed

        dependency.then = follow
        return dependency

    button.click = register


def _generation_component(component, **kwargs):
    if Context.root_block is None:
        return
    elem_id = getattr(component, "elem_id", None)
    for tab in ("txt2img", "img2img"):
        if elem_id == f"{tab}_styles":
            with SAVE_LOCK:
                try:
                    catalog = _catalog(_style_path())
                except (OSError, ValueError) as error:
                    print(f"Style Order Manager: {error}")
                    return
                choices = _all_generation_choices(shared.prompt_styles, catalog)
            component.choices = [label for label, _ in choices] if _PLAIN_STYLE_CHOICES else choices
            _generation_dropdowns[tab] = component, choices
        elif elem_id == f"{tab}_styles_edit_select" and tab in _generation_dropdowns:
            dropdown, choices = _generation_dropdowns.pop(tab)
            # One change event per tab serializes view changes (including a quick change back).
            request = gr.Textbox(visible=False, interactive=True, elem_id=f"som_{tab}_style_view",
                                 elem_classes=["som-independent-view"])
            inputs, outputs = [dropdown, request], [dropdown, component]
            refresh_choices = _generation_refresh
            if _PLAIN_STYLE_CHOICES:
                keys = gr.State(dict(choices))
                dropdown._som_style_keys = keys._id
                inputs.append(keys)
                outputs.append(keys)
                refresh_choices = _plain_generation_refresh
            refresh = request.change(fn=refresh_choices, inputs=inputs, outputs=outputs,
                                     show_progress=False, api_name=False)
            # Gradio 3 calls this argument _js; Gradio 4 calls it js.
            argument = "js" if "js" in inspect.signature(refresh.then).parameters else "_js"
            notify = f'() => {{ document.dispatchEvent(new Event("som-{tab}-choices-ready")); return []; }}'
            refresh.then(fn=None, **{argument: notify})
        elif elem_id in (f"{tab}_edit_style_save", f"{tab}_edit_style_delete"):
            _native_edit_completion(component, tab)


def _bind_generation_style_paste(demo):
    if demo is None or _PLAIN_STYLE_CHOICES or getattr(demo, "_som_generation_style_paste_bound", False):
        return

    def bind(paste, index):
        @wraps(paste)
        def restore(*args, **kwargs):
            result = paste(*args, **kwargs)
            update = result[index]
            if isinstance(update, dict) and isinstance(update.get("value"), list):
                # Forge extracts CSV names, but the generation dropdown uses set keys.
                with SAVE_LOCK:
                    keys = getattr(shared.prompt_styles.styles, "active_values", {})
                    result[index] = {**update, "value": [keys.get(name, name) for name in update["value"]]}
            return result

        return restore

    for block in demo.fns.values():
        paste = inspect.unwrap(block.fn)
        if not getattr(paste, "__qualname__", "").endswith("connect_paste.<locals>.paste_func"):
            continue
        for index, output in enumerate(block.outputs):
            if getattr(output, "elem_id", None) in {"txt2img_styles", "img2img_styles"}:
                block.fn = bind(block.fn, index)
                break
    demo._som_generation_style_paste_bound = True


def _bind_plain_generation_keys(demo):
    if demo is None or not _PLAIN_STYLE_CHOICES or getattr(demo, "_som_plain_generation_bound", False):
        return

    style_inputs = {
        block_id: keys_id
        for block_id, block in demo.blocks.items()
        if (keys_id := getattr(block, "_som_style_keys", None)) is not None
    }
    callbacks = {"txt2img", "txt2img_upscale", "img2img", "materialize_styles"}
    locations = {}
    for index, (fn, dependency) in enumerate(zip(demo.fns, demo.dependencies)):
        if getattr(inspect.unwrap(fn.fn), "__name__", None) not in callbacks:
            continue
        for position, block_id in enumerate(dependency["inputs"]):
            if block_id in style_inputs:
                locations[index] = position, style_inputs[block_id]
                break
    if not locations:
        return

    preprocess_data = demo.preprocess_data

    def preprocess(fn_index, inputs, state):
        prepared = preprocess_data(fn_index, inputs, state)
        if fn_index in locations:
            position, keys_id = locations[fn_index]
            labels = prepared[position]
            if labels is not None:
                keys = state.get(keys_id, demo.blocks[keys_id].value)
                prepared[position] = [keys.get(label, label) for label in labels]
        return prepared

    # Resolve per-session state before Gradio inserts Request arguments or an
    # extension queues the native call. The frontend receives labels as before.
    demo.preprocess_data = preprocess
    demo._som_plain_generation_bound = True


def _reload_host_styles() -> str | None:
    try:
        if shared.prompt_styles is not None:
            shared.prompt_styles.reload()
            if isinstance(getattr(shared.prompt_styles, "styles", None), _GenerationStyles):
                _all_generation_choices(shared.prompt_styles, _catalog(_style_path()))
    except Exception as error:
        # The file was committed; do not invite a retry with a stale revision.
        return str(error)
    return None


def _host_auth_dependencies(demo: gr.Blocks | None, app: FastAPI) -> list:
    # FastAPI can keep included routers nested instead of flattening app.routes.
    from fastapi import routing

    iter_routes = getattr(routing, "iter_route_contexts", None)
    routes = tuple(iter_routes(app.routes)) if iter_routes is not None else app.routes
    # Reuse the host's complete dependency graph, including nested cookie/Basic guards.
    if demo is not None:
        for path in ("/gradio_api/login_check", "/login_check"):
            for route in routes:
                if getattr(route, "path", None) == path and "GET" in (getattr(route, "methods", None) or ()):
                    endpoint = getattr(route, "endpoint", None)
                    if callable(endpoint):
                        return [*getattr(route, "dependencies", ()), Depends(endpoint)]
        raise RuntimeError("Style Order Manager: host Gradio login_check unavailable; API disabled")

    for route in routes:
        if getattr(route, "path", None) == "/sdapi/v1/options" and "GET" in (getattr(route, "methods", None) or ()):
            dependencies = list(route.dependencies)
            if getattr(getattr(shared, "cmd_opts", None), "api_auth", None) and not dependencies:
                break
            return dependencies
    raise RuntimeError("Style Order Manager: host API authentication contract unavailable; API disabled")


def _apply_bundle(path, original, bundle, backup_dir, expected_revision):
    catalog, rows = _decode_bundle(bundle)
    snapshot = _styles_snapshot(path)
    if snapshot["revision"] != expected_revision:
        raise RevisionConflict("styles.csv changed. Reload before continuing.")
    backup = _create_backup(path, backup_dir, "pre_restore", original) if not snapshot.get("missing_file") else None
    revision, _, warning = _commit_set_change(path, original, catalog, snapshot, rows, {"backup_enabled": False})
    reload_warning = _reload_host_styles()
    return {**_set_summary(catalog), "styles": rows, "revision": revision, "file": path.name,
            "safety_backup_file": backup.name if backup else None, "catalog_warning": warning,
            "restart_required": bool(reload_warning), "reload_warning": reload_warning}


def _open_folder(folder):
    if not folder.is_dir():
        raise FileNotFoundError(f"Folder does not exist: {folder}")
    if os.name == "nt":
        os.startfile(str(folder), "open")
    else:
        command = "open" if sys.platform == "darwin" else "xdg-open"
        subprocess.Popen([command, str(folder)])


def api_style_editor(demo: gr.Blocks | None, app: FastAPI):
    router = APIRouter(prefix=API_PREFIX, dependencies=_host_auth_dependencies(demo, app))
    _bind_generation_style_paste(demo)
    _bind_plain_generation_keys(demo)

    @router.get("/export")
    async def export_presets():
        try:
            with SAVE_LOCK:
                path = _style_path()
                catalog = _catalog(path)
                return _bundle(catalog, _styles_snapshot(path)["styles"])
        except (OSError, ValueError) as error:
            return _error(str(error), 500)

    @router.post("/import")
    async def import_presets(payload: dict = Body(...)):
        path = _style_path()
        try:
            with SAVE_LOCK:
                original = _catalog(path)
                _check_catalog(original, payload)
                _check_revision(path, payload.get("revision"))
                folder = _resolve_backup_dir(path, payload.get("backup_folder"))
                return _apply_bundle(path, original, payload.get("bundle"), folder, payload.get("revision"))
        except RevisionConflict as error:
            return _error(str(error), 409)
        except (TypeError, ValueError) as error:
            return _error(str(error), 400)
        except OSError as error:
            return _error(str(error), 500)

    @router.post("/open-folder")
    async def open_folder(payload: dict = Body(...)):
        try:
            if payload.get("target") == "presets" and PRESET_PATH:
                folder = PRESET_PATH.parent
            elif payload.get("target") == "backups":
                folder = _resolve_backup_dir(_style_path(), payload.get("backup_folder"))
            else:
                raise ValueError("Invalid folder target")
            folder = folder.resolve()
            await run_in_threadpool(_open_folder, folder)
            return {"folder": str(folder)}
        except (OSError, TypeError, ValueError) as error:
            return _error(str(error), 400)

    @router.post("/next-name")
    async def next_name(payload: dict = Body(...)):
        # Read-only allocation against the current draft, under the host auth
        # dependencies of this router. No CSV read/write or host reload.
        try:
            return {"name": _next_style_name(payload.get("base"), payload.get("names"))}
        except ValueError as error:
            return _error(str(error), 400)

    @router.post("/sets")
    async def change_set(payload: dict = Body(...)):
        try:
            with SAVE_LOCK:
                return _change_set(_style_path(), payload)
        except RevisionConflict as error:
            return _error(str(error), 409)
        except (TypeError, ValueError) as error:
            return _error(str(error), 400)
        except OSError as error:
            return _error(str(error), 500)

    @router.get("/styles")
    async def get_styles():
        style_path = _style_path()
        try:
            with SAVE_LOCK:
                sets = _set_summary(_catalog(style_path))
                snapshot = {**_styles_snapshot(style_path), **sets}
        except FileNotFoundError as error:
            return _error(str(error), 404)
        except (OSError, ValueError) as error:
            return _error(str(error), 500)

        return {
            **snapshot,
            "file": style_path.name,
            "backup_folder": BACKUP_FOLDER_NAME,
        }

    @router.post("/reload")
    async def reload_styles():
        style_path = _style_path()
        try:
            with SAVE_LOCK:
                if style_path.is_file() and shared.prompt_styles is not None:
                    shared.prompt_styles.reload()
                sets = _set_summary(_catalog(style_path))
                snapshot = {**_styles_snapshot(style_path), **sets}
        except FileNotFoundError as error:
            return _error(str(error), 404)
        except (OSError, ValueError) as error:
            return _error(str(error), 500)

        return {**snapshot, "file": style_path.name,
                "presets_folder": str(PRESET_PATH.parent) if PRESET_PATH else None}

    @router.post("/select-backup-folder")
    async def select_backup_folder():
        style_path = _style_path()
        initial_dir = _backup_dir(style_path)
        if not initial_dir.is_dir():
            initial_dir = style_path.parent
        try:
            selected = await run_in_threadpool(_pick_backup_folder, initial_dir)
        except (OSError, RuntimeError) as error:
            return _error(f"Could not open the folder picker: {error}", 500)
        except Exception as error:
            return _error(f"Could not open the folder picker: {error}", 500)
        return {"folder": selected or ""}

    @router.post("/backups")
    async def list_backups(payload: dict = Body(...)):
        style_path = _style_path()
        try:
            backup_dir = _resolve_backup_dir(style_path, payload.get("backup_folder")).resolve()
            with SAVE_LOCK:
                backups = _list_backups(backup_dir, style_path)
        except (AttributeError, OSError, TypeError, ValueError) as error:
            return _error(str(error), 400)
        return {"backups": backups, "folder": str(backup_dir)}

    @router.post("/backup")
    async def create_backup(payload: dict = Body(...)):
        style_path = _style_path()
        try:
            backup_dir = _resolve_backup_dir(style_path, payload.get("backup_folder")).resolve()
            backup_count = int(payload.get("backup_count", 10))
            if not 1 <= backup_count <= 100:
                raise ValueError("backup_count must be between 1 and 100")
        except (AttributeError, TypeError, ValueError) as error:
            return _error(str(error), 400)

        if not style_path.is_file():
            return _error(f"styles.csv not found: {style_path}", 404)

        try:
            with SAVE_LOCK:
                backup_path = _create_backup(style_path, backup_dir, "manual", _catalog(style_path))
                cleanup_warning = _cleanup_backups_warning(backup_dir, style_path, backup_count, backup_path)
        except OSError as error:
            return _error(f"Could not back up styles.csv: {error}", 500)

        return {
            "backup_file": backup_path.name,
            "backup_folder": str(backup_dir),
            "cleanup_warning": cleanup_warning,
        }

    @router.post("/restore")
    async def restore_styles(payload: dict = Body(...)):
        style_path = _style_path()
        try:
            backup_dir = _resolve_backup_dir(style_path, payload.get("backup_folder"))
            backup_count = int(payload.get("backup_count", 10))
            if not 1 <= backup_count <= 100:
                raise ValueError("backup_count must be between 1 and 100")
        except (AttributeError, OSError, TypeError, ValueError) as error:
            return _error(str(error), 400)

        safety_backup_name = None
        try:
            with SAVE_LOCK:
                original = _catalog(style_path)
                _check_catalog(original, payload)
                _check_revision(style_path, payload.get("revision"))
                backup_path = _selected_backup_path(backup_dir, style_path, payload.get("backup_name"))
                if backup_path.suffix == ".json":
                    bundle = json.loads(backup_path.read_text(encoding="utf-8-sig"))
                    result = _apply_bundle(style_path, original, bundle, backup_dir, payload.get("revision"))
                    safety = result["safety_backup_file"]
                    cleanup_warning = _cleanup_backups_warning(
                        backup_dir, style_path, backup_count, backup_dir / safety if safety else backup_path
                    )
                    return {**result, "restored_file": backup_path.name, "folder": str(backup_dir),
                            "cleanup_warning": cleanup_warning}
                _normalise_styles(_read_styles(backup_path))
                safety_backup_path = None
                if style_path.is_file():
                    safety_backup_path = _create_backup(style_path, backup_dir, "pre_restore", original)
                    safety_backup_name = safety_backup_path.name
                restored_styles, revision = _restore_atomic(backup_path, style_path, payload.get("revision"))
                catalog_warning = _sync_portable_warning(style_path)
                # Retention runs only after replacement. Failed restores keep the safety copy.
                cleanup_warning = _cleanup_backups_warning(backup_dir, style_path, backup_count, safety_backup_path or backup_path)
                reload_warning = _reload_host_styles()
        except RevisionConflict as error:
            return _error(str(error), 409)
        except (OSError, ValueError) as error:
            return _error(f"Could not restore styles.csv: {error}", 500)

        return {
            "styles": restored_styles,
            "revision": revision,
            "file": style_path.name,
            "restored_file": backup_path.name,
            "safety_backup_file": safety_backup_name,
            "folder": str(backup_dir),
            "catalog_warning": catalog_warning,
            "restart_required": bool(reload_warning),
            "reload_warning": reload_warning,
            "cleanup_warning": cleanup_warning,
        }

    @router.post("/save")
    async def save_styles(payload: dict = Body(...)):
        style_path = _style_path()
        try:
            styles = _normalise_styles(payload.get("styles"))
            backup_enabled = bool(payload.get("backup_enabled", True))
            backup_count = int(payload.get("backup_count", 10))
            backup_dir = _resolve_backup_dir(style_path, payload.get("backup_folder"))
            if not 1 <= backup_count <= 100:
                raise ValueError("backup_count must be between 1 and 100")
        except (AttributeError, TypeError, ValueError) as error:
            return _error(str(error), 400)

        if not style_path.is_file():
            return _error(f"styles.csv not found: {style_path}", 404)

        backup_name = None
        cleanup_warning = None
        try:
            with SAVE_LOCK:
                catalog = _catalog(style_path)
                _check_catalog(catalog, payload)
                _check_revision(style_path, payload.get("revision"))
                if backup_enabled:
                    backup_path = _create_backup(style_path, backup_dir, catalog=catalog)
                    backup_name = backup_path.name

                revision = _write_styles(style_path, styles, payload.get("revision"))
                catalog_warning = _sync_portable_warning(style_path)
                if backup_enabled:
                    cleanup_warning = _cleanup_backups_warning(backup_dir, style_path, backup_count, backup_path)
                reload_warning = _reload_host_styles()
        except RevisionConflict as error:
            return _error(str(error), 409)
        except (OSError, ValueError) as error:
            return _error(f"Could not save styles.csv: {error}", 500)

        return {
            "styles": styles,
            "revision": revision,
            "file": style_path.name,
            "backup_file": backup_name,
            "catalog_warning": catalog_warning,
            "backup_folder": str(backup_dir),
            "restart_required": bool(reload_warning),
            "reload_warning": reload_warning,
            "cleanup_warning": cleanup_warning,
        }

    app.include_router(router)


def on_ui_tabs():
    with gr.Blocks(analytics_enabled=False) as style_editor_ui:
        gr.HTML(
            '<div id="style-order-manager-app" class="style-editor-app" aria-live="polite">'
            '<div class="style-editor-loading">Style Order Manager を読み込んでいます...</div>'
            "</div>",
            elem_id="style_order_manager_mount",
        )
    return [(style_editor_ui, TAB_TITLE, TAB_ID)]


script_callbacks.on_after_component(_generation_component)
script_callbacks.on_app_started(api_style_editor)
script_callbacks.on_ui_tabs(on_ui_tabs)
