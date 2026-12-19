"""Extensible game configuration contract, file integrity, and Strategy+Registry parsers."""

from __future__ import annotations

import configparser
import hashlib
import json
import math
import os
import tempfile
from abc import ABC, abstractmethod
from collections.abc import Collection, Mapping
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any

CONFIG_STATUSES = frozenset({"detected", "inferred", "manual", "unknown"})
CONFIG_SOURCES = frozenset({"metadata.json", "environ", "config_file", "tags.json", None})
PRECEDENCE_ORDER = {
    "unknown": 0,
    "inferred": 1,
    "detected": 2,
    "manual": 3,
}
CANONICAL_SETTING_KEYS = (
    "vsync",
    "dlss_mode",
    "fsr_mode",
    "ray_tracing",
    "resolution",
    "refresh_rate_hz",
    "fps_limit",
    "graphics_preset",
    "launch_args",
)
DEFAULT_SNAPSHOT_MAX_BYTES = 65_536
_NON_CONFIG_TAG_KEYS = frozenset({"game", "notes"})
_BOOL_SETTING_KEYS = frozenset({"vsync", "ray_tracing"})
_FPS_LIMIT_SETTING_KEYS = frozenset({"fps_limit", "fps_cap"})
_LOWER_STRING_SETTING_KEYS = frozenset(
    {"dlss_mode", "fsr_mode", "graphics_preset", "resolution"}
)

ScalarValue = bool | int | float | str | None


def validate_relative_file_id(file_id: str) -> str:
    """Validate that file_id is a relative/symbolic name with no user paths or traversal."""
    if not isinstance(file_id, str):
        raise ValueError("file_id must be a string.")
    cleaned = file_id.strip()
    if not cleaned or cleaned.startswith(("/", "\\")) or ":" in cleaned:
        raise ValueError(f"Invalid file_id '{file_id}': expected a relative identifier.")
    if "\\" in cleaned:
        raise ValueError(f"Invalid file_id '{file_id}': use '/' or plain filenames only.")
    parts = PurePosixPath(cleaned).parts
    if not parts or any(part in ("", ".", "..") for part in parts):
        raise ValueError(f"Invalid file_id '{file_id}': path traversal is not allowed.")
    return cleaned


@dataclass(frozen=True)
class SettingValue:
    value: ScalarValue
    status: str
    source: str | None = None

    def __post_init__(self) -> None:
        if self.status not in CONFIG_STATUSES:
            raise ValueError(f"Invalid config setting status: '{self.status}'.")
        if self.source not in CONFIG_SOURCES:
            raise ValueError(f"Invalid config setting source: '{self.source}'.")
        if isinstance(self.value, float) and not math.isfinite(self.value):
            raise ValueError("Config setting float value must be finite.")
        if self.value is not None and not isinstance(self.value, (bool, int, float, str)):
            raise ValueError(
                f"Unsupported config setting value type: {type(self.value).__name__}."
            )
        if self.status == "unknown":
            if self.value is not None:
                raise ValueError("Setting with status 'unknown' must have value None.")
        elif self.value is None:
            raise ValueError(f"Setting with status '{self.status}' must have a non-null value.")

    def to_dict(self) -> dict[str, Any]:
        return {
            "value": self.value,
            "status": self.status,
            "source": self.source,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> SettingValue:
        if not isinstance(raw, Mapping):
            raise ValueError("Expected mapping for SettingValue.")
        return cls(
            value=raw.get("value"),
            status=str(raw.get("status", "")),
            source=raw.get("source"),
        )


@dataclass(frozen=True)
class ResolvedSetting:
    effective: SettingValue
    layers: dict[str, SettingValue] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "effective": self.effective.to_dict(),
            "layers": {
                layer_name: entry.to_dict()
                for layer_name, entry in sorted(self.layers.items())
            },
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> ResolvedSetting:
        if not isinstance(raw, Mapping):
            raise ValueError("Expected mapping for ResolvedSetting.")
        raw_effective = raw.get("effective")
        if not isinstance(raw_effective, Mapping):
            raise ValueError("Missing 'effective' mapping in ResolvedSetting.")
        raw_layers = raw.get("layers") or {}
        if not isinstance(raw_layers, Mapping):
            raise ValueError("Expected 'layers' mapping in ResolvedSetting.")
        return cls(
            effective=SettingValue.from_dict(raw_effective),
            layers={
                str(layer_name): SettingValue.from_dict(entry)
                for layer_name, entry in raw_layers.items()
            },
        )


@dataclass(frozen=True)
class FileHashRecord:
    file_id: str
    sha256_start: str | None = None
    sha256_end: str | None = None
    changed_during_session: bool | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "file_id", validate_relative_file_id(self.file_id))

    def to_dict(self) -> dict[str, Any]:
        return {
            "file_id": self.file_id,
            "sha256_start": self.sha256_start,
            "sha256_end": self.sha256_end,
            "changed_during_session": self.changed_during_session,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> FileHashRecord:
        if not isinstance(raw, Mapping):
            raise ValueError("Expected mapping for FileHashRecord.")
        changed = raw.get("changed_during_session")
        if changed is not None and not isinstance(changed, bool):
            raise ValueError("'changed_during_session' must be a boolean or null.")
        return cls(
            file_id=str(raw.get("file_id", "")),
            sha256_start=raw.get("sha256_start"),
            sha256_end=raw.get("sha256_end"),
            changed_during_session=changed,
        )


@dataclass(frozen=True)
class SessionConfigContext:
    game_id: str
    steam_app_id: str | None = None
    executable_name: str | None = None


@dataclass(frozen=True)
class ParsedGameConfig:
    parser_id: str
    parser_version: str
    settings: dict[str, SettingValue]
    parsed_at_ms: int | None = None


@dataclass(frozen=True)
class NormalizedConfigProfile:
    parser_id: str | None
    parser_version: str | None
    parsed_at_ms: int | None
    settings: dict[str, ResolvedSetting]
    file_hashes: list[FileHashRecord] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {}
        if self.parser_id is not None or self.parser_version is not None:
            payload["parser"] = {
                "parser_id": self.parser_id,
                "parser_version": self.parser_version,
                "parsed_at_ms": self.parsed_at_ms,
            }
        payload["settings"] = {
            key: resolved.to_dict()
            for key, resolved in sorted(self.settings.items())
        }
        if self.file_hashes:
            payload["file_hashes"] = [item.to_dict() for item in self.file_hashes]
        return payload


class GameConfigParser(ABC):
    """Strategy interface for per-game or structured configuration file parsers."""

    parser_id: str
    parser_version: str

    @abstractmethod
    def can_parse(self, context: SessionConfigContext) -> bool:
        """Return True if this parser handles the identified game context."""

    @abstractmethod
    def parse(self, config_inputs: Mapping[str, Path | str]) -> ParsedGameConfig:
        """Parse allowlisted configuration inputs into normalized SettingValue entries."""


class ParserRegistry:
    """Ordered registry matching a game context to the first compatible GameConfigParser."""

    def __init__(self) -> None:
        self._parsers: list[GameConfigParser] = []

    def register(self, parser: GameConfigParser) -> None:
        self._parsers.append(parser)

    def get_parser(self, context: SessionConfigContext) -> GameConfigParser | None:
        for parser in self._parsers:
            if parser.can_parse(context):
                return parser
        return None


def _read_config_text(source: Path | str) -> str:
    if isinstance(source, Path):
        return source.read_text(encoding="utf-8", errors="replace")
    return source


def _parse_bool_scalar(raw: str) -> bool | None:
    cleaned = raw.strip().lower()
    if cleaned in ("1", "true", "yes", "on", "enabled"):
        return True
    if cleaned in ("0", "false", "no", "off", "disabled"):
        return False
    return None


def normalize_setting_value(key: str, value: ScalarValue) -> ScalarValue:
    """Normalize equivalent scalar representations across tags.json and config parsers."""
    if value is None or isinstance(value, bool):
        return value

    key_lower = key.strip().lower()
    if key_lower in _BOOL_SETTING_KEYS:
        if isinstance(value, str):
            parsed = _parse_bool_scalar(value)
            if parsed is not None:
                return parsed
            return value.strip().lower()
        return value

    if key_lower in _FPS_LIMIT_SETTING_KEYS:
        if isinstance(value, str):
            cleaned = value.strip().lower()
            if cleaned in ("none", "off", "unlimited", "uncapped", "0"):
                return 0
            if cleaned.isdigit():
                return int(cleaned)
            return cleaned
        if isinstance(value, int) and value >= 0:
            return value
        return value

    if key_lower == "refresh_rate_hz":
        if isinstance(value, str):
            cleaned = value.strip().lower()
            if cleaned.endswith("hz"):
                cleaned = cleaned[:-2].strip()
            if cleaned.isdigit() and int(cleaned) > 0:
                return int(cleaned)
            return value.strip().lower()
        return value

    if key_lower in _LOWER_STRING_SETTING_KEYS and isinstance(value, str):
        return value.strip().lower()

    if isinstance(value, str):
        return value.strip()
    return value


def _normalized_values_equal(key: str, a: ScalarValue, b: ScalarValue) -> bool:
    norm_a = normalize_setting_value(key, a)
    norm_b = normalize_setting_value(key, b)
    if isinstance(norm_a, bool) or isinstance(norm_b, bool):
        return type(norm_a) is type(norm_b) and norm_a == norm_b
    return norm_a == norm_b


def find_layer_conflicts(
    raw_game_config: Mapping[str, Any] | None,
    *,
    tags: Mapping[str, str] | None = None,
) -> list[dict[str, Any]]:
    """Find normalized value conflicts between manual overrides and detected/inferred layers."""
    if not isinstance(raw_game_config, Mapping):
        return []
    raw_settings = raw_game_config.get("settings")
    if not isinstance(raw_settings, Mapping):
        return []

    conflicts: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for raw_key, raw_entry in sorted(raw_settings.items()):
        key = str(raw_key)
        resolved = ResolvedSetting.from_dict(raw_entry)
        non_manual_layers = [
            (layer_name, entry)
            for layer_name, entry in sorted(resolved.layers.items())
            if layer_name in ("detected", "inferred") and entry.status != "unknown"
        ]
        if not non_manual_layers:
            continue

        manual_values: list[ScalarValue] = []
        manual_entry = resolved.layers.get("manual")
        if manual_entry is not None and manual_entry.status != "unknown":
            manual_values.append(manual_entry.value)
        if tags and key in tags and key not in _NON_CONFIG_TAG_KEYS:
            tag_val = tags[key]
            if tag_val not in manual_values:
                manual_values.append(tag_val)

        for manual_val in manual_values:
            for layer_name, other_entry in non_manual_layers:
                dedup_key = (key, layer_name)
                if dedup_key in seen:
                    continue
                if not _normalized_values_equal(key, manual_val, other_entry.value):
                    seen.add(dedup_key)
                    conflicts.append(
                        {
                            "setting": key,
                            "manual": manual_val,
                            "detected": other_entry.value,
                            "layer": layer_name,
                        }
                    )
    return conflicts


class KeyValueIniConfigParser(GameConfigParser):
    """Concrete Strategy parser for INI graphics files matched by allowlisted game IDs."""

    parser_id = "key_value_ini"
    parser_version = "1.0.0"

    def __init__(
        self,
        *,
        supported_game_ids: Collection[str] = (),
        supported_steam_app_ids: Collection[str] = (),
        supported_executables: Collection[str] = (),
        config_file_id: str = "settings.ini",
    ) -> None:
        self._game_ids = frozenset(item.strip() for item in supported_game_ids if item.strip())
        self._steam_app_ids = frozenset(
            item.strip() for item in supported_steam_app_ids if item.strip()
        )
        self._executables = frozenset(
            item.strip().lower() for item in supported_executables if item.strip()
        )
        self._config_file_id = validate_relative_file_id(config_file_id)

    def can_parse(self, context: SessionConfigContext) -> bool:
        if context.game_id in self._game_ids:
            return True
        if context.steam_app_id and context.steam_app_id in self._steam_app_ids:
            return True
        if context.executable_name:
            exe_lower = context.executable_name.strip().lower()
            exe_stem = exe_lower[:-4] if exe_lower.endswith(".exe") else exe_lower
            if exe_lower in self._executables or exe_stem in self._executables:
                return True
        return False

    def parse(self, config_inputs: Mapping[str, Path | str]) -> ParsedGameConfig:
        if self._config_file_id not in config_inputs:
            return ParsedGameConfig(
                parser_id=self.parser_id,
                parser_version=self.parser_version,
                settings={},
            )

        text = _read_config_text(config_inputs[self._config_file_id])
        cp = configparser.ConfigParser(interpolation=None)
        cp.read_string(text)

        flat: dict[str, str] = {}
        for section in cp.sections():
            for key, value in cp.items(section):
                flat[key.strip().lower()] = value.strip()

        settings: dict[str, SettingValue] = {}

        if "vsync" in flat:
            parsed_bool = _parse_bool_scalar(flat["vsync"])
            if parsed_bool is not None:
                settings["vsync"] = SettingValue(
                    value=parsed_bool, status="detected", source="config_file"
                )

        if "raytracing" in flat or "ray_tracing" in flat:
            raw_rt = flat.get("ray_tracing", flat.get("raytracing", ""))
            parsed_bool = _parse_bool_scalar(raw_rt)
            if parsed_bool is not None:
                settings["ray_tracing"] = SettingValue(
                    value=parsed_bool, status="detected", source="config_file"
                )

        if "dlss" in flat or "dlss_mode" in flat or "dlssmode" in flat:
            raw_dlss = flat.get("dlss_mode", flat.get("dlssmode", flat.get("dlss", "")))
            if raw_dlss:
                settings["dlss_mode"] = SettingValue(
                    value=raw_dlss.lower(), status="detected", source="config_file"
                )

        if "fsr" in flat or "fsr_mode" in flat or "fsrmode" in flat:
            raw_fsr = flat.get("fsr_mode", flat.get("fsrmode", flat.get("fsr", "")))
            if raw_fsr:
                settings["fsr_mode"] = SettingValue(
                    value=raw_fsr.lower(), status="detected", source="config_file"
                )

        if "resolutionwidth" in flat and "resolutionheight" in flat:
            try:
                width = int(flat["resolutionwidth"])
                height = int(flat["resolutionheight"])
                if width > 0 and height > 0:
                    settings["resolution"] = SettingValue(
                        value=f"{width}x{height}", status="detected", source="config_file"
                    )
            except ValueError:
                pass
        elif "resolution" in flat and flat["resolution"]:
            settings["resolution"] = SettingValue(
                value=flat["resolution"].lower(), status="detected", source="config_file"
            )

        if "fpslimit" in flat or "fps_limit" in flat:
            raw_limit = flat.get("fps_limit", flat.get("fpslimit", ""))
            try:
                fps_limit = int(raw_limit)
                if fps_limit >= 0:
                    settings["fps_limit"] = SettingValue(
                        value=fps_limit, status="detected", source="config_file"
                    )
            except ValueError:
                pass

        if "graphicspreset" in flat or "graphics_preset" in flat:
            raw_preset = flat.get("graphics_preset", flat.get("graphicspreset", ""))
            if raw_preset:
                settings["graphics_preset"] = SettingValue(
                    value=raw_preset.lower(), status="detected", source="config_file"
                )

        return ParsedGameConfig(
            parser_id=self.parser_id,
            parser_version=self.parser_version,
            settings=settings,
        )


def default_parser_registry() -> ParserRegistry:
    """Return the default ParserRegistry (empty until game-specific parsers are registered)."""
    return ParserRegistry()


def compute_sha256(path: Path) -> str:
    """Compute hex SHA-256 digest of a file."""
    digest = hashlib.sha256()
    with open(path, "rb") as file:
        while chunk := file.read(65_536):
            digest.update(chunk)
    return digest.hexdigest()


def capture_file_hash(
    file_id: str,
    path: Path,
    *,
    sha256_start: str | None = None,
) -> FileHashRecord:
    """Record initial or end-of-session SHA-256 digest for an allowlisted config file."""
    valid_id = validate_relative_file_id(file_id)
    current_digest = compute_sha256(path)
    if sha256_start is None:
        return FileHashRecord(
            file_id=valid_id,
            sha256_start=current_digest,
            sha256_end=current_digest,
            changed_during_session=False,
        )
    return FileHashRecord(
        file_id=valid_id,
        sha256_start=sha256_start,
        sha256_end=current_digest,
        changed_during_session=(current_digest != sha256_start),
    )


def copy_selective_snapshot(
    file_id: str,
    source_path: Path,
    snapshot_dir: Path,
    *,
    allowed_file_ids: Collection[str],
    max_bytes: int = DEFAULT_SNAPSHOT_MAX_BYTES,
) -> Path:
    """Copy a small, allowlisted config file into snapshot_dir atomically."""
    valid_id = validate_relative_file_id(file_id)
    if valid_id not in allowed_file_ids:
        raise ValueError(f"Config snapshot '{valid_id}' is not in the allowlist.")
    if not source_path.is_file():
        raise FileNotFoundError(f"Config file does not exist: '{source_path}'.")
    size = source_path.stat().st_size
    if size > max_bytes:
        raise ValueError(
            f"Config file '{valid_id}' ({size} bytes) exceeds snapshot limit ({max_bytes} bytes)."
        )

    dest = snapshot_dir / valid_id
    dest.parent.mkdir(parents=True, exist_ok=True)
    raw = source_path.read_bytes()
    tmp_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=dest.parent,
            prefix=f".{dest.name}.",
            suffix=".tmp",
            delete=False,
        ) as tmp_file:
            tmp_path = tmp_file.name
            tmp_file.write(raw)
            tmp_file.flush()
            os.fsync(tmp_file.fileno())
        os.replace(tmp_path, dest)
    except Exception:
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
        raise
    return dest


def _resolve_effective_setting(layers: Mapping[str, SettingValue]) -> SettingValue:
    best: SettingValue | None = None
    best_rank = -1
    for entry in layers.values():
        rank = PRECEDENCE_ORDER[entry.status]
        if rank > best_rank and entry.status != "unknown":
            best = entry
            best_rank = rank
    if best is None:
        return SettingValue(value=None, status="unknown", source=None)
    return best


def resolve_config_profile(
    *,
    tags: Mapping[str, str] | None = None,
    raw_game_config: Mapping[str, Any] | None = None,
    parsed: ParsedGameConfig | None = None,
    file_hashes: Collection[FileHashRecord] | None = None,
    include_canonical_unknowns: bool = False,
) -> NormalizedConfigProfile:
    """Combine existing profile, parsed settings, and manual tags without losing layers."""
    layers_by_key: dict[str, dict[str, SettingValue]] = {}

    parser_id: str | None = None
    parser_version: str | None = None
    parsed_at_ms: int | None = None
    resolved_hashes: list[FileHashRecord] = []

    if isinstance(raw_game_config, Mapping):
        raw_parser = raw_game_config.get("parser")
        if isinstance(raw_parser, Mapping):
            parser_id = raw_parser.get("parser_id")
            parser_version = raw_parser.get("parser_version")
            parsed_at_ms = raw_parser.get("parsed_at_ms")

        raw_settings = raw_game_config.get("settings")
        if isinstance(raw_settings, Mapping):
            for key, raw_entry in raw_settings.items():
                resolved = ResolvedSetting.from_dict(raw_entry)
                layers = dict(resolved.layers)
                if not layers and resolved.effective.status != "unknown":
                    layers[resolved.effective.status] = resolved.effective
                layers_by_key[str(key)] = layers

        raw_hashes = raw_game_config.get("file_hashes") or []
        if isinstance(raw_hashes, list):
            resolved_hashes = [FileHashRecord.from_dict(item) for item in raw_hashes]

    if parsed is not None:
        parser_id = parsed.parser_id
        parser_version = parsed.parser_version
        parsed_at_ms = parsed.parsed_at_ms
        for key, entry in parsed.settings.items():
            layers = layers_by_key.setdefault(key, {})
            if entry.status != "unknown":
                layers[entry.status] = entry

    if tags:
        for key, value in sorted(tags.items()):
            if key in _NON_CONFIG_TAG_KEYS:
                continue
            layers = layers_by_key.setdefault(key, {})
            layers["manual"] = SettingValue(
                value=normalize_setting_value(key, value),
                status="manual",
                source="tags.json",
            )

    if include_canonical_unknowns:
        for key in CANONICAL_SETTING_KEYS:
            layers_by_key.setdefault(key, {})

    if file_hashes is not None:
        resolved_hashes = list(file_hashes)

    settings_out: dict[str, ResolvedSetting] = {}
    for key in sorted(layers_by_key):
        layers = {
            layer_name: entry
            for layer_name, entry in layers_by_key[key].items()
            if entry.status != "unknown"
        }
        effective = _resolve_effective_setting(layers)
        settings_out[key] = ResolvedSetting(effective=effective, layers=layers)

    return NormalizedConfigProfile(
        parser_id=parser_id,
        parser_version=parser_version,
        parsed_at_ms=parsed_at_ms,
        settings=settings_out,
        file_hashes=resolved_hashes,
    )


def load_game_config(config_path: Path) -> dict[str, Any] | None:
    """Load and validate game_config.json if present; return None if absent."""
    if not config_path.is_file():
        return None
    with open(config_path, encoding="utf-8") as file:
        raw = json.load(file)
    if not isinstance(raw, dict):
        raise ValueError(f"Expected JSON object in '{config_path}'.")
    # Validate structure strictly
    resolve_config_profile(raw_game_config=raw)
    return raw


def save_game_config(config_path: Path, profile: NormalizedConfigProfile) -> None:
    """Write game_config.json atomically using tempfile + fsync + os.replace."""
    payload = json.dumps(
        profile.to_dict(), indent=2, ensure_ascii=False, allow_nan=False
    ) + "\n"
    config_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=config_path.parent,
            prefix=f".{config_path.name}.",
            suffix=".tmp",
            delete=False,
        ) as tmp_file:
            tmp_path = tmp_file.name
            tmp_file.write(payload)
            tmp_file.flush()
            os.fsync(tmp_file.fileno())
        os.replace(tmp_path, config_path)
    except Exception:
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
        raise


def extract_grouping_settings(
    raw_game_config: Mapping[str, Any] | None,
    *,
    exclude_keys: Collection[str] = (),
) -> tuple[tuple[str, str], ...]:
    """Return sorted (key, canonical_json_scalar) pairs for non-unknown effective settings."""
    if not isinstance(raw_game_config, Mapping):
        return ()
    raw_settings = raw_game_config.get("settings")
    if not isinstance(raw_settings, Mapping):
        return ()

    excluded = frozenset(exclude_keys)
    pairs: list[tuple[str, str]] = []
    for key in sorted(raw_settings):
        if key in excluded:
            continue
        resolved = ResolvedSetting.from_dict(raw_settings[key])
        if resolved.effective.status == "unknown" or resolved.effective.value is None:
            continue
        normalized_val = normalize_setting_value(str(key), resolved.effective.value)
        encoded = json.dumps(normalized_val, separators=(",", ":"), allow_nan=False)
        pairs.append((str(key), encoded))
    return tuple(pairs)
