"""Safe Scene Pack v1 import/export primitives (Python standard library only)."""
from __future__ import annotations

import json
import stat
import struct
import zipfile
from pathlib import Path, PurePosixPath
from typing import Any

FORMAT = "inrealm-scene-pack"
VERSION = 1
MANIFEST_NAME = "manifest.json"
MAX_MANIFEST_BYTES = 1 * 1024 * 1024
MAX_FILE_BYTES = 64 * 1024 * 1024
MAX_TOTAL_BYTES = 256 * 1024 * 1024
MAX_FILES = 2000
MAX_COMPRESSION_RATIO = 1000


class ScenePackError(ValueError):
    """Raised when a Scene Pack is invalid or unsafe."""


def _asset_path(value: Any, *, model: bool = False) -> str:
    if not isinstance(value, str) or not value or len(value) > 512:
        raise ScenePackError("asset path must be a non-empty string of at most 512 characters")
    if "\x00" in value or "\\" in value or ":" in value or value.startswith("/"):
        raise ScenePackError(f"unsafe asset path: {value!r}")
    path = PurePosixPath(value)
    if path.is_absolute() or any(part in ("", ".", "..") for part in value.split("/")):
        raise ScenePackError(f"asset path must be normalized and relative: {value!r}")
    if path.as_posix() != value or any(not (c.isascii() and (c.isalnum() or c in "._/-")) for c in value):
        raise ScenePackError(f"asset path is not normalized or contains unsupported characters: {value!r}")
    if model and (not value.startswith("assets/models/") or path.suffix.lower() not in (".gltf", ".glb")):
        raise ScenePackError("model assets must be .gltf or .glb files under assets/models/")
    return value


def _number_array(value: Any, length: int, label: str) -> None:
    if (not isinstance(value, list) or len(value) != length
            or any(isinstance(n, bool) or not isinstance(n, (int, float)) for n in value)):
        raise ScenePackError(f"{label} must contain exactly {length} numbers")


def validate_manifest(manifest: Any) -> set[str]:
    """Validate v1 structure and return all directly referenced asset paths."""
    if not isinstance(manifest, dict):
        raise ScenePackError("manifest root must be an object")
    if set(manifest) != {"format", "formatVersion", "scene", "content"}:
        raise ScenePackError("manifest must contain only format, formatVersion, scene, and content")
    if manifest.get("format") != FORMAT or manifest.get("formatVersion") != VERSION:
        raise ScenePackError("unsupported Scene Pack format or version")

    scene = manifest.get("scene")
    if not isinstance(scene, dict) or not {"id", "title"}.issubset(scene):
        raise ScenePackError("scene must contain id and title")
    if set(scene) - {"id", "title", "description", "createdAt", "updatedAt", "sourceSceneId"}:
        raise ScenePackError("scene contains unsupported fields")
    if not isinstance(scene["id"], str) or not scene["id"] or len(scene["id"]) > 128:
        raise ScenePackError("scene.id must be a non-empty string up to 128 characters")
    if not all(c.isascii() and (c.isalnum() or c in "_-") for c in scene["id"]):
        raise ScenePackError("scene.id may contain only letters, digits, underscore, and hyphen")
    if not isinstance(scene["title"], str) or not scene["title"].strip() or len(scene["title"]) > 160:
        raise ScenePackError("scene.title must be a non-empty string up to 160 characters")
    if "description" in scene and (not isinstance(scene["description"], str) or len(scene["description"]) > 4000):
        raise ScenePackError("scene.description must be a string up to 4000 characters")
    for field in ("createdAt", "updatedAt"):
        if field in scene and not isinstance(scene[field], str):
            raise ScenePackError(f"scene.{field} must be an ISO date-time string")
    if "sourceSceneId" in scene and not isinstance(scene["sourceSceneId"], str):
        raise ScenePackError("scene.sourceSceneId must be a string")

    content = manifest.get("content")
    if not isinstance(content, dict) or set(content) - {"environment", "models", "thumbnail"}:
        raise ScenePackError("content must be an object with supported fields only")
    if "environment" not in content and "models" not in content:
        raise ScenePackError("content must define an environment or models")
    refs: set[str] = set()

    if "environment" in content:
        env = content["environment"]
        if not isinstance(env, dict) or set(env) - {"type", "image", "rotationDegrees", "exposure"}:
            raise ScenePackError("environment contains unsupported fields")
        if env.get("type") != "equirectangular":
            raise ScenePackError("environment.type must be equirectangular")
        image = _asset_path(env.get("image"))
        if not image.startswith("assets/environment/") or Path(image).suffix.lower() not in (".jpg", ".jpeg", ".png", ".webp"):
            raise ScenePackError("environment image must be JPEG, PNG, or WebP under assets/environment/")
        refs.add(image)
        rotation = env.get("rotationDegrees", 0)
        exposure = env.get("exposure", 1)
        if isinstance(rotation, bool) or not isinstance(rotation, (int, float)) or not -360000 <= rotation <= 360000:
            raise ScenePackError("environment.rotationDegrees is out of range")
        if isinstance(exposure, bool) or not isinstance(exposure, (int, float)) or not 0 < exposure <= 64:
            raise ScenePackError("environment.exposure must be greater than 0 and at most 64")

    if "models" in content:
        models = content["models"]
        if not isinstance(models, list) or len(models) > 10000:
            raise ScenePackError("content.models must be an array with at most 10000 entries")
        ids: set[str] = set()
        for model in models:
            if not isinstance(model, dict) or set(model) - {"id", "name", "asset", "position", "rotation", "scale"}:
                raise ScenePackError("model contains unsupported fields")
            if (not isinstance(model.get("id"), str) or not model["id"] or len(model["id"]) > 128
                    or not all(c.isascii() and (c.isalnum() or c in "_-") for c in model["id"])
                    or model["id"] in ids):
                raise ScenePackError("each model must have a unique id using letters, digits, underscore, or hyphen")
            ids.add(model["id"])
            refs.add(_asset_path(model.get("asset"), model=True))
            if "name" in model and (not isinstance(model["name"], str) or len(model["name"]) > 160):
                raise ScenePackError("model.name must be a string up to 160 characters")
            if "position" in model:
                _number_array(model["position"], 3, "model.position")
            if "rotation" in model:
                _number_array(model["rotation"], 4, "model.rotation")
            if "scale" in model:
                _number_array(model["scale"], 3, "model.scale")

    if "thumbnail" in content:
        thumbnail = _asset_path(content["thumbnail"])
        if not thumbnail.startswith("thumbnails/"):
            raise ScenePackError("content.thumbnail must be under thumbnails/")
        refs.add(thumbnail)
    return refs


def _image_dimensions(data: bytes, suffix: str) -> tuple[int, int] | None:
    """Read dimensions for PNG/JPEG/WebP without an imaging dependency."""
    if suffix == ".png" and len(data) >= 24 and data[:8] == b"\x89PNG\r\n\x1a\n":
        return struct.unpack(">II", data[16:24])
    if suffix in (".jpg", ".jpeg") and data[:2] == b"\xff\xd8":
        i = 2
        while i + 9 < len(data):
            if data[i] != 0xFF:
                i += 1
                continue
            marker = data[i + 1]
            i += 2
            if marker in (0xD8, 0xD9) or 0xD0 <= marker <= 0xD7:
                continue
            if i + 2 > len(data):
                break
            size = int.from_bytes(data[i:i + 2], "big")
            if size < 2 or i + size > len(data):
                break
            if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
                return (int.from_bytes(data[i + 5:i + 7], "big"),
                        int.from_bytes(data[i + 3:i + 5], "big"))
            i += size
    # WebP dimension parsing is deliberately deferred; signature is still checked.
    if suffix == ".webp" and len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return None
    return None


def _validate_gltf_document(document: Any, path: str) -> None:
    if not isinstance(document, dict) or not isinstance(document.get("asset"), dict) or document["asset"].get("version") != "2.0":
        raise ScenePackError(f"glTF asset.version must be 2.0: {path}")
    # V1 keeps packs self-contained and prevents the browser from fetching arbitrary URLs.
    for section in ("buffers", "images"):
        for entry in document.get(section, []):
            if isinstance(entry, dict) and "uri" in entry:
                uri = entry["uri"]
                if not isinstance(uri, str) or not uri.startswith("data:"):
                    raise ScenePackError(f"glTF external URI is not allowed in v1; embed resources as data URIs or use GLB: {path}")


def validate_asset_bytes(path: str, data: bytes) -> None:
    suffix = Path(path).suffix.lower()
    if path.startswith("assets/environment/"):
        if suffix == ".png" and not data.startswith(b"\x89PNG\r\n\x1a\n"):
            raise ScenePackError(f"invalid PNG signature: {path}")
        if suffix in (".jpg", ".jpeg") and not data.startswith(b"\xff\xd8"):
            raise ScenePackError(f"invalid JPEG signature: {path}")
        if suffix == ".webp" and not (len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP"):
            raise ScenePackError(f"invalid WebP signature: {path}")
        dims = _image_dimensions(data, suffix)
        if dims and dims[0] != dims[1] * 2:
            raise ScenePackError(f"equirectangular environment image must have 2:1 dimensions: {path}")
    if suffix == ".glb":
        if len(data) < 20 or data[:4] != b"glTF":
            raise ScenePackError(f"invalid GLB header: {path}")
        version, declared_length = struct.unpack("<II", data[4:12])
        if version != 2 or declared_length != len(data):
            raise ScenePackError(f"GLB must be version 2 with a correct declared length: {path}")
        offset = 12
        found_json = False
        found_bin = False
        chunk_index = 0
        while offset < len(data):
            if offset + 8 > len(data):
                raise ScenePackError(f"truncated GLB chunk header: {path}")
            chunk_length, chunk_type = struct.unpack("<II", data[offset:offset + 8])
            offset += 8
            if chunk_length % 4:
                raise ScenePackError(f"GLB chunk length must be 4-byte aligned: {path}")
            if chunk_length > len(data) - offset:
                raise ScenePackError(f"truncated GLB chunk: {path}")
            chunk = data[offset:offset + chunk_length]
            offset += chunk_length
            if chunk_index == 0 and chunk_type != 0x4E4F534A:
                raise ScenePackError(f"GLB JSON chunk must be first: {path}")
            if chunk_type == 0x4E4F534A:
                if found_json:
                    raise ScenePackError(f"GLB must contain exactly one JSON chunk: {path}")
                try:
                    document = json.loads(chunk.decode("utf-8").rstrip(" \t\r\n\x00"))
                except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                    raise ScenePackError(f"invalid GLB JSON chunk: {path}") from exc
                _validate_gltf_document(document, path)
                found_json = True
            elif chunk_type == 0x004E4942:
                if not found_json or found_bin:
                    raise ScenePackError(f"GLB BIN chunk is duplicated or out of order: {path}")
                found_bin = True
            chunk_index += 1
        if not found_json:
            raise ScenePackError(f"GLB is missing its JSON chunk: {path}")
    elif suffix == ".gltf":
        try:
            document = json.loads(data.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ScenePackError(f"invalid glTF JSON: {path}") from exc
        _validate_gltf_document(document, path)


def _manifest_bytes(manifest: dict[str, Any]) -> bytes:
    return (json.dumps(manifest, ensure_ascii=False, indent=2, allow_nan=False) + "\n").encode("utf-8")


def export_pack(manifest: dict[str, Any], asset_root: str | Path, output_path: str | Path) -> Path:
    """Write a self-contained .inrealm ZIP. Only referenced assets are exported."""
    if manifest.get("formatVersion") == 2:
        refs = validate_v2_scene_manifest(manifest)
        manifest_name = V2_MANIFEST_NAME
    else:
        refs = validate_manifest(manifest)
        manifest_name = MANIFEST_NAME
    root = Path(asset_root).resolve()
    output = Path(output_path)
    payloads: dict[str, bytes] = {}
    for name in sorted(refs):
        candidate = (root / Path(*PurePosixPath(name).parts)).resolve()
        if root not in candidate.parents or not candidate.is_file():
            raise ScenePackError(f"referenced asset is missing or escapes asset root: {name}")
        data = candidate.read_bytes()
        if len(data) > MAX_FILE_BYTES:
            raise ScenePackError(f"asset exceeds per-file limit: {name}")
        validate_asset_bytes(name, data)
        payloads[name] = data
    manifest_data = _manifest_bytes(manifest)
    if len(manifest_data) > MAX_MANIFEST_BYTES:
        raise ScenePackError("manifest exceeds size limit")
    total = len(manifest_data) + sum(map(len, payloads.values()))
    if total > MAX_TOTAL_BYTES:
        raise ScenePackError("pack exceeds total uncompressed size limit")
    output.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as archive:
        archive.writestr(manifest_name, manifest_data)
        for name, data in payloads.items():
            archive.writestr(name, data)
    return output


def import_pack(pack_path: str | Path, destination: str | Path) -> dict[str, Any]:
    """Safely validate and extract a pack without using ZipFile.extract()."""
    destination = Path(destination).resolve()
    if destination.exists() and (not destination.is_dir() or any(destination.iterdir())):
        raise ScenePackError("destination must be an empty directory; import never overwrites files")
    destination.mkdir(parents=True, exist_ok=True)

    try:
        archive = zipfile.ZipFile(pack_path, "r")
    except (OSError, zipfile.BadZipFile) as exc:
        raise ScenePackError("input is not a valid ZIP Scene Pack") from exc

    with archive:
        infos = archive.infolist()
        if not infos or len(infos) > MAX_FILES:
            raise ScenePackError("archive file count is invalid or exceeds limit")
        names: set[str] = set()
        directory_names: set[str] = set()
        total = 0
        for info in infos:
            name = info.filename
            if name.endswith("/"):
                directory = _asset_path(name[:-1])
                if directory in directory_names or directory in names:
                    raise ScenePackError(f"duplicate archive entry: {name}")
                directory_names.add(directory)
                continue
            if name in names or name in directory_names:
                raise ScenePackError(f"duplicate archive entry: {name}")
            _asset_path(name)
            names.add(name)
            mode = (info.external_attr >> 16) & 0xFFFF
            if stat.S_ISLNK(mode):
                raise ScenePackError(f"symbolic links are not allowed: {name}")
            if info.file_size > MAX_FILE_BYTES:
                raise ScenePackError(f"archive member exceeds per-file limit: {name}")
            total += info.file_size
            if total > MAX_TOTAL_BYTES:
                raise ScenePackError("archive exceeds total uncompressed size limit")
            if info.compress_size == 0 and info.file_size > 0:
                raise ScenePackError(f"invalid compressed size: {name}")
            if info.compress_size and info.file_size / info.compress_size > MAX_COMPRESSION_RATIO:
                raise ScenePackError(f"compression ratio exceeds limit: {name}")
        manifest_candidates = [name for name in (MANIFEST_NAME, V2_MANIFEST_NAME) if name in names]
        if len(manifest_candidates) != 1:
            raise ScenePackError("archive must contain exactly one manifest.json (v1) or scene.json (v2)")
        manifest_name = manifest_candidates[0]
        if archive.getinfo(manifest_name).file_size > MAX_MANIFEST_BYTES:
            raise ScenePackError("manifest exceeds size limit")
        try:
            manifest = json.loads(archive.read(manifest_name).decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ScenePackError(f"{manifest_name} is not valid UTF-8 JSON") from exc
        if manifest.get("formatVersion") == 2 and manifest_name == V2_MANIFEST_NAME:
            refs = validate_v2_scene_manifest(manifest)
        elif manifest.get("formatVersion") == 1 and manifest_name == MANIFEST_NAME:
            refs = validate_manifest(manifest)
        else:
            raise ScenePackError("manifest filename does not match the declared Scene Pack version")
        if not refs.issubset(names):
            missing = sorted(refs - names)
            raise ScenePackError(f"manifest references missing assets: {', '.join(missing)}")
        allowed_names = refs | {manifest_name}
        unexpected = names - allowed_names
        if unexpected:
            raise ScenePackError(f"archive contains unreferenced files: {', '.join(sorted(unexpected))}")
        for directory in directory_names:
            if not any(name.startswith(directory + "/") for name in allowed_names if name != manifest_name):
                raise ScenePackError(f"archive contains an unused directory: {directory}")
        payloads: dict[str, bytes] = {}
        for name in sorted(refs):
            data = archive.read(name)
            validate_asset_bytes(name, data)
            target = (destination / Path(*PurePosixPath(name).parts)).resolve()
            if destination not in target.parents:
                raise ScenePackError(f"archive path escapes destination: {name}")
            payloads[name] = data
        # Validate the complete archive before writing any files to disk.
        for name, data in payloads.items():
            target = destination / Path(*PurePosixPath(name).parts)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
        (destination / manifest_name).write_bytes(_manifest_bytes(manifest))
    return manifest


def duplicate_manifest(manifest: dict[str, Any], new_scene_id: str, *, title: str | None = None) -> dict[str, Any]:
    """Return Save As metadata without mutating the source manifest."""
    validate_manifest(manifest)
    if not new_scene_id or not all(c.isalnum() or c in "_-" for c in new_scene_id):
        raise ScenePackError("new_scene_id contains unsupported characters")
    duplicate = json.loads(json.dumps(manifest))
    duplicate["scene"]["sourceSceneId"] = manifest["scene"]["id"]
    duplicate["scene"]["id"] = new_scene_id
    if title is not None:
        if not title.strip() or len(title) > 160:
            raise ScenePackError("title must be non-empty and at most 160 characters")
        duplicate["scene"]["title"] = title
    return duplicate

# ==============================================================================
# Scene Pack v2 (InRealm Mode: Terrain Layer + Water Layer + Optional Objects)
# ==============================================================================
V2_MANIFEST_NAME = "scene.json"


def validate_v2_scene_manifest(manifest: Any) -> set[str]:
    """Validate Scene Pack v2 (`scene.json`) for independent Terrain (Sand/Grass/Rock) & Water layers."""
    if not isinstance(manifest, dict):
        raise ScenePackError("scene.json root must be an object")
    if manifest.get("format") != FORMAT or manifest.get("formatVersion") != 2:
        raise ScenePackError("unsupported Scene Pack v2 format or version")

    scene = manifest.get("scene")
    if not isinstance(scene, dict) or not {"id", "title"}.issubset(scene):
        raise ScenePackError("scene must contain id and title")

    refs: set[str] = set()

    terrain = manifest.get("terrain")
    if terrain is not None:
        if not isinstance(terrain, dict) or "heightmap" not in terrain:
            raise ScenePackError("terrain must be an object containing heightmap")
        hm = _asset_path(terrain["heightmap"])
        if not hm.startswith("terrain/") or Path(hm).suffix.lower() not in (".png", ".raw", ".r16"):
            raise ScenePackError("terrain.heightmap must be under terrain/ (.png/.raw/.r16)")
        refs.add(hm)

        if "splatmap" in terrain and terrain["splatmap"]:
            sm = _asset_path(terrain["splatmap"])
            if not sm.startswith("terrain/"):
                raise ScenePackError("terrain.splatmap must be under terrain/")
            refs.add(sm)

        mats = terrain.get("materials") or {}
        if not isinstance(mats, dict):
            raise ScenePackError("terrain.materials must be an object")
        for layer_key in ("sand", "grass", "rock"):
            if layer_key in mats and isinstance(mats[layer_key], dict):
                for tex_key in ("albedo", "normal", "orm"):
                    if tex_key in mats[layer_key] and mats[layer_key][tex_key]:
                        tp = _asset_path(mats[layer_key][tex_key])
                        if not tp.startswith("terrain/materials/"):
                            raise ScenePackError(f"terrain material texture must be under terrain/materials/: {tp}")
                        refs.add(tp)

    water = manifest.get("water")
    if isinstance(water, str) and water:
        wp = _asset_path(water)
        if not wp.startswith("water/") or not wp.endswith(".json"):
            raise ScenePackError("water config must be a .json file under water/")
        refs.add(wp)

    objects = manifest.get("objects")
    if isinstance(objects, dict) and objects.get("optionalGlb"):
        gp = _asset_path(objects["optionalGlb"])
        if not gp.startswith("objects/") or not gp.endswith(".glb"):
            raise ScenePackError("objects.optionalGlb must be a .glb under objects/")
        refs.add(gp)

    return refs
