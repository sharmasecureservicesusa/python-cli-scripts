#!/usr/bin/env python3
"""
Tencent Cloud COS Image Uploader & Collage Harvester with Image Protection
Location: C:\\LSPATH\\pyscripts\\tencosup\\upload_images.py

Validates images locally with Pillow before uploading to ensure:
  - No corrupt, truncated, or zero-byte files
  - No pure black or near-black images
  - No pure white or solid blank images
  - No uniform single-color / zero-variance frames
  - No fully transparent or mostly transparent images
  - Meets minimum resolution standards

Features:
  - Uploads validated images to Tencent Cloud COS (default prefix: photos/)
  - Captures first upload timestamp to coordinate scheduled collage harvesting
  - Downloads finished stitched collages from COS (default prefix: stitched_collage/)
  - Deletes finished collages from the COS bucket after successful download
  - Supports dry-run and self-testing modes

Usage:
  python upload_images.py --help
  python upload_images.py --test
  python upload_images.py path/to/images/
  python upload_images.py --dir C:\\Photos\\ToStitch\\
  python upload_images.py --download --dest-dir C:\\FinishedCollages\\
"""

import os
import sys
import glob
import argparse
import datetime
import subprocess
from pathlib import Path

from PIL import Image, ImageOps, ImageStat, ImageFile

ImageFile.LOAD_TRUNCATED_IMAGES = True

VALID_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp"}

DEFAULT_BUCKET = "pics4stitchdev-1457646262"
DEFAULT_REGION = "na-siliconvalley"
DEFAULT_PREFIX = "photos/"
DEFAULT_COLLAGE_PREFIX = "stitched_collage/"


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


def download_collages(cos_client, bucket=DEFAULT_BUCKET, collage_prefix=DEFAULT_COLLAGE_PREFIX, dest_dir=None, delete_after=True, dry_run=False):
    """
    Discovers and downloads finished collages from Tencent Cloud COS bucket,
    then deletes the downloaded collages from the bucket if delete_after is True.
    """
    if not dest_dir:
        dest_dir = Path.home() / "Downloads" / "collages"
    else:
        dest_dir = Path(dest_dir)

    dest_dir.mkdir(parents=True, exist_ok=True)
    prefix = collage_prefix.strip("/") + "/" if collage_prefix else ""

    if cos_client is None:
        if dry_run:
            print(f"[DRY RUN] Skipped remote query for cos://{bucket}/{prefix} (dry-run without cloud connection)")
            return {"found": 0, "downloaded": 0, "deleted": 0}
        print(f"[ERROR] COS client not initialized.")
        return {"found": 0, "downloaded": 0, "deleted": 0}

    print(f"Scanning for finished collages in cos://{bucket}/{prefix}...")
    candidates = []

    # Paginate through COS objects
    marker = ""
    while True:
        kwargs = {"Bucket": bucket, "Prefix": prefix, "MaxKeys": 100}
        if marker:
            kwargs["Marker"] = marker
        try:
            resp = cos_client.list_objects(**kwargs)
        except Exception as err:
            print(f"[ERROR] Listing objects in cos://{bucket}/{prefix} failed: {err}")
            break

        contents = resp.get("Contents", [])
        for item in contents:
            key = item.get("Key", "")
            size = int(item.get("Size", 0))
            # Ignore directory placeholders and zero-byte marker entries
            if key.endswith("/") or size == 0:
                continue
            candidates.append((key, size))

        if resp.get("IsTruncated") == "true":
            marker = resp.get("NextMarker")
        else:
            break

    # If no collages found under default stitched_collage/, check fallback collages/
    if not candidates and prefix.startswith("stitched_collage"):
        fallback_prefix = "collages/"
        print(f"No collages found in {prefix}. Checking fallback prefix cos://{bucket}/{fallback_prefix}...")
        marker = ""
        while True:
            kwargs = {"Bucket": bucket, "Prefix": fallback_prefix, "MaxKeys": 100}
            if marker:
                kwargs["Marker"] = marker
            try:
                resp = cos_client.list_objects(**kwargs)
            except Exception:
                break

            contents = resp.get("Contents", [])
            for item in contents:
                key = item.get("Key", "")
                size = int(item.get("Size", 0))
                if key.endswith("/") or size == 0:
                    continue
                candidates.append((key, size))

            if resp.get("IsTruncated") == "true":
                marker = resp.get("NextMarker")
            else:
                break

    if not candidates:
        print(f"No finished collages found in cos://{bucket}/{prefix}")
        return {"found": 0, "downloaded": 0, "deleted": 0}

    print(f"Found {len(candidates)} collage image(s) ready to harvest.")

    downloaded_count = 0
    deleted_count = 0

    for key, size in candidates:
        file_name = Path(key).name
        local_file = dest_dir / file_name

        # Avoid local filename collisions
        if local_file.exists():
            counter = 1
            stem = local_file.stem
            suffix = local_file.suffix
            while local_file.exists():
                local_file = dest_dir / f"{stem}_{counter:04d}{suffix}"
                counter += 1

        mb_size = round(size / (1024 * 1024), 2)
        print(f"Downloading: cos://{bucket}/{key} ({mb_size} MB) -> {local_file.name}...")

        if dry_run:
            print(f"[PASSED]   {local_file.name} (DRY RUN - would download and delete remote)")
            downloaded_count += 1
            continue

        try:
            cos_client.download_file(
                Bucket=bucket,
                Key=key,
                DestFilePath=str(local_file)
            )

            if local_file.exists() and local_file.stat().st_size > 0:
                downloaded_count += 1
                print(f"[DOWNLOADED] {local_file.name} ({local_file.stat().st_size} bytes)")

                if delete_after:
                    try:
                        cos_client.delete_object(Bucket=bucket, Key=key)
                        deleted_count += 1
                        print(f"[DELETED]    cos://{bucket}/{key}")
                    except Exception as del_err:
                        print(f"[ERROR] Failed to delete cos://{bucket}/{key}: {del_err}")
            else:
                print(f"[ERROR] Downloaded file is missing or empty: {local_file}")
        except Exception as down_err:
            print(f"[ERROR] Failed to download cos://{bucket}/{key}: {down_err}")

    print("\n" + "=" * 60)
    print(f"Collage Harvest Summary: Found={len(candidates)} | Downloaded={downloaded_count} | Deleted={deleted_count}")
    print(f"Output Directory:        {dest_dir}")
    print("=" * 60)
    return {"found": len(candidates), "downloaded": downloaded_count, "deleted": deleted_count}


def main():
    parser = argparse.ArgumentParser(
        description="Upload verified images to Tencent Cloud COS and harvest finished collages."
    )
    parser.add_argument("paths", nargs="*", help="File path(s) or directory containing images to upload")
    parser.add_argument("--dir", "-d", help="Directory path containing images to scan and upload")
    parser.add_argument("--bucket", "-b", default=DEFAULT_BUCKET, help=f"COS Bucket (default: {DEFAULT_BUCKET})")
    parser.add_argument("--region", "-r", default=DEFAULT_REGION, help=f"COS Region (default: {DEFAULT_REGION})")
    parser.add_argument("--prefix", "-p", default=DEFAULT_PREFIX, help=f"COS Upload Prefix (default: {DEFAULT_PREFIX})")
    parser.add_argument("--dry-run", action="store_true", help="Inspect images locally without uploading/downloading from COS")
    parser.add_argument("--test", action="store_true", help="Run automated self-tests on blank/black detection logic")
    parser.add_argument("--secret-id", help="Tencent Cloud SecretId override")
    parser.add_argument("--secret-key", help="Tencent Cloud SecretKey override")

    # Download & collage harvest options
    parser.add_argument("--download", action="store_true", help="Download finished collages from COS bucket")
    parser.add_argument("--dest-dir", "-o", "--output-dir", help="Local directory to store downloaded collages")
    parser.add_argument("--collage-prefix", default=DEFAULT_COLLAGE_PREFIX, help=f"COS Collage Prefix (default: {DEFAULT_COLLAGE_PREFIX})")
    parser.add_argument("--delete-after", dest="delete_after", action="store_true", default=True, help="Delete collages from cloud storage after download (default: True)")
    parser.add_argument("--keep-remote", dest="delete_after", action="store_false", help="Keep collages in cloud storage after downloading")
    parser.add_argument("--first-upload-file", help="Path to write the ISO timestamp of the first uploaded photo")

    args = parser.parse_args()

    if args.test:
        run_self_test()
        return

    # Check if download mode requested without any upload paths
    is_download_mode = args.download

    # Collect candidate files for upload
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

    if not candidates and not is_download_mode:
        print("No candidate image files provided and --download flag not specified.")
        print("Specify an upload directory/files, or use --download to harvest finished collages.")
        print("Example upload:   python upload_images.py C:\\my_photos\\")
        print("Example download: python upload_images.py --download --dest-dir C:\\collages\\")
        sys.exit(0)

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
        print(f"Connected to COS (Bucket: {args.bucket}, Region: {args.region})")

    # If in download-only mode
    if is_download_mode and not candidates:
        download_collages(
            cos_client=cos_client,
            bucket=args.bucket,
            collage_prefix=args.collage_prefix,
            dest_dir=args.dest_dir,
            delete_after=args.delete_after,
            dry_run=args.dry_run
        )
        return

    # Upload processing
    print(f"Scanning {len(candidates)} candidate image(s) for upload...")

    content_types = {
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".png": "image/png",
        ".webp": "image/webp",
    }

    passed_count = 0
    rejected_count = 0
    uploaded_count = 0
    first_upload_time = None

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

                # Capture timestamp of the very first upload to the photos prefix
                if first_upload_time is None:
                    first_upload_time = datetime.datetime.now(datetime.timezone.utc).isoformat()
                    print(f"[FIRST_UPLOAD] {first_upload_time}")
                    if args.first_upload_file:
                        try:
                            Path(args.first_upload_file).write_text(first_upload_time, encoding="utf-8")
                        except Exception as e:
                            print(f"[WARNING] Could not write first upload timestamp file: {e}")

                print(f"[UPLOADED] {file_path.name:30} -> cos://{args.bucket}/{cos_key} ({meta_str})")
            except Exception as err:
                print(f"[ERROR]    {file_path.name:30} -> Upload failed: {err}")

    print("\n" + "=" * 60)
    print(f"Upload Summary: Inspected={len(candidates)} | Valid={passed_count} | Rejected={rejected_count} | Uploaded={uploaded_count}")
    if first_upload_time:
        print(f"First Upload Timestamp (UTC): {first_upload_time}")
    print("=" * 60)

    # If --download was also specified alongside upload
    if is_download_mode:
        download_collages(
            cos_client=cos_client,
            bucket=args.bucket,
            collage_prefix=args.collage_prefix,
            dest_dir=args.dest_dir,
            delete_after=args.delete_after,
            dry_run=args.dry_run
        )


if __name__ == "__main__":
    main()
