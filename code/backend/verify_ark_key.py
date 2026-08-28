"""Safely verify one configured ARK image-generation key from a worker container.

This sends one minimal image-generation request and may consume image-generation
quota.  It never prints the API key itself.
"""

import argparse
import json
import sys

import requests

from config import ARK_API_BASE, ARK_API_KEYS, ARK_MODEL, IMAGE_SIZES


def main() -> int:
    parser = argparse.ArgumentParser(description="Verify a configured ARK API key")
    parser.add_argument("--index", type=int, default=0, help="ARK_API_KEY index (default: 0)")
    args = parser.parse_args()

    if args.index < 0 or args.index >= len(ARK_API_KEYS):
        print(f"Invalid key index: {args.index}", file=sys.stderr)
        return 2
    key = (ARK_API_KEYS[args.index] or "").strip()
    if not key or key.startswith("your_"):
        print(f"ARK_API_KEY_{args.index} is not configured", file=sys.stderr)
        return 2

    payload = {
        "model": ARK_MODEL,
        "prompt": "一颗红色五角星，纯白背景，儿童插画风格，无文字。",
        "response_format": "url",
        # Match the default 1x1 book layout, including its production size.
        "size": IMAGE_SIZES["1x1"],
        "stream": False,
        "watermark": False,
    }
    if "pro" not in ARK_MODEL.lower():
        payload["sequential_image_generation"] = "disabled"

    try:
        response = requests.post(
            ARK_API_BASE,
            json=payload,
            headers={"Content-Type": "application/json", "Authorization": f"Bearer {key}"},
            timeout=120,
        )
    except requests.RequestException as exc:
        print(f"NETWORK_ERROR key_index={args.index}: {exc}", file=sys.stderr)
        return 1

    print(f"key_index={args.index} http_status={response.status_code} model={ARK_MODEL}")
    try:
        body = response.json()
    except ValueError:
        body = {"body": response.text[:1000]}

    if response.ok:
        data = body.get("data") if isinstance(body, dict) else None
        has_image = bool(
            (isinstance(data, list) and data and data[0].get("url"))
            or (isinstance(data, dict) and data.get("images"))
        )
        print(f"result={'IMAGE_RESPONSE_OK' if has_image else 'INVALID_SUCCESS_RESPONSE'}")
        if not has_image:
            print(json.dumps(body, ensure_ascii=False)[:1000])
            return 1

        image_url = (
            data[0]["url"] if isinstance(data, list) else data["images"][0]
        )
        try:
            image_response = requests.get(image_url, timeout=60)
            image_response.raise_for_status()
        except requests.RequestException as exc:
            print(f"IMAGE_DOWNLOAD_ERROR: {exc}", file=sys.stderr)
            return 1
        print(f"result=OK image_download_status={image_response.status_code} bytes={len(image_response.content)}")
        return 0

    print(json.dumps(body, ensure_ascii=False)[:1000])
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
