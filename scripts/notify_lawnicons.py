#!/usr/bin/env python3
"""Lawnicons Nightly の追加アイコン（PNGタイル画像＋アプリ名一覧）を Discord Webhook に通知するスクリプト."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from typing import Iterable
import xml.etree.ElementTree as ET

from PIL import Image, ImageDraw, ImageFont
import requests

UPSTREAM_REPO = os.environ.get("UPSTREAM_REPO", "LawnchairLauncher/lawnicons")
APPFILTER_CANDIDATES = (
    "app/assets/appfilter.xml",
    "app/src/main/assets/appfilter.xml",
)
USER_AGENT = "Lawnicons-Nightly-Discord-Notifier/1.0"

# 画像レイアウト設定（2x高解像度レンダリング風で見やすいダークテーマ配色）
MAX_ICONS_PER_IMAGE = int(os.environ.get("MAX_ICONS_PER_IMAGE", "25"))
MAX_COLUMNS = 5
TILE_W = 196
TILE_H = 204
TILE_GAP = 14
OUTER_PAD = 24
HEADER_H = 76
ICON_RENDER_SIZE = 176  # スーパーサンプリング用ラスタライズ解像度
ICON_DISPLAY_SIZE = 88  # タイル内表示サイズ

BG_COLOR = (20, 23, 31, 255)          # #14171F
CARD_BG_NEW = (31, 36, 48, 255)       # #1F2430
CARD_BORDER_NEW = (52, 63, 84, 255)   # #343F54
CARD_BG_LINK = (28, 33, 44, 255)      # #1C212C
CARD_BORDER_LINK = (64, 82, 115, 255) # #405273
ICON_TINT_NEW = (226, 245, 230)       # ミント系ホワイト（新規SVG）
ICON_TINT_LINK = (208, 226, 255)      # ブルー系ホワイト（既存SVGへの新規リンク）
TEXT_PRIMARY = (241, 245, 249, 255)   # #F1F5F9
TEXT_MUTED = (148, 163, 184, 255)     # #94A3B8
ACCENT_GREEN = (134, 239, 172, 255)   # #86EFAC
ACCENT_BLUE = (147, 197, 253, 255)    # #93C5FD


@dataclass
class IconAddition:
    drawable: str
    app_names: list[str] = field(default_factory=list)
    is_new_svg: bool = True

    @property
    def primary_label(self) -> str:
        if not self.app_names:
            return self.drawable
        if len(self.app_names) == 1:
            return self.app_names[0]
        return f"{self.app_names[0]} (+{len(self.app_names) - 1})"


def build_session() -> requests.Session:
    session = requests.Session()
    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "application/vnd.github+json",
    }
    token = os.environ.get("GITHUB_TOKEN", "").strip()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    session.headers.update(headers)
    return session


def get_nightly_info(session: requests.Session) -> dict:
    """Nightlyリリースのメタデータと正確なコミットSHAを取得する."""
    rel_url = f"https://api.github.com/repos/{UPSTREAM_REPO}/releases/tags/nightly"
    resp = session.get(rel_url, timeout=30)
    resp.raise_for_status()
    rel = resp.json()

    commit_url = f"https://api.github.com/repos/{UPSTREAM_REPO}/commits/nightly"
    c_resp = session.get(commit_url, timeout=30)
    c_resp.raise_for_status()
    commit_data = c_resp.json()

    apk_url = None
    apk_name = None
    for asset in rel.get("assets", []):
        name = asset.get("name", "")
        if name.endswith(".apk"):
            apk_url = asset.get("browser_download_url")
            apk_name = name
            break

    return {
        "sha": commit_data["sha"],
        "release_url": rel.get("html_url")
        or f"https://github.com/{UPSTREAM_REPO}/releases/tag/nightly",
        "published_at": rel.get("updated_at") or rel.get("published_at") or "",
        "apk_url": apk_url,
        "apk_name": apk_name,
    }


def get_lookback_sha(session: requests.Session, head_sha: str, count: int) -> str | None:
    """指定コミット数だけ前のコミットSHAを取得する（初回プレビュー・テスト用）."""
    per_page = max(2, min(count + 1, 100))
    url = f"https://api.github.com/repos/{UPSTREAM_REPO}/commits"
    resp = session.get(url, params={"sha": head_sha, "per_page": per_page}, timeout=30)
    resp.raise_for_status()
    commits = resp.json()
    if len(commits) < 2:
        return None
    return commits[-1]["sha"]


def fetch_appfilter_xml(session: requests.Session, sha: str) -> str | None:
    """指定コミットSHA時点の appfilter.xml を取得する."""
    for rel_path in APPFILTER_CANDIDATES:
        raw_url = f"https://raw.githubusercontent.com/{UPSTREAM_REPO}/{sha}/{rel_path}"
        resp = session.get(raw_url, headers={"Accept": "*/*"}, timeout=45)
        if resp.status_code == 200 and "<resources" in resp.text:
            return resp.text
    return None


def parse_appfilter(xml_text: str) -> list[tuple[str, str, str]]:
    """appfilter.xml から (component, drawable, name) のリストを抽出する."""
    root = ET.fromstring(xml_text)
    entries: list[tuple[str, str, str]] = []
    for elem in root.findall("item"):
        drawable = (elem.attrib.get("drawable") or "").strip()
        if not drawable:
            continue
        component = (elem.attrib.get("component") or "").strip()
        name = (elem.attrib.get("name") or drawable).strip()
        entries.append((component, drawable, name))
    return entries


def diff_appfilter(
    old_xml: str, new_xml: str
) -> tuple[list[IconAddition], list[IconAddition]]:
    """旧・新 appfilter.xml を比較し、(新規SVGアイコン一覧, 既存SVGへの新規リンク一覧) を返す."""
    old_entries = parse_appfilter(old_xml)
    new_entries = parse_appfilter(new_xml)

    old_drawables = {d for _, d, _ in old_entries}
    old_components = {c for c, _, _ in old_entries if c}
    old_pairs = {(d, n.lower()) for _, d, n in old_entries}

    new_icons_map: dict[str, IconAddition] = {}
    new_links_map: dict[str, IconAddition] = {}

    for component, drawable, name in new_entries:
        if drawable not in old_drawables:
            item = new_icons_map.setdefault(
                drawable, IconAddition(drawable=drawable, is_new_svg=True)
            )
            if name not in item.app_names:
                item.app_names.append(name)
        else:
            is_new_component = bool(component) and (component not in old_components)
            is_new_name = (drawable, name.lower()) not in old_pairs
            if is_new_component and is_new_name:
                item = new_links_map.setdefault(
                    drawable, IconAddition(drawable=drawable, is_new_svg=False)
                )
                if name not in item.app_names:
                    item.app_names.append(name)

    return list(new_icons_map.values()), list(new_links_map.values())


def fetch_and_rasterize_svg(
    sha: str, drawable: str, tint_rgb: tuple[int, int, int]
) -> Image.Image | None:
    """SVGをダウンロードし、rsvg-convert でラスタライズ後にダーク背景向けの色へ変換する."""
    raw_url = f"https://raw.githubusercontent.com/{UPSTREAM_REPO}/{sha}/svgs/{drawable}.svg"
    svg_bytes: bytes | None = None
    for attempt in range(3):
        try:
            resp = requests.get(
                raw_url,
                headers={"User-Agent": USER_AGENT},
                timeout=20,
            )
            if resp.status_code == 200:
                svg_bytes = resp.content
                break
            if resp.status_code == 404:
                return None
        except requests.RequestException:
            time.sleep(0.6 * (attempt + 1))
    if not svg_bytes:
        return None

    return rasterize_svg_bytes(svg_bytes, tint_rgb)


def rasterize_svg_bytes(
    svg_bytes: bytes, tint_rgb: tuple[int, int, int]
) -> Image.Image | None:
    """SVGバイト列をアンチエイリアス付きの単色ティントRGBA画像に変換する."""
    try:
        proc = subprocess.run(
            [
                "rsvg-convert",
                "-w",
                str(ICON_RENDER_SIZE),
                "-h",
                str(ICON_RENDER_SIZE),
                "--keep-aspect-ratio",
            ],
            input=svg_bytes,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=15,
            check=True,
        )
    except (subprocess.SubprocessError, FileNotFoundError):
        return None

    rgba = Image.open(io.BytesIO(proc.stdout)).convert("RGBA")
    # 正方形キャンバス中央に配置
    canvas = Image.new("RGBA", (ICON_RENDER_SIZE, ICON_RENDER_SIZE), (0, 0, 0, 0))
    ox = (ICON_RENDER_SIZE - rgba.width) // 2
    oy = (ICON_RENDER_SIZE - rgba.height) // 2
    canvas.paste(rgba, (ox, oy), rgba)

    # 単色黒のアルファマスクを抽出し（万一白背景が含まれていても透過化）、指定色で着色
    r_ch, g_ch, b_ch, a_ch = canvas.split()
    min_rgb = Image.eval(
        Image.merge("RGB", (r_ch, g_ch, b_ch)).convert("L"), lambda v: 255 - v
    )
    # 通常のLawnicons（黒線+透過背景）は a_ch そのまま、白塗り要素があれば減衰
    alpha_pixels = a_ch.load()
    inv_pixels = min_rgb.load()
    eff_alpha = Image.new("L", canvas.size)
    eff_pixels = eff_alpha.load()
    for y in range(canvas.height):
        for x in range(canvas.width):
            a_val = alpha_pixels[x, y]
            if a_val == 0:
                eff_pixels[x, y] = 0
            else:
                eff_pixels[x, y] = (a_val * inv_pixels[x, y]) // 255

    colored = Image.new("RGBA", canvas.size, (*tint_rgb, 255))
    colored.putalpha(eff_alpha)
    return colored.resize((ICON_DISPLAY_SIZE, ICON_DISPLAY_SIZE), Image.Resampling.LANCZOS)


def load_font(size: int, bold: bool = False) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    """日本語・英数字対応のNotoフォントを優先ロードする."""
    candidates = (
        [
            "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc",
            "/usr/share/fonts/truetype/noto/NotoSansCJK-Bold.ttc",
            "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        ]
        if bold
        else [
            "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
            "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
            "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        ]
    )
    for path in candidates:
        if os.path.exists(path):
            try:
                return ImageFont.truetype(path, size=size)
            except OSError:
                continue
    return ImageFont.load_default()


def wrap_label_lines(
    draw: ImageDraw.ImageDraw,
    text: str,
    font: ImageFont.ImageFont,
    max_width: int,
    max_lines: int = 2,
) -> list[str]:
    """文字単位で計測して最大2行に折り返し、超過時は末尾を…で省略する."""
    if draw.textlength(text, font=font) <= max_width:
        return [text]

    lines: list[str] = []
    current = ""
    chars = list(text)
    idx = 0
    while idx < len(chars):
        ch = chars[idx]
        candidate = current + ch
        if draw.textlength(candidate, font=font) <= max_width:
            current = candidate
            idx += 1
        else:
            if not current:
                current = ch
                idx += 1
            if len(lines) == max_lines - 1:
                # 最終行：残りを省略記号付きで収める
                trimmed = current
                while trimmed and draw.textlength(trimmed + "…", font=font) > max_width:
                    trimmed = trimmed[:-1]
                lines.append((trimmed or current[:1]) + "…")
                return lines
            lines.append(current.strip())
            current = ""
    if current:
        lines.append(current.strip())
    return lines[:max_lines]


def draw_placeholder_icon(tint_rgb: tuple[int, int, int]) -> Image.Image:
    """SVG取得失敗時のフォールバックアイコン."""
    img = Image.new("RGBA", (ICON_DISPLAY_SIZE, ICON_DISPLAY_SIZE), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    pad = 14
    d.rounded_rectangle(
        [pad, pad, ICON_DISPLAY_SIZE - pad, ICON_DISPLAY_SIZE - pad],
        radius=18,
        outline=(*tint_rgb, 180),
        width=4,
    )
    return img


def render_tile_pages(
    items: list[IconAddition],
    icon_images: dict[str, Image.Image | None],
    old_sha: str,
    new_sha: str,
    is_preview: bool = False,
) -> list[tuple[str, bytes]]:
    """追加アイコンを最大 MAX_ICONS_PER_IMAGE 件ずつのPNGタイル画像リストに描画する."""
    if not items:
        return []

    font_header = load_font(22, bold=True)
    font_sub = load_font(14, bold=False)
    font_name = load_font(15, bold=True)
    font_id = load_font(11, bold=False)
    font_badge = load_font(10, bold=True)

    chunks = [
        items[i : i + MAX_ICONS_PER_IMAGE]
        for i in range(0, len(items), MAX_ICONS_PER_IMAGE)
    ]
    total_pages = len(chunks)
    results: list[tuple[str, bytes]] = []

    for page_idx, chunk in enumerate(chunks, start=1):
        cols = min(MAX_COLUMNS, max(2, len(chunk)))
        rows = (len(chunk) + cols - 1) // cols

        width = OUTER_PAD * 2 + cols * TILE_W + (cols - 1) * TILE_GAP
        # ヘッダー文字が切れないよう最小幅を確保
        width = max(width, 520)
        grid_w = cols * TILE_W + (cols - 1) * TILE_GAP
        grid_x0 = (width - grid_w) // 2
        height = OUTER_PAD * 2 + HEADER_H + rows * TILE_H + (rows - 1) * TILE_GAP

        img = Image.new("RGBA", (width, height), BG_COLOR)
        draw = ImageDraw.Draw(img)

        # ヘッダー描画
        title_prefix = "Lawnicons Nightly (Preview)" if is_preview else "Lawnicons Nightly"
        draw.text((OUTER_PAD, OUTER_PAD), title_prefix, font=font_header, fill=TEXT_PRIMARY)

        page_note = f"  •  Page {page_idx}/{total_pages}" if total_pages > 1 else ""
        subtitle = f"{old_sha[:7]} → {new_sha[:7]}  •  +{len(items)} items{page_note}"
        draw.text((OUTER_PAD, OUTER_PAD + 32), subtitle, font=font_sub, fill=TEXT_MUTED)

        # 各タイル描画
        for i, item in enumerate(chunk):
            r = i // cols
            c = i % cols
            x0 = grid_x0 + c * (TILE_W + TILE_GAP)
            y0 = OUTER_PAD + HEADER_H + r * (TILE_H + TILE_GAP)
            x1 = x0 + TILE_W
            y1 = y0 + TILE_H

            card_bg = CARD_BG_NEW if item.is_new_svg else CARD_BG_LINK
            card_border = CARD_BORDER_NEW if item.is_new_svg else CARD_BORDER_LINK
            draw.rounded_rectangle(
                [x0, y0, x1, y1],
                radius=16,
                fill=card_bg,
                outline=card_border,
                width=2,
            )

            # LINKバッジ（既存アイコンへの新規リンク時のみ右上に表示）
            if not item.is_new_svg:
                badge_text = "LINK"
                bw = int(draw.textlength(badge_text, font=font_badge)) + 12
                draw.rounded_rectangle(
                    [x1 - bw - 10, y0 + 10, x1 - 10, y0 + 26],
                    radius=6,
                    fill=(37, 56, 88, 255),
                )
                draw.text(
                    (x1 - bw - 4, y0 + 11),
                    badge_text,
                    font=font_badge,
                    fill=ACCENT_BLUE,
                )

            # アイコン貼り付け
            tint = ICON_TINT_NEW if item.is_new_svg else ICON_TINT_LINK
            icon_img = icon_images.get(item.drawable) or draw_placeholder_icon(tint)
            ix = x0 + (TILE_W - ICON_DISPLAY_SIZE) // 2
            iy = y0 + 22
            img.paste(icon_img, (ix, iy), icon_img)

            # アプリ名（最大2行、中央揃え）
            max_text_w = TILE_W - 24
            lines = wrap_label_lines(draw, item.primary_label, font_name, max_text_w, max_lines=2)
            text_y = y0 + 122
            for line in lines:
                lw = draw.textlength(line, font=font_name)
                draw.text(
                    (x0 + (TILE_W - lw) / 2, text_y),
                    line,
                    font=font_name,
                    fill=TEXT_PRIMARY,
                )
                text_y += 20

            # drawable ID（下部控えめ表示）
            id_lines = wrap_label_lines(draw, item.drawable, font_id, max_text_w, max_lines=1)
            id_str = id_lines[0]
            iw = draw.textlength(id_str, font=font_id)
            draw.text(
                (x0 + (TILE_W - iw) / 2, y1 - 24),
                id_str,
                font=font_id,
                fill=TEXT_MUTED,
            )

        buf = io.BytesIO()
        img.convert("RGB").save(buf, format="PNG", optimize=True)
        results.append((f"lawnicons_nightly_p{page_idx}.png", buf.getvalue()))

    return results


def chunk_text_lines(lines: Iterable[str], max_chars: int = 3500) -> list[str]:
    """Discord Embedのdescription文字数上限（4096字）を超えないよう安全に分割する."""
    chunks: list[str] = []
    buf: list[str] = []
    size = 0
    for line in lines:
        add_len = len(line) + 1
        if buf and size + add_len > max_chars:
            chunks.append("\n".join(buf))
            buf = [line]
            size = add_len
        else:
            buf.append(line)
            size += add_len
    if buf:
        chunks.append("\n".join(buf))
    return chunks


def post_discord_webhook(
    webhook_url: str,
    payload: dict,
    files: list[tuple[str, bytes]] | None = None,
) -> None:
    """Discord Webhook へ JSON + 画像添付を送信する（レート制限429リトライ対応）."""
    for attempt in range(4):
        if files:
            multipart = [
                ("payload_json", (None, json.dumps(payload, ensure_ascii=False), "application/json")),
            ]
            for idx, (fname, data) in enumerate(files):
                multipart.append((f"files[{idx}]", (fname, data, "image/png")))
            resp = requests.post(webhook_url, files=multipart, timeout=45)
        else:
            resp = requests.post(webhook_url, json=payload, timeout=30)

        if resp.status_code in (200, 204):
            return
        if resp.status_code == 429:
            retry_after = float(resp.json().get("retry_after", 2.0))
            time.sleep(retry_after + 0.5)
            continue
        raise RuntimeError(
            f"Discord Webhook送信エラー (HTTP {resp.status_code}): {resp.text[:400]}"
        )
    raise RuntimeError("Discord Webhookのレート制限リトライ上限に達しました。")


def send_discord_notifications(
    webhook_url: str,
    nightly_info: dict,
    old_sha: str,
    new_icons: list[IconAddition],
    new_links: list[IconAddition],
    pages: list[tuple[str, bytes]],
    is_preview: bool = False,
) -> None:
    """追加アイコン一覧とPNGタイル画像をDiscordへ送信する."""
    new_sha = nightly_info["sha"]
    compare_url = f"https://github.com/{UPSTREAM_REPO}/compare/{old_sha[:12]}...{new_sha[:12]}"

    lines: list[str] = []
    if is_preview:
        lines.append("> **初回・テスト実行プレビュー**（次回以降は新しいNightly更新時のみ通知されます）\n")

    meta_links = [
        f"[Nightlyリリース]({nightly_info['release_url']})",
        f"[差分 ({old_sha[:7]}...{new_sha[:7]})]({compare_url})",
    ]
    if nightly_info.get("apk_url"):
        meta_links.append(f"[APKダウンロード]({nightly_info['apk_url']})")
    lines.append(" • ".join(meta_links) + "\n")

    if new_icons:
        total_new_apps = sum(len(x.app_names) for x in new_icons)
        lines.append(f"**新規追加アイコン（{len(new_icons)}種 / {total_new_apps}アプリ）**")
        for item in new_icons:
            apps_str = ", ".join(item.app_names)
            lines.append(f"• **{apps_str}** (`{item.drawable}`)")

    if new_links:
        if new_icons:
            lines.append("")
        total_linked_apps = sum(len(x.app_names) for x in new_links)
        lines.append(f"**既存アイコンへの新規リンク追加（{total_linked_apps}アプリ）**")
        for item in new_links:
            apps_str = ", ".join(item.app_names)
            lines.append(f"• {apps_str} → `{item.drawable}`")

    desc_chunks = chunk_text_lines(lines, max_chars=3500)
    title_prefix = "[Preview] " if is_preview else ""
    base_title = (
        f"{title_prefix}Lawnicons Nightly 更新 "
        f"(+{len(new_icons)} アイコン / +{sum(len(x.app_names) for x in new_links)} リンク)"
    )

    # 1通目にテキストEmbed（長い場合は分割）を送り、画像ページを添付
    first_images = pages[:4]
    embeds = [
        {
            "title": base_title if idx == 0 else f"{base_title} (続き {idx + 1})",
            "url": nightly_info["release_url"],
            "description": chunk,
            "color": 0x86EFAC if new_icons else 0x93C5FD,
        }
        for idx, chunk in enumerate(desc_chunks[:2])
    ]
    for img_name, _ in first_images[:1]:
        embeds[0]["image"] = {"url": f"attachment://{img_name}"}

    post_discord_webhook(webhook_url, {"embeds": embeds}, files=first_images)

    # テキストの残りと5ページ目以降の画像を順番に送信
    for extra_idx, chunk in enumerate(desc_chunks[2:], start=3):
        time.sleep(1.0)
        post_discord_webhook(
            webhook_url,
            {
                "embeds": [
                    {
                        "title": f"{base_title} (続き {extra_idx})",
                        "description": chunk,
                        "color": 0x86EFAC,
                    }
                ]
            },
        )

    for offset in range(4, len(pages), 4):
        time.sleep(1.0)
        batch = pages[offset : offset + 4]
        post_discord_webhook(
            webhook_url,
            {"content": f"**アイコン一覧タイル画像 ({offset + 1}〜{offset + len(batch)}枚目)**"},
            files=batch,
        )


def save_state_sha(state_file: Path, sha: str) -> None:
    state_file.parent.mkdir(parents=True, exist_ok=True)
    state_file.write_text(sha.strip() + "\n", encoding="utf-8")


def main() -> int:
    webhook_url = os.environ.get("DISCORD_WEBHOOK_URL", "").strip()
    if not webhook_url:
        print(
            "エラー: 環境変数 DISCORD_WEBHOOK_URL が設定されていません。"
            "GitHubリポジトリの Settings > Secrets and variables > Actions に登録してください。",
            file=sys.stderr,
        )
        return 1

    state_file = Path(os.environ.get("STATE_FILE", "state/last_nightly_sha.txt"))
    force_preview = os.environ.get("FORCE_PREVIEW", "false").lower() == "true"
    event_name = os.environ.get("EVENT_NAME", "")
    preview_commits = int(os.environ.get("PREVIEW_COMMITS", "15") or "0")

    session = build_session()
    nightly = get_nightly_info(session)
    new_sha = nightly["sha"]
    print(f"現在の Nightly SHA: {new_sha}")

    old_sha = state_file.read_text(encoding="utf-8").strip() if state_file.exists() else ""
    is_preview = False

    if force_preview:
        lookback = max(1, preview_commits or 15)
        old_sha = get_lookback_sha(session, new_sha, lookback) or ""
        is_preview = True
        print(f"強制プレビューモード: {lookback}コミット前 ({old_sha[:7]}) と比較します。")
    elif not old_sha:
        if event_name == "workflow_dispatch" and preview_commits > 0:
            old_sha = get_lookback_sha(session, new_sha, preview_commits) or ""
            is_preview = True
            print(f"初回手動実行: 直近{preview_commits}コミット前 ({old_sha[:7]}) との差分をプレビューします。")
        else:
            save_state_sha(state_file, new_sha)
            post_discord_webhook(
                webhook_url,
                {
                    "embeds": [
                        {
                            "title": "Lawnicons Nightly 監視を開始しました",
                            "url": nightly["release_url"],
                            "description": (
                                f"基準コミット `{new_sha[:7]}` を記録しました。\n"
                                "次回のNightlyリリース更新から、追加されたアイコン画像とアプリ名を通知します。"
                            ),
                            "color": 0x86EFAC,
                        }
                    ]
                },
            )
            print("基準SHAを初期化し、開始通知を送信しました。")
            return 0
    elif old_sha == new_sha:
        print(f"Nightlyリリースに更新はありません ({new_sha[:7]})。")
        return 0

    new_xml = fetch_appfilter_xml(session, new_sha)
    if not new_xml:
        raise RuntimeError(f"最新SHA ({new_sha[:7]}) の appfilter.xml を取得できませんでした。")

    old_xml = fetch_appfilter_xml(session, old_sha) if old_sha else None
    if not old_xml:
        # ブランチのforce-push等で古いSHAが消えていた場合のフォールバック
        fallback_sha = get_lookback_sha(session, new_sha, 15)
        old_xml = fetch_appfilter_xml(session, fallback_sha) if fallback_sha else None
        if not old_xml:
            save_state_sha(state_file, new_sha)
            print("比較元 appfilter.xml が取得できなかったため、現在のSHAで基準を更新しました。")
            return 0
        old_sha = fallback_sha

    new_icons, new_links = diff_appfilter(old_xml, new_xml)
    print(f"差分抽出結果: 新規アイコン={len(new_icons)}種, 新規リンク={len(new_links)}種")

    if not new_icons and not new_links:
        save_state_sha(state_file, new_sha)
        if is_preview:
            post_discord_webhook(
                webhook_url,
                {
                    "embeds": [
                        {
                            "title": "[Preview] Lawnicons Nightly 動作確認OK",
                            "url": nightly["release_url"],
                            "description": (
                                f"直近の比較範囲 (`{old_sha[:7]}...{new_sha[:7]}`) にアイコン追加はありませんでしたが、"
                                f"Webhook連携と基準コミット (`{new_sha[:7]}`) の保存は正常に完了しました。"
                            ),
                            "color": 0x86EFAC,
                        }
                    ]
                },
            )
        else:
            print("コードまたは依存関係のみの更新でアイコン追加がないため、通知をスキップしてSHAを更新します。")
        return 0

    # 新規アイコンがある場合は新規アイコンをタイル画像化（リンク追加のみの場合はリンク対象アイコンを画像化）
    grid_targets = new_icons if new_icons else new_links

    icon_images: dict[str, Image.Image | None] = {}
    with ThreadPoolExecutor(max_workers=8) as pool:
        futures = {
            item.drawable: pool.submit(
                fetch_and_rasterize_svg,
                new_sha,
                item.drawable,
                ICON_TINT_NEW if item.is_new_svg else ICON_TINT_LINK,
            )
            for item in grid_targets
        }
        for drawable, fut in futures.items():
            icon_images[drawable] = fut.result()

    pages = render_tile_pages(
        grid_targets,
        icon_images=icon_images,
        old_sha=old_sha,
        new_sha=new_sha,
        is_preview=is_preview,
    )

    send_discord_notifications(
        webhook_url=webhook_url,
        nightly_info=nightly,
        old_sha=old_sha,
        new_icons=new_icons,
        new_links=new_links,
        pages=pages,
        is_preview=is_preview,
    )

    save_state_sha(state_file, new_sha)
    print(f"Discordへの通知が完了し、基準SHAを {new_sha[:7]} に更新しました。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
