#!/usr/bin/env python3
"""Mechanical helpers only; AI editing and visual review are agent responsibilities."""
import argparse
import hashlib
import json
import math
from pathlib import Path
import re
import shutil

import numpy as np
from PIL import Image, ImageCms, ImageFilter, ImageOps


def rounded(value):
    return int(math.floor(value + 0.5))


def write_json(path, obj):
    path.write_text(json.dumps(obj, ensure_ascii=False, indent=2), encoding="utf-8")


def read_json(path):
    return Path(path).read_text(encoding="utf-8")


def digest(path):
    h = hashlib.sha256()
    with Path(path).open("rb") as f:
        for block in iter(lambda: f.read(2**20), b""):
            h.update(block)
    return h.hexdigest()


def valid_id(value):
    if not re.fullmatch(r"[A-Za-z0-9_-]+", value):
        raise ValueError("IDs must contain only letters, digits, _ or -")
    return value


def box_check(box, size):
    if len(box) != 4 or not all(math.isfinite(v) for v in box):
        raise ValueError(f"Invalid box: {box}")
    x0, y0, x1, y1 = box
    if not (0 <= x0 < x1 <= size[0] and 0 <= y0 < y1 <= size[1]):
        raise ValueError(f"Box outside image: {box}")
    return box


def mapped(box, original, target):
    result = [rounded(v * target[i % 2] / original[i % 2]) for i, v in enumerate(box)]
    box_check(result, target)
    return result


def prepare(args):
    if not math.isfinite(args.scale) or args.scale <= 1:
        raise ValueError("--scale must be finite and greater than 1")
    if min(args.rows, args.cols) < 1:
        raise ValueError("Grid dimensions must be positive")
    work = args.work.resolve()
    work.mkdir(parents=True, exist_ok=True)
    if any(work.iterdir()):
        raise FileExistsError("Use an empty work directory; existing runs are preserved")
    with Image.open(args.source) as raw:
        im = ImageOps.exif_transpose(raw)
        has_alpha = "A" in im.getbands() or "transparency" in im.info
        original_icc = im.info.get("icc_profile")
        alpha = im.convert("RGBA").getchannel("A") if has_alpha else None
        rgb = im.convert("RGB")
        if original_icc:
            import io
            rgb = ImageCms.profileToProfile(rgb, ImageCms.ImageCmsProfile(io.BytesIO(original_icc)),
                                           ImageCms.createProfile("sRGB"), outputMode="RGB")
    w, h = rgb.size
    if w < args.cols or h < args.rows:
        raise ValueError("Image dimensions must be at least the grid dimensions")
    context = args.context if args.context is not None else max(1, rounded(min(w / args.cols, h / args.rows) * .1875))
    if context < 1:
        raise ValueError("Context must be at least one source pixel")
    rgb.save(work / "source.png")
    if alpha is not None:
        alpha.save(work / "alpha.png")
    xs = [i * w // args.cols for i in range(args.cols + 1)]
    ys = [i * h // args.rows for i in range(args.rows + 1)]
    jobs = []
    for r in range(args.rows):
        for c in range(args.cols):
            name = f"r{r+1}_c{c+1}"
            core = [xs[c], ys[r], xs[c+1], ys[r+1]]
            crop = [max(0, core[0]-context), max(0, core[1]-context),
                    min(w, core[2]+context), min(h, core[3]+context)]
            rgb.crop(crop).save(work / f"{name}_source.png")
            jobs.append({"id": name, "core": core, "crop": crop,
                         "source": f"{name}_source.png", "ai": f"{name}_ai.png"})
    manifest = {"version": 1, "source": str(args.source.resolve()), "source_sha256": digest(args.source),
                "size": [w, h], "scale_each_axis": args.scale,
                "target_size": [rounded(w*args.scale), rounded(h*args.scale)],
                "rows": args.rows, "cols": args.cols, "context": context,
                "alpha": "alpha.png" if has_alpha else None, "jobs": jobs}
    write_json(work / "manifest.json", manifest)
    print(json.dumps({"manifest": str(work / "manifest.json"), "tiles": len(jobs),
                      "source_size": [w, h], "target_size": manifest["target_size"]}))


def seam_paths(manifest, requested, feather):
    paths = {}
    for name, axis, tiles in (
        ("vertical", 0, manifest["jobs"][:manifest["cols"]]),
        ("horizontal", 1, manifest["jobs"][::manifest["cols"]]),
    ):
        length = manifest["size"][1 - axis]
        points_by_seam = requested.get(name, [None] * (len(tiles) - 1))
        if len(points_by_seam) != len(tiles) - 1:
            raise ValueError(f"{name} requires one entry per internal grid boundary")
        paths[name] = []
        for index, (before, after) in enumerate(zip(tiles, tiles[1:])):
            center = after["core"][axis]
            points = points_by_seam[index]
            if points is None:
                points = [[0, center], [length, center]]
            control = np.asarray(points, dtype="float64")
            if (control.ndim != 2 or control.shape[0] < 2 or control.shape[1] != 2 or
                    not np.all(np.isfinite(control)) or np.any(np.diff(control[:, 0]) <= 0) or
                    control[0, 0] < 0 or control[-1, 0] > length):
                raise ValueError(f"Invalid control points for {name} seam {index + 1}")
            # Keep each transition in the shared crop and prevent neighboring transitions crossing.
            lower = max(after["crop"][axis], (before["core"][axis] + center) / 2)
            upper = min(before["crop"][axis + 2], (after["core"][axis + 2] + center) / 2)
            radius = float(min(feather, control[:, 1].min() - lower, upper - control[:, 1].max()))
            if radius <= 0:
                raise ValueError(f"{name} seam {index + 1} leaves the shared overlap or its grid band")
            paths[name].append({"points": control.tolist(), "radius": radius})
    return paths


def seam_center(seam, along):
    points = np.asarray(seam["points"])
    return np.interp(along, points[:, 0], points[:, 1])


def seam_weight(seam, across, center):
    t = np.clip((across - center + seam["radius"]) / (2 * seam["radius"]), 0, 1)
    return (t * t * (3 - 2 * t)).astype("float32")


def tile_axis_weight(seams, index, across, along):
    weight = 1
    if index > 0:
        seam = seams[index - 1]
        weight = seam_weight(seam, across, seam_center(seam, along))
    if index < len(seams):
        seam = seams[index]
        weight = weight * (1 - seam_weight(seam, across, seam_center(seam, along)))
    return weight


def match_broad_tone(patch, reference, strength):
    radius = max(12, min(reference.size) * .065)
    proxy = patch.resize(reference.size, Image.Resampling.BOX)
    reference_low = np.asarray(reference.filter(ImageFilter.GaussianBlur(radius)), dtype=np.int16)
    proxy_low = np.asarray(proxy.filter(ImageFilter.GaussianBlur(radius)), dtype=np.int16)
    correction = np.clip(reference_low - proxy_low, -9, 9)
    encoded = Image.fromarray((correction + 128).astype("uint8"))
    correction = np.asarray(encoded.resize(patch.size, Image.Resampling.BILINEAR), dtype=np.float32) - 128
    pixels = np.asarray(patch, dtype=np.float32) + correction * strength
    return Image.fromarray(np.rint(np.clip(pixels, 0, 255)).astype("uint8"))


def apply_repairs(stage, path, original_size, exact=False):
    if path is None:
        return []
    path = path.resolve()
    records = []
    for spec in json.loads(read_json(path)):
        name = valid_id(spec["id"])
        box_check(spec["box"], original_size)
        box = mapped(spec["box"], original_size, stage.size)
        protected = [mapped(box_check(b, original_size), original_size, stage.size)
                     for b in spec.get("protected_boxes", [])]
        preserve = [mapped(box_check(b, original_size), original_size, stage.size)
                    for b in spec.get("preserve_boxes", [])]
        if exact and not preserve:
            raise ValueError(f"Specify at least one preserve_boxes sample: {name}")
        if preserve and not exact:
            raise ValueError(f"Use --detail-patches for preserve_boxes: {name}")
        before = [hashlib.sha256(stage.crop(b).tobytes()).hexdigest() for b in protected]
        image_path, mask_path = path.parent / spec["image"], path.parent / spec["mask"]
        with Image.open(image_path) as im, Image.open(mask_path) as mask:
            if im.size != mask.size:
                raise ValueError(f"Repair and mask dimensions differ: {name}")
            if abs((im.width/im.height) / ((box[2]-box[0])/(box[3]-box[1]))-1) > .02:
                raise ValueError(f"Repair aspect ratio mismatch: {name}")
            size = (box[2]-box[0], box[3]-box[1])
            if exact and im.size != size:
                raise ValueError(f"Detail image and mask must already be at final pixel size {size}: {name}")
            patch = im.convert("RGB")
            matte = mask.convert("L")
            if not exact:
                patch = patch.resize(size, Image.Resampling.LANCZOS)
                matte = matte.resize(size, Image.Resampling.LANCZOS)
            samples = []
            for region in preserve:
                if not (box[0] <= region[0] < region[2] <= box[2] and
                        box[1] <= region[1] < region[3] <= box[3]):
                    raise ValueError(f"Preserve box must lie within detail patch: {name}: {region}")
                local = [value - box[i % 2] for i, value in enumerate(region)]
                if matte.crop(local).getextrema() != (255, 255):
                    raise ValueError(f"Preserve box must lie inside the solid white mask: {name}: {region}")
                samples.append({"target_box": region, "aligned_tile_box": local,
                                "aligned_rgb_sha256": hashlib.sha256(patch.crop(local).tobytes()).hexdigest()})
            stage.paste(patch, box[:2], matte)
        after = [hashlib.sha256(stage.crop(b).tobytes()).hexdigest() for b in protected]
        if before != after:
            raise ValueError(f"Repair changed a protected region: {name}")
        records.append({**spec, "image_sha256": digest(image_path), "mask_sha256": digest(mask_path),
                        "protected_before": before, "protected_after": after, "samples": samples})
    return records


def verify_preserved_details(final, specs_path, records, qa_dir, icc):
    for record in records:
        image_path = specs_path.resolve().parent / record["image"]
        with Image.open(image_path) as donor:
            for index, sample in enumerate(record["samples"], 1):
                observed = final.crop(sample["target_box"]).convert("RGB")
                digest_rgb = hashlib.sha256(observed.tobytes()).hexdigest()
                if digest_rgb != sample["aligned_rgb_sha256"]:
                    raise ValueError(f"Saved PNG differs from the aligned tile: {record['id']} sample {index}")
                source = donor.crop(sample["aligned_tile_box"]).convert("RGB")
                if hashlib.sha256(source.tobytes()).hexdigest() != digest_rgb:
                    raise ValueError(f"Aligned source changed during assembly: {record['id']} sample {index}")
                comparison = Image.new("RGB", (2 * observed.width + 8, observed.height), (24, 24, 24))
                comparison.paste(source, (0, 0))
                comparison.paste(observed, (observed.width + 8, 0))
                path = qa_dir / f"{record['id']}_aligned_vs_final_{index}.png"
                comparison.save(path, icc_profile=icc)
                sample.update({"final_rgb_sha256": digest_rgb, "comparison": str(path)})


def register_tile(args):
    try:
        import cv2 as cv
    except ImportError as error:
        raise RuntimeError("register-tile requires OpenCV; you may supply a manually aligned patch instead") from error
    work = args.work.resolve()
    manifest = json.loads(read_json(work / "manifest.json"))
    tile = next((job for job in manifest["jobs"] if job["id"] == args.tile), None)
    if tile is None:
        raise ValueError(f"Unknown tile: {args.tile}")
    if args.output.exists():
        raise FileExistsError(f"Aligned output already exists: {args.output}")
    with Image.open(work / tile["source"]) as source:
        reference = source.convert("L")
    with Image.open(args.input or work / tile["ai"]) as source:
        donor = ImageOps.exif_transpose(source).convert("RGB")
    if abs((donor.width / donor.height) / (reference.width / reference.height) - 1) > .02:
        raise ValueError("Tile aspect ratio differs by more than 2%; inspect or regenerate it before alignment")

    factor = min(2, 1400 / max(reference.size))
    proxy_size = tuple(rounded(edge * factor) for edge in reference.size)
    if min(proxy_size) < 32:
        raise ValueError("Tile is too narrow for this registration helper; align it manually")

    def signal(image):
        arr = np.asarray(image.resize(proxy_size, Image.Resampling.LANCZOS), dtype=np.float32)
        high = arr - cv.GaussianBlur(arr, (0, 0), 7)
        energy = cv.GaussianBlur(high ** 2, (0, 0), 4)
        return np.clip(128 + 42 * high / (np.sqrt(energy) + 8), 0, 255).astype("uint8")

    flow_solver = cv.DISOpticalFlow_create(cv.DISOPTICAL_FLOW_PRESET_MEDIUM)
    flow_solver.setFinestScale(0)
    flow = flow_solver.calc(signal(reference), signal(donor.convert("L")), None)
    flow = cv.GaussianBlur(flow, (0, 0), 1.8)
    box = mapped(tile["crop"], manifest["size"], manifest["target_size"])
    width, height = box[2] - box[0], box[3] - box[1]
    donor_pixels = np.asarray(donor)
    aligned = Image.new("RGB", (width, height))
    # Remap directly from model pixels into the final sampling grid in strips.
    if max(donor.size) >= 32767 or width >= 32767:
        raise ValueError("Tile exceeds OpenCV remap limits; use an externally aligned patch")
    x_proxy = ((np.arange(width, dtype="float32") + .5) * proxy_size[0] / width) - .5
    for y0 in range(0, height, 128):
        y1 = min(y0 + 128, height)
        y_proxy = ((np.arange(y0, y1, dtype="float32") + .5) * proxy_size[1] / height) - .5
        xx, yy = np.meshgrid(x_proxy, y_proxy)
        motion = cv.remap(flow, xx, yy, cv.INTER_LINEAR, borderMode=cv.BORDER_REPLICATE)
        tx = (xx + motion[..., 0] + .5) * donor.width / proxy_size[0] - .5
        ty = (yy + motion[..., 1] + .5) * donor.height / proxy_size[1] - .5
        strip = cv.remap(donor_pixels, tx, ty, cv.INTER_LANCZOS4, borderMode=cv.BORDER_REFLECT_101)
        aligned.paste(Image.fromarray(strip), (0, y0))
    args.output.parent.mkdir(parents=True, exist_ok=True)
    aligned.save(args.output)
    displacement = np.linalg.norm(flow, axis=2) / factor
    print(json.dumps({"tile": tile["id"], "box": tile["crop"], "target_box": box,
                      "model_size": donor.size, "aligned_size": aligned.size,
                      "flow_source_px_p50_p95": np.percentile(displacement, [50, 95]).round(2).tolist(),
                      "method": "Contrast-normalized DIS flow with one Lanczos warp from the selected tile"}))


def assemble(args):
    work = args.work.resolve()
    m = json.loads(read_json(work / "manifest.json"))
    original, target = m["size"], m["target_size"]
    if args.working_max_edge < 16 or not 0 <= args.tone_strength <= 1:
        raise ValueError("Working edge must be >=16 and tone strength in [0,1]")
    if not math.isfinite(args.feather) or args.feather <= 0:
        raise ValueError("Feather radius must be a positive number of source pixels")
    requested = json.loads(read_json(args.seams)) if args.seams else {}
    if not isinstance(requested, dict) or set(requested) - {"vertical", "horizontal"}:
        raise ValueError("Seam configuration allows vertical and horizontal lists")
    paths = seam_paths(m, requested, args.feather)
    factor = min(m["scale_each_axis"], args.working_max_edge / max(original))
    size = [rounded(v*factor) for v in original]
    for j in m["jobs"]:
        mapped(j["core"], original, size)
        ai_path = work / j["ai"]
        if not ai_path.is_file():
            raise FileNotFoundError(f"Missing AI result: {ai_path}")
        with Image.open(ai_path) as im:
            crop = j["crop"]
            if abs((im.width/im.height)/((crop[2]-crop[0])/(crop[3]-crop[1]))-1) > .02:
                raise ValueError(f"AI aspect ratio changed >2%: {j['id']}")
        if args.aligned_dir:
            aligned = args.aligned_dir / f"{j['id']}_aligned.png"
            b = mapped(j["crop"], original, target)
            with Image.open(aligned) as im:
                if im.size != (b[2]-b[0], b[3]-b[1]):
                    raise ValueError(f"{aligned} must match its final target pixel box")
    base = args.output.resolve()
    base.parent.mkdir(parents=True, exist_ok=True)
    png, jpg = Path(str(base)+".png"), Path(str(base)+".jpg")
    preview_path, report_path = Path(str(base)+"_preview.jpg"), Path(str(base)+"_report.json")
    if any(p.exists() for p in [png, jpg, preview_path, report_path]):
        raise FileExistsError("Output prefix already exists; select a new version")
    print(json.dumps({"working_size": size, "target_size": target,
                      "target_pixels": target[0]*target[1],
                      "base_canvas_bytes": target[0]*target[1]*(4 if m["alpha"] else 3),
                      "free_work_disk_bytes": shutil.disk_usage(work).free}), flush=True)
    accumulator_path, weights_path = work / "accumulator.bin", work / "weights.bin"
    acc = np.memmap(accumulator_path, dtype="float32", mode="w+", shape=(size[1], size[0], 3))
    weights = np.memmap(weights_path, dtype="float32", mode="w+", shape=(size[1], size[0]))
    acc[:] = 0
    weights[:] = 0
    records = []
    for index, j in enumerate(m["jobs"]):
        b = mapped(j["crop"], original, size)
        pw, ph = b[2]-b[0], b[3]-b[1]
        ai_path = work / j["ai"]
        with Image.open(ai_path) as raw:
            native = raw.size
        patch_path = args.aligned_dir / f"{j['id']}_aligned.png" if args.aligned_dir else ai_path
        with Image.open(patch_path) as raw:
            patch = raw.convert("RGB").resize((pw, ph), Image.Resampling.LANCZOS)
        if args.tone_strength:
            with Image.open(work / j["source"]) as source:
                patch = match_broad_tone(patch, source.convert("RGB"), args.tone_strength)
        grid_row, grid_col = divmod(index, m["cols"])
        x = (np.arange(b[0], b[2], dtype=np.float32) + .5) * (original[0] / size[0])
        y_coords = (np.arange(b[1], b[3], dtype=np.float32) + .5) * (original[1] / size[1])
        for y in range(0, ph, 128):
            end = min(ph, y+128)
            a = np.asarray(patch.crop((0, y, pw, end)), dtype=np.float32)
            sy = y_coords[y:end, None]
            sx = x[None, :]
            vx = tile_axis_weight(paths["vertical"], grid_col, sx, sy)
            vy = tile_axis_weight(paths["horizontal"], grid_row, sy, sx)
            mask = np.broadcast_to(vx * vy, a.shape[:2])
            acc[b[1]+y:b[1]+end, b[0]:b[2]] += a*mask[:, :, None]
            weights[b[1]+y:b[1]+end, b[0]:b[2]] += mask
        record = {"id": j["id"], "ai_native_size": list(native), "ai_sha256": digest(ai_path)}
        if args.aligned_dir:
            record["aligned_sha256"] = digest(patch_path)
        records.append(record)
        print(f"Blended {j['id']}", flush=True)
    stage = Image.new("RGB", size)
    for y in range(0, size[1], 128):
        wt = weights[y:y+128]
        if np.any(np.abs(wt - 1) > .002):
            raise ValueError("Tile weights do not cover the working canvas exactly")
        data = np.rint(np.clip(acc[y:y+128]/wt[:, :, None], 0, 255)).astype("uint8")
        stage.paste(Image.fromarray(data), (0, y))
    del acc, weights, data, wt
    accumulator_path.unlink()
    weights_path.unlink()
    repairs = apply_repairs(stage, args.repairs, original)
    if m["alpha"]:
        with Image.open(work / m["alpha"]) as alpha:
            stage.putalpha(alpha.resize(size, Image.Resampling.LANCZOS))
    stage.save(work / "stitched_working.png")
    # One shared sampling grid: exact target cores, no gaps and no independent tile phase.
    Image.MAX_IMAGE_PIXELS = None  # Only for dimensions computed from this local manifest.
    out = Image.new(stage.mode, target)
    tile_dir = work / "final_tiles"
    tile_dir.mkdir(exist_ok=True)
    for j in m["jobs"]:
        b = mapped(j["core"], original, target)
        sampling = (b[0]*size[0]/target[0], b[1]*size[1]/target[1],
                    b[2]*size[0]/target[0], b[3]*size[1]/target[1])
        tile = stage.resize((b[2]-b[0], b[3]-b[1]), Image.Resampling.LANCZOS, box=sampling)
        out.paste(tile, b[:2])
    original_alpha = out.getchannel("A") if args.detail_patches and out.mode == "RGBA" else None
    detail_patches = apply_repairs(out, args.detail_patches, original, exact=True)
    if original_alpha is not None:
        out.putalpha(original_alpha)
    for j in m["jobs"]:
        out.crop(mapped(j["core"], original, target)).save(tile_dir / f"{j['id']}.png")
    icc = ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes()
    out.save(png, compress_level=6, icc_profile=icc)
    files = [png]
    if not m["alpha"]:
        out.save(jpg, quality=95, subsampling=0, icc_profile=icc)
        files.append(jpg)
    preview = out.copy()
    preview.thumbnail((2048, 2048), Image.Resampling.LANCZOS)
    if preview.mode == "RGBA":
        background = Image.new("RGB", preview.size, "white")
        background.paste(preview, mask=preview.getchannel("A"))
        preview = background
    preview.save(preview_path, quality=95, icc_profile=icc)
    out.close()
    stage.close()
    qa_specs = json.loads(read_json(args.qa)) if args.qa else []
    half = min(384, max(1, min(target)//4))
    def add_seam(name, x, y):
        qa_specs.append({"id": name, "target_box": [max(0,x-half), max(0,y-half),
                                                  min(target[0],x+half), min(target[1],y+half)]})
    for c, seam in enumerate(paths["vertical"], 1):
        for r in range(m["rows"]):
            along = (r+.5)*original[1]/m["rows"]
            x = rounded(seam_center(seam, along)*target[0]/original[0])
            add_seam(f"seam_v{c}_r{r+1}", x, rounded(along*target[1]/original[1]))
    for r, seam in enumerate(paths["horizontal"], 1):
        for c in range(m["cols"]):
            along = (c+.5)*original[0]/m["cols"]
            y = rounded(seam_center(seam, along)*target[1]/original[1])
            add_seam(f"seam_h{r}_c{c+1}", rounded(along*target[0]/original[0]), y)
    qa_dir = work / "qa"
    qa_dir.mkdir(exist_ok=True)
    qa_records = []
    with Image.open(png) as final:
        if list(final.size) != target:
            raise ValueError("Unexpected final dimensions")
        final.load()
        verify_preserved_details(final, args.detail_patches, detail_patches, qa_dir, icc)
        for spec in qa_specs:
            name = valid_id(spec["id"])
            b = (mapped(box_check(spec["box"], original), original, target) if "box" in spec
                 else box_check(spec["target_box"], target))
            path = qa_dir / f"{name}.png"
            final.crop(b).save(path, icc_profile=icc)
            qa_records.append({"id": name, "target_box": b, "file": str(path)})
    file_records = []
    for path in files:
        with Image.open(path) as check:
            if list(check.size) != target:
                raise ValueError("Unexpected output size")
            check.verify()
        file_records.append({"path": str(path), "bytes": path.stat().st_size, "sha256": digest(path)})
    write_json(report_path, {"manifest": m, "working_size": size, "ai_tiles": records,
                            "repairs": repairs, "detail_patches": detail_patches,
                            "qa": qa_records, "files": file_records,
                            "seams": paths, "tone_strength": args.tone_strength,
                            "method": "AI tiles + narrow seam transitions + Lanczos target sampling + final-size detail patches",
                            "visual_review": "Required: agent must inspect final crops; script does not judge anatomy"})
    print(json.dumps({"files": file_records, "report": str(report_path)}, ensure_ascii=False), flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    subs = parser.add_subparsers(dest="command", required=True)
    p = subs.add_parser("prepare")
    p.add_argument("--source", type=Path, required=True)
    p.add_argument("--scale", type=float, required=True)
    p.add_argument("--work", type=Path, required=True)
    p.add_argument("--rows", type=int, default=4)
    p.add_argument("--cols", type=int, default=4)
    p.add_argument("--context", type=int)
    p.set_defaults(func=prepare)
    p = subs.add_parser("register-tile", help="Align a selected tile directly to final-size RGB pixels")
    p.add_argument("--work", type=Path, required=True)
    p.add_argument("--tile", required=True)
    p.add_argument("--input", type=Path, help="Model result, defaults to the tile's AI file")
    p.add_argument("--output", type=Path, required=True, help="New aligned PNG path")
    p.set_defaults(func=register_tile)
    p = subs.add_parser("assemble")
    p.add_argument("--work", type=Path, required=True)
    p.add_argument("--output", type=Path, required=True)
    p.add_argument("--working-max-edge", type=int, default=8192)
    p.add_argument("--tone-strength", type=float, default=0)
    p.add_argument("--feather", type=float, default=7, help="Transition radius in original pixels")
    p.add_argument("--seams", type=Path, help="Optional vertical and horizontal seam control points")
    p.add_argument("--aligned-dir", type=Path, help="Directory of final-size <id>_aligned.png files")
    p.add_argument("--repairs", type=Path)
    p.add_argument("--detail-patches", type=Path, help="Exact final-size aligned tile and mask specifications")
    p.add_argument("--qa", type=Path)
    p.set_defaults(func=assemble)
    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
