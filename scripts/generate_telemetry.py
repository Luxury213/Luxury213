#!/usr/bin/env python3
"""Generate minimalist, data-driven arcade telemetry SVGs from live GitHub metrics."""

from __future__ import annotations

import argparse
import concurrent.futures
import datetime
import html
import json
import os
import re
import subprocess
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path

UTC_MINUS_5 = datetime.timezone(datetime.timedelta(hours=-5))

EXCLUDED_LANGS = {
    "Jupyter Notebook",
    "CMake",
    "Dockerfile",
    "Makefile",
    "PowerShell",
    "Shell",
    "Batchfile",
}

LANG_COLORS = {
    "Python": "#38bdf8",
    "TypeScript": "#3178c6",
    "Dart": "#00b4ab",
    "HTML / CSS": "#f97316",
    "JavaScript": "#facc15",
    "Java": "#f43f5e",
    "C / C++": "#a78bfa",
    "GDScript": "#478cbf",
    "Rust": "#dea584",
    "C/C++ & Other": "#a78bfa",
    "Other": "#8b949e",
}

SANS_FONT = "-apple-system, BlinkMacSystemFont, 'Segoe UI', Helvetica, Arial, sans-serif"
MONO_FONT = "ui-monospace, SFMono-Regular, Menlo, Consolas, monospace"


def resolve_token() -> str | None:
    """Resolve a GitHub token from environment or local gh CLI."""
    token = os.environ.get("GH_PAT") or os.environ.get("GITHUB_TOKEN")
    if token:
        return token.strip()
    try:
        out = subprocess.check_output(
            ["gh", "auth", "token"], stderr=subprocess.DEVNULL
        ).decode("utf-8")
        return out.strip() or None
    except Exception:
        return None


def http_get_text(url: str, token: str | None = None, accept: str | None = None) -> str:
    """Fetch URL content as UTF-8 text."""
    headers = {"User-Agent": "Luxury213-Telemetry-Generator/1.0"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if accept:
        headers["Accept"] = accept
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=20) as resp:
        return resp.read().decode("utf-8", errors="replace")


def http_get_json(url: str, token: str | None = None):
    """Fetch and parse JSON from GitHub REST API."""
    text = http_get_text(url, token=token, accept="application/vnd.github+json")
    return json.loads(text)


def fetch_contribution_metrics(user: str) -> dict:
    """Parse GitHub's public contributions calendar for activity metrics."""
    url = f"https://github.com/users/{user}/contributions"
    page_html = http_get_text(url)

    today_iso = datetime.datetime.now(UTC_MINUS_5).date().isoformat()

    # Map tooltip ID -> contribution count
    tooltip_counts: dict[str, int] = {}
    for open_tag, body in re.findall(
        r"(<tool-tip\b[^>]*>)(.*?)</tool-tip>", page_html, flags=re.DOTALL | re.IGNORECASE
    ):
        for_match = re.search(r'\bfor="([^"]+)"', open_tag)
        if not for_match:
            continue
        tip_id = for_match.group(1)
        cnt_match = re.search(r"(\d+)\s+contribution", body)
        tooltip_counts[tip_id] = int(cnt_match.group(1)) if cnt_match else 0

    # Parse <td> cells without assuming attribute order
    daily: dict[str, int] = {}
    for td_tag in re.findall(r"<td\b[^>]*>", page_html, flags=re.IGNORECASE):
        date_m = re.search(r'\bdata-date="([^"]+)"', td_tag)
        if not date_m:
            continue
        date_str = date_m.group(1)
        if date_str > today_iso:
            continue
        id_m = re.search(r'\bid="([^"]+)"', td_tag)
        lvl_m = re.search(r'\bdata-level="(\d+)"', td_tag)
        if id_m and id_m.group(1) in tooltip_counts:
            count = tooltip_counts[id_m.group(1)]
        elif lvl_m:
            # Fallback if tooltip was missing
            level = int(lvl_m.group(1))
            count = level
        else:
            count = 0
        daily[date_str] = count

    sorted_days = sorted(daily.items(), key=lambda kv: kv[0])[-365:]

    header_m = re.search(r"([\d,]+)\s+contributions\s+in\s+the\s+last\s+year", page_html)
    if header_m:
        total_contributions = int(header_m.group(1).replace(",", ""))
    else:
        total_contributions = sum(c for _, c in sorted_days)

    active_days = sum(1 for _, c in sorted_days if c > 0)

    longest_streak = 0
    current_streak = 0
    for _, c in sorted_days:
        if c > 0:
            current_streak += 1
            if current_streak > longest_streak:
                longest_streak = current_streak
        else:
            current_streak = 0

    monthly_map: dict[str, int] = {}
    for date_str, c in sorted_days:
        ym = date_str[:7]
        monthly_map[ym] = monthly_map.get(ym, 0) + c

    monthly_items = sorted(monthly_map.items(), key=lambda kv: kv[0])[-12:]
    monthly = []
    for ym, cnt in monthly_items:
        year, month = map(int, ym.split("-"))
        abbr = datetime.date(year, month, 1).strftime("%b")
        monthly.append((abbr, ym, cnt))

    if monthly:
        peak_abbr, _, peak_count = max(monthly, key=lambda item: item[2])
    else:
        peak_abbr, peak_count = "N/A", 0

    return {
        "total_contributions": total_contributions,
        "active_days": active_days,
        "longest_streak": longest_streak,
        "monthly": monthly,
        "peak_month_abbr": peak_abbr,
        "peak_month_count": peak_count,
    }


def fetch_language_share(user: str, non_fork_repos: list[dict], token: str | None) -> list[dict]:
    """Aggregate real codebase language distribution across non-fork owned repos."""
    targets = [r for r in non_fork_repos if r.get("name", "").lower() != user.lower()]
    totals: dict[str, int] = {}

    def fetch_repo_langs(repo: dict) -> dict[str, int]:
        try:
            return http_get_json(repo["languages_url"], token=token)
        except Exception:
            return {}

    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        for langs in pool.map(fetch_repo_langs, targets):
            for lang, byte_count in langs.items():
                if lang in EXCLUDED_LANGS:
                    continue
                if lang in ("HTML", "CSS"):
                    norm = "HTML / CSS"
                elif lang in ("C", "C++"):
                    norm = "C / C++"
                else:
                    norm = lang
                totals[norm] = totals.get(norm, 0) + int(byte_count)

    sorted_langs = sorted(totals.items(), key=lambda kv: kv[1], reverse=True)
    if not sorted_langs:
        return [{"name": "Python", "bytes": 1, "pct": 100.0, "color": LANG_COLORS["Python"]}]

    if len(sorted_langs) > 6:
        top = sorted_langs[:5]
        rest = sorted_langs[5:]
        rest_bytes = sum(b for _, b in rest)
        top_names = {n for n, _ in top}
        other_label = "C/C++ & Other" if "C / C++" not in top_names and any(n == "C / C++" for n, _ in rest) else "Other"
        combined = top + [(other_label, rest_bytes)]
    else:
        combined = sorted_langs

    grand_total = sum(b for _, b in combined) or 1
    result = []
    for name, byte_val in combined:
        pct = round(byte_val * 100.0 / grand_total, 1)
        result.append(
            {
                "name": name,
                "bytes": byte_val,
                "pct": pct,
                "color": LANG_COLORS.get(name, "#8b949e"),
            }
        )
    return result


def fetch_commit_rhythm(user: str, non_fork_repos: list[dict], token: str | None) -> dict:
    """Calculate Day (06h-18h) vs Night (18h-06h) commit ratio in UTC-5."""
    targets = non_fork_repos[:22]
    day_commits = 0
    night_commits = 0

    def fetch_repo_commits(repo: dict) -> list[dict]:
        name = repo["name"]
        url = f"https://api.github.com/repos/{user}/{name}/commits?author={user}&per_page=35"
        try:
            data = http_get_json(url, token=token)
            return data if isinstance(data, list) else []
        except Exception:
            return []

    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        for commits in pool.map(fetch_repo_commits, targets):
            for item in commits:
                date_str = ((item.get("commit") or {}).get("author") or {}).get("date")
                if not date_str:
                    continue
                try:
                    dt = datetime.datetime.fromisoformat(date_str.replace("Z", "+00:00")).astimezone(
                        UTC_MINUS_5
                    )
                    if 6 <= dt.hour < 18:
                        day_commits += 1
                    else:
                        night_commits += 1
                except Exception:
                    continue

    total = day_commits + night_commits
    if total == 0:
        day_pct, night_pct = 50, 50
    else:
        day_pct = round(day_commits * 100 / total)
        night_pct = 100 - day_pct

    return {
        "day_commits": day_commits,
        "night_commits": night_commits,
        "day_pct": day_pct,
        "night_pct": night_pct,
    }


def render_hero_pong_svg(rhythm: dict) -> str:
    """Render minimalist Hero + Pong Day/Night Commit Rhythm SVG."""
    day_pct = rhythm["day_pct"]
    night_pct = rhythm["night_pct"]
    day_c = rhythm["day_commits"]
    night_c = rhythm["night_commits"]

    h_l = round(20 + 20 * (day_pct / 100.0))
    h_r = round(20 + 20 * (night_pct / 100.0))

    # Mathematically locked paddle positions so ball bounces dead-center on inner faces
    l_centers = [46, 59, 72, 59, 46]
    r_centers = [61, 76, 60, 44, 61]
    l_y_vals = ";".join(f"{c - h_l / 2:.1f}" for c in l_centers)
    r_y_vals = ";".join(f"{c - h_r / 2:.1f}" for c in r_centers)

    pills = [
        ("Python", 32, 68, "#38bdf8"),
        ("PyTorch", 106, 74, "#f97316"),
        ("OpenCV", 186, 70, "#3fb950"),
        ("FastAPI", 262, 74, "#14b8a6"),
        ("TypeScript", 342, 92, "#3178c6"),
        ("C/C++", 440, 60, "#a78bfa"),
    ]
    pills_svg = []
    for label, px, pw, dot_color in pills:
        pills_svg.append(
            f'  <g transform="translate({px}, 128)">\n'
            f'    <rect width="{pw}" height="24" rx="6" fill="#161b22" stroke="#30363d"/>\n'
            f'    <circle cx="13" cy="12" r="2.8" fill="{dot_color}"/>\n'
            f'    <text x="22" y="16" font-family="{MONO_FONT}" font-size="11" fill="#c9d1d9">{html.escape(label)}</text>\n'
            f"  </g>"
        )

    caption = html.escape(f"06h\u201318h ({day_c}c)  \u00b7  18h\u201306h ({night_c}c)")

    return f"""<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 850 184" width="850" height="184" role="img" aria-label="Luis De Avila - Backend, Applied AI &amp; Computer Vision">
  <rect x="0.5" y="0.5" width="849" height="183" rx="12" fill="#0d1117" stroke="#21262d"/>
  <line x1="542" y1="22" x2="542" y2="162" stroke="#21262d"/>

  <!-- Left Column: Minimalist Identity -->
  <circle cx="37" cy="36" r="3.2" fill="#3fb950">
    <animate attributeName="opacity" values="1;0.35;1" dur="2.6s" repeatCount="indefinite"/>
  </circle>
  <text x="48" y="40" font-family="{MONO_FONT}" font-size="11" fill="#8b949e">CALI, COLOMBIA \u00b7 SYSTEMS ENGINEERING (USC)</text>

  <text x="32" y="78" font-family="{SANS_FONT}" font-size="29" font-weight="700" fill="#f0f6fc">Luis De \u00c1vila</text>
  <text x="236" y="78" font-family="{MONO_FONT}" font-size="13.5" fill="#8b949e">@Luxury213</text>
  <text x="32" y="106" font-family="{SANS_FONT}" font-size="14.5" font-weight="500" fill="#38bdf8">Backend, Applied AI &amp; Computer Vision</text>

{chr(10).join(pills_svg)}

  <!-- Right Column: Functional Pong Commit Rhythm -->
  <text x="564" y="32" font-family="{MONO_FONT}" font-size="10.5" fill="#8b949e" letter-spacing="0.6">PONG \u00b7 COMMIT RHYTHM</text>
  <text x="822" y="32" text-anchor="end" font-family="{MONO_FONT}" font-size="10.5" fill="#6e7681">UTC-5</text>

  <g transform="translate(564, 40)">
    <rect width="258" height="106" rx="8" fill="#090d13" stroke="#21262d"/>
    <line x1="129" y1="10" x2="129" y2="96" stroke="#21262d" stroke-width="1.5" stroke-dasharray="4,4"/>

    <text x="64" y="23" text-anchor="middle" font-family="{MONO_FONT}" font-size="11.5" font-weight="700" fill="#38bdf8">DAY {day_pct}%</text>
    <text x="194" y="23" text-anchor="middle" font-family="{MONO_FONT}" font-size="11.5" font-weight="700" fill="#a78bfa">{night_pct}% NIGHT</text>

    <!-- Left Paddle (Day) -->
    <rect x="12" y="30" width="4.5" height="{h_l}" rx="2.25" fill="#38bdf8">
      <animate attributeName="y" values="{l_y_vals}" keyTimes="0;0.25;0.5;0.75;1" dur="4.4s" repeatCount="indefinite"/>
    </rect>

    <!-- Right Paddle (Night) -->
    <rect x="241.5" y="45" width="4.5" height="{h_r}" rx="2.25" fill="#a78bfa">
      <animate attributeName="y" values="{r_y_vals}" keyTimes="0;0.25;0.5;0.75;1" dur="4.4s" repeatCount="indefinite"/>
    </rect>

    <!-- Synchronized Ball -->
    <circle cx="20.3" cy="46" r="3.8" fill="#f0f6fc">
      <animate attributeName="cx" values="20.3;237.7;20.3;237.7;20.3" keyTimes="0;0.25;0.5;0.75;1" dur="4.4s" repeatCount="indefinite"/>
      <animate attributeName="cy" values="46;76;72;44;46" keyTimes="0;0.25;0.5;0.75;1" dur="4.4s" repeatCount="indefinite"/>
    </circle>
  </g>

  <text x="693" y="163" text-anchor="middle" font-family="{MONO_FONT}" font-size="10" fill="#8b949e">{caption}</text>
</svg>
"""


def render_telemetry_arcade_svg(langs: list[dict], contrib: dict, repo_count: int, public_repos: int) -> str:
    """Render Pac-Man Language Share + Breakout 12-Month Activity SVG."""
    # Build cumulative buckets for Pac-Man pellets & bottom proportional bar
    total_pct = sum(item["pct"] for item in langs) or 100.0
    cum_ranges: list[tuple[float, float, str]] = []
    acc = 0.0
    for item in langs:
        share = item["pct"] / total_pct
        cum_ranges.append((acc, acc + share, item["color"]))
        acc += share

    # Bottom proportional rail bar (x=36..382, width=346)
    rail_segments = []
    rail_x = 36.0
    rail_total_w = 346.0
    for idx, item in enumerate(langs):
        seg_w = (rail_total_w - (rail_x - 36.0)) if idx == len(langs) - 1 else round(rail_total_w * (item["pct"] / total_pct), 2)
        if seg_w <= 0:
            continue
        rail_segments.append(
            f'    <rect x="{rail_x:.2f}" y="75" width="{seg_w:.2f}" height="3" fill="{item["color"]}"/>'
        )
        rail_x += seg_w

    # 24 pellets along cy=60 from x=44 to x=377.5 (step=14.5)
    pellets = []
    for i in range(24):
        pos = (i + 0.5) / 24.0
        pellet_color = cum_ranges[-1][2]
        for lo, hi, col in cum_ranges:
            if lo <= pos <= hi + 1e-9:
                pellet_color = col
                break
        cx = 44.0 + i * 14.5
        pellets.append(f'    <circle cx="{cx:.1f}" cy="60" r="2.8" fill="{pellet_color}"/>')

    # 2x3 Language Grid
    lang_grid = []
    for idx, item in enumerate(langs[:6]):
        col_i = idx % 2
        row_i = idx // 2
        gx = 24 + col_i * 194
        gy = 108 + row_i * 34
        bar_w = max(3, round(174 * (item["pct"] / 100.0)))
        lang_name = html.escape(item["name"])
        lang_pct = f'{item["pct"]:.1f}%'
        lang_col = item["color"]
        lang_grid.append(
            f'  <g>\n'
            f'    <rect x="{gx}" y="{gy - 7}" width="8" height="8" rx="2" fill="{lang_col}"/>\n'
            f'    <text x="{gx + 14}" y="{gy}" font-family="{SANS_FONT}" font-size="12" fill="#e6edf3">{lang_name}</text>\n'
            f'    <text x="{gx + 174}" y="{gy}" text-anchor="end" font-family="{MONO_FONT}" font-size="11.5" fill="#8b949e">{lang_pct}</text>\n'
            f'    <rect x="{gx}" y="{gy + 7}" width="174" height="3" rx="1.5" fill="#161b22"/>\n'
            f'    <rect x="{gx}" y="{gy + 7}" width="{bar_w}" height="3" rx="1.5" fill="{lang_col}"/>\n'
            f'  </g>'
        )

    # KPI Tiles
    kpis = [
        (456, str(contrib["total_contributions"]), "CONTRIBUTIONS"),
        (550, str(contrib["active_days"]), "ACTIVE DAYS"),
        (644, f'{contrib["longest_streak"]}d', "BEST STREAK"),
        (738, str(public_repos), "PUBLIC REPOS"),
    ]
    kpi_svg = []
    for kx, val, lbl in kpis:
        kpi_svg.append(
            f'  <g>\n'
            f'    <rect x="{kx}" y="42" width="88" height="40" rx="6" fill="#161b22" stroke="#21262d"/>\n'
            f'    <text x="{kx + 44}" y="60" text-anchor="middle" font-family="{SANS_FONT}" font-size="13.5" font-weight="700" fill="#f0f6fc">{html.escape(val)}</text>\n'
            f'    <text x="{kx + 44}" y="75" text-anchor="middle" font-family="{MONO_FONT}" font-size="8.5" fill="#8b949e">{html.escape(lbl)}</text>\n'
            f'  </g>'
        )

    # Breakout Monthly Brick Columns
    brick_colors = ["#0e4429", "#006d32", "#26a641", "#39d353", "#38bdf8"]
    peak_count = max(1, contrib["peak_month_count"])
    monthly_list = contrib["monthly"][-12:]
    bricks_svg = []
    for i, (abbr, _, cnt) in enumerate(monthly_list):
        col_x = 466.0 + i * 29.5
        if cnt == 0:
            bricks_svg.append(
                f'    <rect x="{col_x:.1f}" y="151" width="22" height="3" rx="1" fill="#161b22"/>'
            )
        else:
            n_bricks = max(1, min(5, round(5 * cnt / peak_count)))
            for b in range(n_bricks):
                by = 147 - b * 10
                bcol = brick_colors[b]
                bricks_svg.append(
                    f'    <rect x="{col_x:.1f}" y="{by}" width="22" height="7" rx="1.8" fill="{bcol}"/>'
                )
        bricks_svg.append(
            f'    <text x="{col_x + 11:.1f}" y="191" text-anchor="middle" font-family="{MONO_FONT}" font-size="8.5" fill="#6e7681">{html.escape(abbr)}</text>'
        )

    peak_header = html.escape(f'PEAK {contrib["peak_month_abbr"]} ({contrib["peak_month_count"]})')

    return f"""<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 850 212" width="850" height="212" role="img" aria-label="Pac-Man Language Share and Breakout 12-Month Activity">
  <!-- Left Card: Pac-Man Language Share -->
  <rect x="0.5" y="0.5" width="417" height="211" rx="12" fill="#0d1117" stroke="#21262d"/>
  <text x="24" y="30" font-family="{MONO_FONT}" font-size="10.5" fill="#8b949e" letter-spacing="0.6">PAC-MAN \u00b7 LANGUAGE SHARE</text>
  <text x="394" y="30" text-anchor="end" font-family="{MONO_FONT}" font-size="10.5" fill="#6e7681">{repo_count} REPOS</text>

  <g>
    <rect x="24" y="44" width="370" height="38" rx="8" fill="#090d13" stroke="#21262d"/>
{chr(10).join(rail_segments)}
{chr(10).join(pellets)}
    <g>
      <circle cx="0" cy="60" r="7.5" fill="#facc15"/>
      <polygon points="0,60 8,54 8,66" fill="#090d13">
        <animate attributeName="points" values="0,60 8,54 8,66; 0,60 8,59.5 8,60.5; 0,60 8,54 8,66" dur="0.35s" repeatCount="indefinite"/>
      </polygon>
      <animateTransform attributeName="transform" type="translate" from="38 0" to="380 0" dur="7.5s" repeatCount="indefinite"/>
    </g>
  </g>

{chr(10).join(lang_grid)}

  <!-- Right Card: Breakout 12-Month Activity -->
  <rect x="432.5" y="0.5" width="417" height="211" rx="12" fill="#0d1117" stroke="#21262d"/>
  <text x="456" y="30" font-family="{MONO_FONT}" font-size="10.5" fill="#8b949e" letter-spacing="0.6">BREAKOUT \u00b7 12M ACTIVITY</text>
  <text x="826" y="30" text-anchor="end" font-family="{MONO_FONT}" font-size="10.5" fill="#6e7681">{peak_header}</text>

{chr(10).join(kpi_svg)}

  <g>
    <rect x="456" y="92" width="370" height="106" rx="8" fill="#090d13" stroke="#21262d"/>
{chr(10).join(bricks_svg)}
    <!-- Synchronized Breakout Paddle & Ball -->
    <rect x="480" y="174" width="34" height="3.5" rx="1.75" fill="#38bdf8">
      <animate attributeName="x" values="480;538;610;688;750;653;560;513;480" keyTimes="0;0.125;0.25;0.375;0.5;0.625;0.75;0.875;1" dur="6.4s" repeatCount="indefinite"/>
    </rect>
    <circle cx="497" cy="171" r="2.8" fill="#f0f6fc">
      <animate attributeName="cx" values="497;555;627;705;767;670;577;530;497" keyTimes="0;0.125;0.25;0.375;0.5;0.625;0.75;0.875;1" dur="6.4s" repeatCount="indefinite"/>
      <animate attributeName="cy" values="171;157;171;157;171;157;171;157;171" keyTimes="0;0.125;0.25;0.375;0.5;0.625;0.75;0.875;1" dur="6.4s" repeatCount="indefinite"/>
    </circle>
  </g>
</svg>
"""


def main() -> None:
    parser = argparse.ArgumentParser(description="Generate live arcade telemetry SVGs.")
    parser.add_argument("--user", required=True, help="GitHub username")
    parser.add_argument("--out-dir", required=True, help="Output directory for generated SVGs")
    args = parser.parse_args()

    token = resolve_token()
    user_data = http_get_json(f"https://api.github.com/users/{args.user}", token=token)
    repos = http_get_json(
        f"https://api.github.com/users/{args.user}/repos?per_page=100&type=owner&sort=pushed",
        token=token,
    )
    non_fork = [r for r in repos if not r.get("fork")]
    public_repos = int(user_data.get("public_repos", len(non_fork)))

    contrib = fetch_contribution_metrics(args.user)
    langs = fetch_language_share(args.user, non_fork, token)
    rhythm = fetch_commit_rhythm(args.user, non_fork, token)

    hero_svg = render_hero_pong_svg(rhythm)
    telemetry_svg = render_telemetry_arcade_svg(langs, contrib, len(non_fork), public_repos)

    # Validate XML strictly before writing
    ET.fromstring(hero_svg)
    ET.fromstring(telemetry_svg)

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "hero-pong.svg").write_text(hero_svg, encoding="utf-8")
    (out_dir / "telemetry-arcade.svg").write_text(telemetry_svg, encoding="utf-8")

    print(f"User: {args.user} | Public repos: {public_repos} | Non-fork: {len(non_fork)}")
    print(
        f"Contributions: {contrib['total_contributions']} | Active days: {contrib['active_days']} | "
        f"Streak: {contrib['longest_streak']}d | Peak: {contrib['peak_month_abbr']} ({contrib['peak_month_count']})"
    )
    print(
        f"Rhythm (UTC-5): Day {rhythm['day_pct']}% ({rhythm['day_commits']}c) vs "
        f"Night {rhythm['night_pct']}% ({rhythm['night_commits']}c)"
    )
    print("Languages:", ", ".join(f"{l['name']} {l['pct']}%" for l in langs))


if __name__ == "__main__":
    main()
