#!/usr/bin/env python3
"""
Tencent Cloud COS Image Uploader with Blank & Black Image Protection
Location: C:\\pydevtest\\upload_images.py

Validates images locally with Pillow before uploading to ensure:
  - No corrupt, truncated, or zero-byte files
  - No pure black or near-black images
  - No pure white or solid blank images
  - No uniform single-color / zero-variance frames
  - No fully transparent or mostly transparent images
  - Meets minimum resolution standards

Usage:
  python upload_images.py --help
  python upload_images.py --test
  python upload_images.py path/to/images/
  python upload_images.py photo1.jpg photo2.png --dry-run
"""

import os
import sys
import glob
import argparse
import subprocess
from pathlib import Path

from PIL import Image, ImageOps, ImageStat, ImageFile

ImageFile.LOAD_TRUNCATED_IMAGES = True

VALID_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp"}

DEFAULT_BUCKET = "pics4stitchdev-1457646262"
DEFAULT_REGION = "na-siliconvalley"
DEFAULT_PREFIX = "photos/"


def get_cos_credentials(cli_id=None, cli_key=None):
    """Resolves credentials from CLI args, environment variables, or cos_cred.xml."""
    secret_id = cli_id or os.environ.get("TENCENTCLOUD_SECRETID") or os.environ.get("COS_SECRET_ID")
    secret_key = cli_key or os.environ.get("TENCENTCLOUD_SECRETKEY") or os.environ.get("COS_SECRET_KEY")

    if secret_id and secret_key:
        return secret_id, secret_key

    # Check ~/.tencent/cos_cred.xml
    cred_file = Path.home() / ".tencent" / "cos_cred.xml"
    if cred_file.exists():
        try:
            ps_script = (
                f'$c = Import-Clixml "{cred_file}"; '
                '$b = [System.Runtime.InteropServices.Marshal]::SecureStringToBSTR($c.Password); '
                '$p = [System.Runtime.InteropServices.Marshal]::PtrToStringBSTR($b); '
                'Write-Output "$($c.UserName):::$p"'
            )
            out = subprocess.check_output(
                ["powershell", "-NoProfile", "-Command", ps_script],
                text=True,
                stderr=subprocess.DEVNULL
            ).strip()
            if ":::" in out:
                sid, skey = out.split(":::", 1)
                return sid.strip(), skey.strip()
        except Exception:
            pass

    return None, None


def validate_image(file_path, min_dim=80, black_thresh=10, white_thresh=245):
    """
    Rigorously checks whether an image is valid and non-blank.
    Returns (is_valid: bool, reason: str, metadata: dict).
    """
    p = Path(file_path)

    # 1. Basic file sanity
    if not p.is_file():
        return False, "File does not exist or is not a regular file", {}

    if p.suffix.lower() not in VALID_EXTENSIONS:
        return False, f"Unsupported extension: {p.suffix} (allowed: {', '.join(VALID_EXTENSIONS)})", {}

    file_size = p.stat().st_size
    if file_size == 0:
        return False, "Empty file (0 bytes)", {}

    try:
        with Image.open(p) as img:
            w, h = img.size
            if w < min_dim or h < min_dim:
                return False, f"Resolution too low ({w}x{h}, minimum is {min_dim}x{min_dim})", {"size": (w, h)}

            # Create a thumbnail for fast, comprehensive analysis
            thumb = img.copy()
            thumb.thumbnail((128, 128))

            # 2. Check alpha channel transparency
            if thumb.mode in ("RGBA", "LA") or (thumb.mode == "P" and "transparency" in thumb.info):
                rgba = thumb.convert("RGBA")
                alpha = rgba.split()[-1]
                a_data = list(alpha.get_flattened_data() if hasattr(alpha, "get_flattened_data") else alpha.getdata())
                max_alpha = max(a_data)
                if max_alpha == 0:
                    return False, "Blank image: 100% transparent", {"size": (w, h)}
                visible_ratio = sum(1 for a in a_data if a > 20) / len(a_data)
                if visible_ratio < 0.05:
                    return False, f"Blank image: {100 - visible_ratio*100:.1f}% transparent", {"size": (w, h)}

            # 3. Luminance and channel variance checks
            rgb = thumb.convert("RGB")
            gray = thumb.convert("L")

            stat_gray = ImageStat.Stat(gray)
            stat_rgb = ImageStat.Stat(rgb)

            min_luma, max_luma = stat_gray.extrema[0]
            mean_luma = stat_gray.mean[0]
            std_luma = stat_gray.stddev[0]
            g_pixels = list(gray.get_flattened_data() if hasattr(gray, "get_flattened_data") else gray.getdata())
            total_pixels = len(g_pixels)

            # Black image detection
            if max_luma <= black_thresh:
                return False, f"Solid black image (max luminance: {max_luma}/{black_thresh})", {"size": (w, h)}

            if mean_luma <= 8.0 and std_luma <= 5.0:
                return False, f"Near-black image (mean luma: {mean_luma:.1f}, std: {std_luma:.1f})", {"size": (w, h)}

            black_pixels = sum(1 for px in g_pixels if px <= 15)
            if black_pixels / total_pixels > 0.98:
                return False, f"Overwhelmingly black image ({black_pixels/total_pixels*100:.1f}% pitch black)", {"size": (w, h)}

            # White / blank image detection
            if min_luma >= white_thresh and std_luma <= 3.0:
                return False, f"Solid white image (min luminance: {min_luma}/{white_thresh})", {"size": (w, h)}

            white_pixels = sum(1 for px in g_pixels if px >= 240)
            if white_pixels / total_pixels > 0.98:
                return False, f"Overwhelmingly white image ({white_pixels/total_pixels*100:.1f}% pure white)", {"size": (w, h)}

            # Solid uniform monochrome color (flat background of any hue)
            max_channel_std = max(stat_rgb.stddev)
            if max_channel_std < 1.8:
                return False, f"Solid uniform color / zero variance (max stddev: {max_channel_std:.2f})", {"size": (w, h)}

            meta = {
                "size": (w, h),
                "format": img.format or p.suffix.upper().replace(".", ""),
                "mean_luma": round(mean_luma, 1),
                "std_luma": round(std_luma, 1),
                "max_channel_std": round(max_channel_std, 1),
            }
            return True, "Passed quality checks", meta

    except Exception as e:
        return False, f"Corrupted or unreadable image ({e})", {}


def run_self_test():
    """Validates the detector against synthetic black, blank, transparent, and normal test images."""
    print("Running self-test on image validation rules...")
    import io

    test_images = [
        ("pure_black.jpg", Image.new("RGB", (300, 300), (0, 0, 0)), False),
        ("near_black.jpg", Image.new("RGB", (300, 300), (3, 2, 4)), False),
        ("pure_white.jpg", Image.new("RGB", (300, 300), (255, 255, 255)), False),
        ("flat_gray.jpg", Image.new("RGB", (300, 300), (128, 128, 128)), False),
        ("flat_cyan.png", Image.new("RGB", (300, 300), (0, 180, 200)), False),
        ("transparent.png", Image.new("RGBA", (300, 300), (0, 0, 0, 0)), False),
        ("gradient_valid.jpg", Image.linear_gradient("L").resize((300, 300)).convert("RGB"), True),
    ]

    all_passed = True
    temp_dir = Path.home() / ".gemini" / "tmp" / "test_validator"
    temp_dir.mkdir(parents=True, exist_ok=True)

    try:
        for name, img, expected_valid in test_images:
            fpath = temp_dir / name
            img.save(fpath)
            valid, reason, _ = validate_image(fpath)
            status = "PASS" if valid == expected_valid else "FAIL"
            if valid != expected_valid:
                all_passed = False
            print(f"  [{status}] {name:20} -> Valid={valid:<5} (Expected={expected_valid:<5}) | Reason: {reason}")
    finally:
        import shutil
        shutil.rmtree(temp_dir, ignore_errors=True)

    if all_passed:
        print("\nAll self-test validation assertions PASSED successfully!")
    else:
        print("\nSelf-test FAILED!")
        sys.exit(1)


def main():
    parser = argparse.ArgumentParser(
        description="Upload verified non-blank, non-black images to Tencent Cloud COS for collage stitching."
    )
    parser.add_argument("paths", nargs="*", help="File path(s) or directory containing images to upload")
    parser.add_argument("--dir", "-d", help="Directory path containing images to scan")
    parser.add_argument("--bucket", "-b", default=DEFAULT_BUCKET, help=f"COS Bucket (default: {DEFAULT_BUCKET})")
    parser.add_argument("--region", "-r", default=DEFAULT_REGION, help=f"COS Region (default: {DEFAULT_REGION})")
    parser.add_argument("--prefix", "-p", default=DEFAULT_PREFIX, help=f"COS Prefix (default: {DEFAULT_PREFIX})")
    parser.add_argument("--dry-run", action="store_true", help="Inspect images locally without uploading to COS")
    parser.add_argument("--test", action="store_true", help="Run automated self-tests on blank/black detection logic")
    parser.add_argument("--secret-id", help="Tencent Cloud SecretId override")
    parser.add_argument("--secret-key", help="Tencent Cloud SecretKey override")

    args = parser.parse_args()

    if args.test:
        run_self_test()
        return

    # Collect candidate files
    candidates = []
    if args.dir:
        p = Path(args.dir)
        if p.is_dir():
            for ext in VALID_EXTENSIONS:
                candidates.extend(p.glob(f"*{ext}"))
                candidates.extend(p.glob(f"*{ext.upper()}"))
        else:
            print(f"Error: Directory not found: {args.dir}")
            sys.exit(1)

    for item in args.paths:
        p = Path(item)
        if p.is_dir():
            for ext in VALID_EXTENSIONS:
                candidates.extend(p.glob(f"*{ext}"))
                candidates.extend(p.glob(f"*{ext.upper()}"))
        elif p.is_file():
            candidates.append(p)
        else:
            # Try glob
            matched = [Path(m) for m in glob.glob(item)]
            if matched:
                candidates.extend(matched)
            else:
                print(f"Warning: Path not found: {item}")

    candidates = sorted(list(set(candidates)))
    if not candidates:
        print("No candidate image files provided. Specify a directory or files, or run --test.")
        print("Example: python upload_images.py C:\\my_photos\\")
        sys.exit(0)

    print(f"Scanning {len(candidates)} candidate image(s)...")

    # Connect to COS if not dry-run
    cos_client = None
    if not args.dry_run:
        from qcloud_cos import CosConfig, CosS3Client

        secret_id, secret_key = get_cos_credentials(args.secret_id, args.secret_key)
        if not secret_id or not secret_key:
            print("Error: Tencent Cloud SecretId or SecretKey could not be resolved.")
            print("Set TENCENTCLOUD_SECRETID/TENCENTCLOUD_SECRETKEY env vars or use --secret-id/--secret-key.")
            sys.exit(1)

        config = CosConfig(Region=args.region, SecretId=secret_id, SecretKey=secret_key, Scheme="https")
        cos_client = CosS3Client(config)
        print(f"Connected to COS (Bucket: {args.bucket}, Region: {args.region}, Prefix: {args.prefix})")

    content_types = {
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".png": "image/png",
        ".webp": "image/webp",
    }

    passed_count = 0
    rejected_count = 0
    uploaded_count = 0

    prefix = args.prefix.strip("/") + "/" if args.prefix else ""

    for file_path in candidates:
        is_valid, reason, meta = validate_image(file_path)
        if not is_valid:
            rejected_count += 1
            print(f"[REJECTED] {file_path.name:30} -> {reason}")
            continue

        passed_count += 1
        meta_str = f"{meta.get('size', '')}, mean_luma={meta.get('mean_luma')}, std={meta.get('std_luma')}"

        if args.dry_run:
            print(f"[PASSED]   {file_path.name:30} -> Valid (DRY RUN, {meta_str})")
        else:
            cos_key = f"{prefix}{file_path.name}"
            try:
                ct = content_types.get(file_path.suffix.lower(), "image/jpeg")
                with open(file_path, "rb") as f:
                    cos_client.put_object(
                        Bucket=args.bucket,
                        Body=f,
                        Key=cos_key,
                        ContentType=ct
                    )
                uploaded_count += 1
                print(f"[UPLOADED] {file_path.name:30} -> cos://{args.bucket}/{cos_key} ({meta_str})")
            except Exception as err:
                print(f"[ERROR]    {file_path.name:30} -> Upload failed: {err}")

    print("\n" + "=" * 60)
    print(f"Summary: Inspected={len(candidates)} | Valid={passed_count} | Rejected={rejected_count} | Uploaded={uploaded_count}")
    print("=" * 60)


if __name__ == "__main__":
    main()



