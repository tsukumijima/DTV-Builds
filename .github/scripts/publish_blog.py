#!/usr/bin/env python3
"""DTV-Builds のリリース済みアーカイブをブログと Download Monitor へ反映するスクリプト。"""

from __future__ import annotations

import argparse
import json
import os
import socket
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any


ALLOWED_HOST = "blog.tsukumijima.net"
RETRYABLE_HTTP_STATUSES = {429, 502, 503, 504}
KNOWN_ERROR_CODES = {
    "rest_no_route",
    "dlm_unavailable",
    "invalid_json",
    "invalid_params",
    "invalid_dry_run",
    "invalid_product",
    "invalid_filename",
    "invalid_date",
    "invalid_version",
    "remote_check_failed",
    "remote_not_found",
    "remote_invalid_size",
    "lock_busy",
    "author_missing_capability",
    "post_locked",
    "dlm_ambiguous_existing",
    "dlm_missing_version",
    "dlm_mirror_mismatch",
    "dlm_retrieve_failed",
    "dlm_create_failed",
    "post_not_found",
    "list_anchor_mismatch",
    "list_replace_failed",
    "content_length_mismatch",
    "post_update_failed",
    "post_reload_failed",
    "post_content_mismatch",
}


class NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """トークンが別ホストへ転送されるのを防ぐためリダイレクトを一切追従しないハンドラ。"""

    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> None:
        """リダイレクトを拒否する。"""
        return None


def configure_stdio() -> None:
    """Windows 環境での cp932 出力による文字化けと例外を防ぐため標準出力を UTF-8 化する。"""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            reconfigure(encoding="utf-8", errors="replace")


def parse_args() -> argparse.Namespace:
    """コマンドライン引数を解析して返す。

    Returns:
        解析済みの引数オブジェクト。
    """
    parser = argparse.ArgumentParser(
        description="DTV-Builds のアーカイブをブログの専用エンドポイントへ登録・追記する。"
    )
    parser.add_argument(
        "--product",
        required=True,
        choices=("tvtest", "edcb", "px4_drv"),
        help="対象ソフトウェア種別",
    )
    parser.add_argument(
        "--filename",
        required=True,
        help="DTV-Builds master に存在する ZIP ファイル名 (例: px4_drv_winusb-261207.zip)",
    )
    parser.add_argument(
        "--version",
        default="",
        help="px4_drv for WinUSB の版番号 (例: v0.7.2)。TVTest・EDCB では指定しない",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="DB や記事へ書き込まず事前確認のみ行う",
    )
    parser.add_argument(
        "--retries",
        type=int,
        default=5,
        help="GitHub raw 反映待ちなどの一時エラーに対する最大リトライ回数",
    )
    parser.add_argument(
        "--retry-delay",
        type=float,
        default=5.0,
        help="初回リトライ間隔 (秒、指数バックオフの上限は 30 秒)",
    )
    return parser.parse_args()


def validate_endpoint_url(url: str) -> None:
    """送信先 URL が所定の HTTPS オリジンと wp-json パスであることを検証する。

    Args:
        url: 検証対象のエンドポイント URL。
    """
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme != "https" or parsed.hostname != ALLOWED_HOST:
        raise ValueError("BLOG_PUBLISH_URL must use https://blog.tsukumijima.net.")
    if parsed.port not in (None, 443):
        raise ValueError("BLOG_PUBLISH_URL must use the default HTTPS port.")
    if not parsed.path.startswith("/wp-json/") or parsed.query or parsed.fragment:
        raise ValueError("BLOG_PUBLISH_URL must point to a /wp-json/ endpoint without query or fragment.")


def should_retry_http_error(status: int, code: str) -> bool:
    """HTTP エラーが一時的な反映遅延やロック競合で再試行可能かを判定する。

    Args:
        status: HTTP ステータスコード。
        code: エラーレスポンスの code 値。

    Returns:
        再試行すべき場合は True。
    """
    if status in RETRYABLE_HTTP_STATUSES:
        return True
    if status == 424 and code == "remote_not_found":
        return True
    if status == 409 and code == "lock_busy":
        return True
    return False


def post_publish_request(
    url: str,
    token: str,
    payload: dict[str, Any],
    retries: int,
    retry_delay: float,
) -> dict[str, Any]:
    """ブログの専用エンドポイントへ POST し、結果 JSON を返す。

    Args:
        url: エンドポイント URL (シークレット値のためログへは出力しない)。
        token: 認証トークン (シークレット値のためログへは出力しない)。
        payload: 送信する JSON ペイロード。
        retries: 一時エラー時の最大再試行回数。
        retry_delay: 初回再試行間隔 (秒)。

    Returns:
        成功時のレスポンス JSON 辞書。
    """
    validate_endpoint_url(url)
    opener = urllib.request.build_opener(NoRedirectHandler())
    encoded_body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = {
        "Content-Type": "application/json",
        "X-DTV-Builds-Token": token,
        "User-Agent": "DTV-Builds-Publisher-CI/1.1",
    }

    max_attempts = max(1, retries + 1)
    for attempt in range(1, max_attempts + 1):
        wait_seconds = min(30.0, retry_delay * (2 ** (attempt - 1)))
        request = urllib.request.Request(
            url,
            data=encoded_body,
            headers=headers,
            method="POST",
        )
        try:
            with opener.open(request, timeout=30) as response:
                raw_text = response.read().decode("utf-8")
                data = json.loads(raw_text)
                if not isinstance(data, dict) or data.get("ok") is not True:
                    raise RuntimeError("Blog publish endpoint returned an unexpected success payload.")
                return data
        except urllib.error.HTTPError as error:
            raw_error = error.read().decode("utf-8", errors="replace")
            code = "unknown"
            try:
                parsed_error = json.loads(raw_error)
                if isinstance(parsed_error, dict) and isinstance(parsed_error.get("code"), str):
                    candidate = parsed_error["code"]
                    if candidate in KNOWN_ERROR_CODES:
                        code = candidate
            except ValueError:
                pass

            if attempt < max_attempts and should_retry_http_error(error.code, code):
                print(
                    f"[retry {attempt}/{retries}] HTTP {error.code} ({code}) - retrying in {wait_seconds:.0f}s...",
                    file=sys.stderr,
                )
                time.sleep(wait_seconds)
                continue

            raise RuntimeError(f"Blog publish endpoint returned HTTP {error.code} ({code}).") from None
        except (urllib.error.URLError, TimeoutError, socket.timeout) as error:
            reason = type(error).__name__
            if attempt < max_attempts:
                print(
                    f"[retry {attempt}/{retries}] Transient transport error ({reason}) - retrying in {wait_seconds:.0f}s...",
                    file=sys.stderr,
                )
                time.sleep(wait_seconds)
                continue
            raise RuntimeError(f"Failed to reach blog publish endpoint ({reason}).") from None

    raise RuntimeError("Exhausted retries while calling blog publish endpoint.")


def write_step_summary(result: dict[str, Any]) -> None:
    """GitHub Actions の Job Summary へ実行結果を追記する。

    Args:
        result: エンドポイントから返却された結果辞書。
    """
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY", "").strip()
    if not summary_path:
        return

    dlm = result.get("download_monitor", {})
    posts = result.get("posts", [])
    mode_label = "Dry Run" if result.get("dry_run") else "Production"

    lines = [
        f"### Blog Publish Result ({mode_label})",
        "",
        f"- **Product**: `{result.get('product', '')}`",
        f"- **Filename**: `{result.get('filename', '')}`",
        f"- **Display Date**: `{result.get('display_date', '')}`",
    ]
    if result.get("version"):
        lines.append(f"- **Version**: `{result.get('version')}`")
    lines.extend(
        [
            f"- **Remote Size**: `{result.get('remote_filesize', 0)}` bytes",
            f"- **Download Monitor**: `{dlm.get('status', '')}` (ID: `{dlm.get('download_id', 0)}`)",
            "",
            "| Post ID | Slug | Status |",
            "| --- | --- | --- |",
        ]
    )
    for post in posts:
        lines.append(
            f"| {post.get('post_id', '')} | `{post.get('slug', '')}` | `{post.get('status', '')}` |"
        )
    if posts and posts[0].get("inserted_li"):
        lines.extend(
            [
                "",
                "```html",
                str(posts[0]["inserted_li"]),
                "```",
            ]
        )
    lines.append("")

    with open(summary_path, "a", encoding="utf-8") as file:
        file.write("\n".join(lines))


def main() -> int:
    """スクリプトのエントリポイント。

    Returns:
        終了ステータスコード (成功時は 0)。
    """
    configure_stdio()
    args = parse_args()

    publish_url = os.environ.get("BLOG_PUBLISH_URL", "").strip()
    publish_token = os.environ.get("BLOG_PUBLISH_TOKEN", "").strip()
    if not publish_url or not publish_token:
        print(
            "Error: BLOG_PUBLISH_URL and BLOG_PUBLISH_TOKEN environment variables are required.",
            file=sys.stderr,
        )
        return 1

    payload: dict[str, Any] = {
        "product": args.product,
        "filename": args.filename.strip(),
        "dry_run": bool(args.dry_run),
    }
    version = args.version.strip()
    if version:
        payload["version"] = version

    result = post_publish_request(
        url=publish_url,
        token=publish_token,
        payload=payload,
        retries=args.retries,
        retry_delay=args.retry_delay,
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))
    write_step_summary(result)
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:  # noqa: BLE001
        print(f"Error: {exc}", file=sys.stderr)
        raise SystemExit(1)
