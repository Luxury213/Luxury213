#!/usr/bin/env python3
"""Build the profile SVGs from GitHub contribution, repository and commit data."""

from __future__ import annotations

import argparse
import calendar
import concurrent.futures
import datetime as dt
import html
from html.parser import HTMLParser
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

API = "https://api.github.com"
CALI = dt.timezone(dt.timedelta(hours=-5))
RHYTHM_DAYS = 90
GITHUB_QUERY = """
query($login: String!, $from: DateTime!, $to: DateTime!) {
  viewer { login }
  user(login: $login) {
    contributionsCollection(from: $from, to: $to) {
      contributionCalendar {
        weeks { contributionDays { date contributionCount } }
      }
    }
  }
}
"""

SANS = "system-ui, -apple-system, 'Segoe UI', Arial, sans-serif"
MONO = "ui-monospace, SFMono-Regular, Consolas, monospace"
THEMES = {
    "light": {
        "bg": "#ffffff", "surface": "#f6f8fa", "line": "#d0d7de",
        "text": "#1f2328", "muted": "#59636e", "blue": "#0969da",
        "purple": "#6639ba", "green": "#1a7f37", "pac": "#9a6700",
        "languages": ("#0969da", "#1a7f37", "#8250df", "#bc4c00", "#bf3989", "#59636e"),
    },
    "dark": {
        "bg": "#0d1117", "surface": "#151b23", "line": "#30363d",
        "text": "#f0f6fc", "muted": "#9198a1", "blue": "#58a6ff",
        "purple": "#bc8cff", "green": "#3fb950", "pac": "#e3b341",
        "languages": ("#58a6ff", "#3fb950", "#bc8cff", "#f0883e", "#f778ba", "#9198a1"),
    },
}


def request(url, token=None, payload=None):
    headers = {"User-Agent": "Luxury213-Profile-Telemetry"}
    if url.startswith(f"{API}/"):
        headers["Accept"] = "application/vnd.github+json"
        if token:
            headers["Authorization"] = f"Bearer {token}"
    if payload is not None:
        headers["Content-Type"] = "application/json"
    body = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(url, data=body, headers=headers)
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=15) as response:
                return response.read().decode("utf-8"), response.headers
        except urllib.error.HTTPError as exc:
            if exc.code not in (500, 502, 503, 504) or attempt == 2:
                raise
        except (urllib.error.URLError, TimeoutError):
            if attempt == 2:
                raise
        time.sleep(attempt + 1)


def api_json(url, token):
    return json.loads(request(url, token)[0])


def api_pages(url, token):
    while url:
        body, headers = request(url, token)
        page = json.loads(body)
        if not isinstance(page, list):
            raise ValueError("Expected a GitHub REST list")
        yield from page
        next_page = re.search(r'<([^>]+)>; rel="next"', headers.get("Link", ""))
        url = next_page[1] if next_page else None


def rest_token(workflow_token):
    if workflow_token:
        return workflow_token
    try:
        result = subprocess.check_output(
            ["gh", "auth", "token"], stderr=subprocess.DEVNULL, timeout=5, text=True,
        )
        return result.strip() or None
    except (OSError, subprocess.SubprocessError):
        return None


class CalendarHTMLParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.cells = {}
        self.tooltips = {}
        self.tooltip_id = None
        self.tooltip_text = []

    def handle_starttag(self, tag, attributes):
        attrs = dict(attributes)
        if tag == "td" and attrs.get("data-date") and attrs.get("id"):
            self.cells[dt.date.fromisoformat(attrs["data-date"])] = attrs["id"]
        if tag == "tool-tip":
            self.tooltip_id = attrs.get("for")
            self.tooltip_text = []

    def handle_data(self, data):
        if self.tooltip_id:
            self.tooltip_text.append(data)

    def handle_endtag(self, tag):
        if tag != "tool-tip" or not self.tooltip_id:
            return
        body = " ".join("".join(self.tooltip_text).split())
        match = re.match(r"^([\d,]+) contributions? on\b", body, re.IGNORECASE)
        if match:
            self.tooltips[self.tooltip_id] = int(match[1].replace(",", ""))
        elif re.match(r"^No contributions? on\b", body, re.IGNORECASE):
            self.tooltips[self.tooltip_id] = 0
        self.tooltip_id = None

    def counts(self):
        return {
            date: self.tooltips[cell_id]
            for date, cell_id in self.cells.items()
            if cell_id in self.tooltips
        }


def github_date(value):
    return dt.datetime.fromisoformat(value.replace("Z", "+00:00"))


def graphql_calendar(user, start, now, token, owner_only=False):
    body, _ = request(
        f"{API}/graphql", token,
        {"query": GITHUB_QUERY, "variables": {
            "login": user, "from": f"{start}T00:00:00Z", "to": now.isoformat(),
        }},
    )
    result = json.loads(body)
    if result.get("errors") or not result.get("data", {}).get("user"):
        raise ValueError("GitHub GraphQL did not return the contribution calendar")
    data = result["data"]
    if owner_only and data["viewer"]["login"].casefold() != user.casefold():
        raise ValueError("GH_PAT must belong to the profile owner")
    weeks = data["user"]["contributionsCollection"]["contributionCalendar"]["weeks"]
    return {
        dt.date.fromisoformat(day["date"]): day["contributionCount"]
        for week in weeks for day in week["contributionDays"]
    }


def public_calendar(user, expected):
    url = f"https://github.com/users/{user}/contributions"

    def read(page_url):
        parser = CalendarHTMLParser()
        parser.feed(request(page_url)[0])
        parser.close()
        return parser.counts()

    counts = read(url)
    # GitHub's default calendar can omit the first day in a leap year.
    for year in sorted({date.year for date in expected if date not in counts}):
        counts.update(read(f"{url}?from={year}-12-31"))
    return counts


def fetch_contribution_metrics(user, now, pat, workflow_token):
    today = now.date()
    month_index = today.year * 12 + today.month - 1
    months = [
        dt.date(index // 12, index % 12 + 1, 1)
        for index in range(month_index - 11, month_index + 1)
    ]
    start = months[0]
    dates = [start + dt.timedelta(days=i) for i in range((today - start).days + 1)]

    def verify(counts):
        if any(type(counts.get(date)) is not int or counts[date] < 0 for date in dates):
            raise ValueError("GitHub contribution calendar is missing exact daily counts")
        return {date: counts[date] for date in dates}

    daily = None
    scope = "Public profile calendar"
    for token, owner_only in ((pat, True), (workflow_token, False)):
        if not token:
            continue
        try:
            daily = verify(graphql_calendar(user, start, now, token, owner_only))
        except (OSError, ValueError, KeyError, TypeError):
            source = "GH_PAT" if owner_only else "the workflow token"
            print(f"Calendar unavailable with {source}; trying public data.", file=sys.stderr)
        else:
            if owner_only:
                scope = "Account calendar"
            break
    if daily is None:
        daily = verify(public_calendar(user, dates))

    monthly = dict.fromkeys(months, 0)
    streak = longest = 0
    for date, count in daily.items():
        monthly[date.replace(day=1)] += count
        streak = streak + 1 if count else 0
        longest = max(longest, streak)
    return {
        "total": sum(monthly.values()),
        "active_days": sum(count > 0 for count in daily.values()),
        "longest_streak": longest,
        "monthly": list(monthly.items()),
        "start": start,
        "end": today,
        "scope": scope,
    }


def fetch_language_share(repos, token):
    def fetch(repo):
        return api_json(f'{API}/repos/{repo["full_name"]}/languages', token)

    totals = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        for languages in pool.map(fetch, repos):
            for name, size in languages.items():
                # Notebook files can contain saved cell outputs alongside source.
                if name != "Jupyter Notebook" and size > 0:
                    totals[name] = totals.get(name, 0) + size

    ranked = sorted(totals.items(), key=lambda item: (-item[1], item[0]))
    if len(ranked) > 6:
        ranked = ranked[:5] + [("Other languages", sum(size for _, size in ranked[5:]))]
    return ranked


def fetch_commit_rhythm(user, repos, token, now):
    end = now.astimezone(CALI).replace(hour=0, minute=0, second=0, microsecond=0)
    start = end - dt.timedelta(days=RHYTHM_DAYS)
    query = urllib.parse.urlencode({
        "author": user, "since": start.astimezone(dt.UTC).isoformat(), "per_page": 100,
    })
    targets = [repo for repo in repos if not repo["pushed_at"] or github_date(repo["pushed_at"]) >= start]

    def fetch(repo):
        try:
            return list(api_pages(f'{API}/repos/{repo["full_name"]}/commits?{query}', token))
        except urllib.error.HTTPError as exc:
            if exc.code != 409:  # A GitHub repository with no commits.
                raise
            return []

    sample = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        for commits in pool.map(fetch, targets):
            for item in commits:
                timestamp = github_date(item["commit"]["committer"]["date"]).astimezone(CALI)
                if start <= timestamp < end:
                    sample[item["sha"]] = timestamp

    day_count = sum(6 <= timestamp.hour < 18 for timestamp in sample.values())
    return {
        "day": day_count, "night": len(sample) - day_count,
        "start": start.date(), "end": (end - dt.timedelta(days=1)).date(),
    }


def date_range(start, end):
    start_label = f"{calendar.month_abbr[start.month]} {start.day}"
    end_label = f"{calendar.month_abbr[end.month]} {end.day}, {end.year}"
    if start.year != end.year:
        start_label += f", {start.year}"
    return f"{start_label} – {end_label}"


def svg(width, height, title, description, content):
    return f"""<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {width} {height}" width="{width}" height="{height}" role="img" aria-labelledby="title description" font-family="{SANS}" font-variant-numeric="tabular-nums">
  <title id="title">{html.escape(title)}</title>
  <desc id="description">{html.escape(description)}</desc>
  <style>
    .still {{ display: none; }}
    @media (prefers-reduced-motion: reduce) {{
      .motion {{ display: none; }}
      .still {{ display: inline; }}
    }}
  </style>
{content}
</svg>
"""


def card(width, height, theme):
    return (
        f'<rect x=".5" y=".5" width="{width - 1}" height="{height - 1}" '
        f'rx="10" fill="{theme["bg"]}" stroke="{theme["line"]}"/>'
    )


def pong_board(rhythm, theme, width):
    day, night = rhythm["day"], rhythm["night"]
    total = day + night
    if total:
        day_percent = round(100 * day / total)
        labels = f"Day {day_percent}% · {day:,}", f"Night {100 - day_percent}% · {night:,}"
    else:
        labels = "Day · 0", "Night · 0"
    chart_width = width - 48
    paddle_width, ball_radius = 5, 4
    left_x, right_x = 11, chart_width - 16
    left_hit = left_x + paddle_width + ball_radius
    right_hit = right_x - ball_radius
    left_centers = (50, 51, 66, 60, 50)
    right_centers = (57, 66, 55, 50, 57)
    times = "0;.25;.5;.75;1"

    def animate(attribute, coordinates):
        values = ";".join(f"{value:g}" for value in coordinates)
        return f'<animate attributeName="{attribute}" values="{values}" keyTimes="{times}" dur="4.8s" repeatCount="indefinite"/>'

    def paddle(x, centers, count, color):
        height = 16 + 18 * count / total if total else 16
        positions = [center - height / 2 for center in centers]
        fill = theme[color] if total else theme["line"]
        rect = f'<rect x="{x}" y="{positions[0]:g}" width="{paddle_width}" height="{height:g}" rx="2.5" fill="{fill}"'
        if not total:
            return f"{rect}/>"
        return f'{rect} class="still"/>{rect} class="motion">{animate("y", positions)}</rect>'

    ball = ""
    if total:
        ball = (
            f'<circle cx="{left_hit}" cy="{left_centers[0]}" r="{ball_radius}" fill="{theme["text"]}" class="still"/>'
            f'<circle cx="{left_hit}" cy="{left_centers[0]}" r="{ball_radius}" fill="{theme["text"]}" class="motion">'
            + animate("cx", (left_hit, right_hit, left_hit, right_hit, left_hit))
            + animate("cy", (left_centers[0], right_centers[1], left_centers[2], right_centers[3], left_centers[4]))
            + "</circle>"
        )
    return f"""  <text x="24" y="27" font-size="16" font-weight="650">Pong · Commit rhythm</text>
  <text x="{width - 24}" y="27" text-anchor="end" font-size="12" fill="{theme['muted']}">UTC−5</text>
  <g transform="translate(24 39)">
    <rect width="{chart_width}" height="88" rx="6" fill="{theme['surface']}" stroke="{theme['line']}"/>
    <line x1="{chart_width / 2:g}" y1="10" x2="{chart_width / 2:g}" y2="78" stroke="{theme['line']}" stroke-dasharray="3 4"/>
    <text x="{chart_width / 4:g}" y="19" text-anchor="middle" font-size="13" font-weight="650" fill="{theme['blue']}">{labels[0]}</text>
    <text x="{chart_width * 3 / 4:g}" y="19" text-anchor="middle" font-size="13" font-weight="650" fill="{theme['purple']}">{labels[1]}</text>
    {paddle(left_x, left_centers, day, 'blue')}
    {paddle(right_x, right_centers, night, 'purple')}
    {ball}
  </g>"""


def render_hero_pong_svg(rhythm, theme, compact):
    width, height = (420, 295) if compact else (850, 152)
    divider = (
        f'<path d="M24 146H396" stroke="{theme["line"]}"/>'
        if compact else f'<path d="M429 21V132" stroke="{theme["line"]}"/>'
    )
    x, y = (0, 148) if compact else (430, 5)
    content = f"""  {card(width, height, theme)}
  {divider}
  <g fill="{theme['text']}">
    <text x="24" y="35" font-size="13" fill="{theme['muted']}">Cali, Colombia · Systems Engineering at USC</text>
    <text x="24" y="70" font-size="30" font-weight="700">Luis De Ávila<tspan dx="9" font-family="{MONO}" font-size="13" font-weight="500" fill="{theme['muted']}">@Luxury213</tspan></text>
    <text x="24" y="97" font-size="16" fill="{theme['blue']}">Backend, Applied AI &amp; Computer Vision</text>
    <text x="24" y="122" font-size="13" fill="{theme['muted']}">Python · PyTorch · OpenCV · FastAPI · TypeScript · C/C++</text>
    <g transform="translate({x} {y})">
{pong_board(rhythm, theme, 420)}
    </g>
  </g>"""
    description = (
        "Cali, Colombia. Systems Engineering at USC. "
        f"{rhythm['day']} day commits (06:00–18:00) and {rhythm['night']} night commits "
        "(18:00–06:00) in UTC−5. "
        f"Public, non-fork default branches, {date_range(rhythm['start'], rhythm['end'])}."
    )
    return svg(width, height, "Luis De Ávila · Backend, Applied AI & Computer Vision", description, content)


def language_chart(languages, repo_count, theme):
    total = sum(size for _, size in languages)
    parts = []
    dots = []
    dot_count = 40
    start = 24
    for index, (name, size) in enumerate(languages):
        color = theme["languages"][index]
        span = 369 * size / total
        parts.append(
            f'<rect x="{start:.4f}" y="73" width="{span:.4f}" height="12" fill="{color}"/>'
        )
        x, y = 24 + index % 2 * 195, 111 + index // 2 * 28
        percent = 100 * size / total
        label = f"{percent:.1f}%" if percent >= 0.1 else "<0.1%"
        spacing = ' textLength="124" lengthAdjust="spacingAndGlyphs"' if len(name) > 18 else ""
        parts.append(
            f'<rect x="{x}" y="{y - 9}" width="9" height="9" rx="2" fill="{color}"/>'
            f'<text x="{x + 16}" y="{y}" font-size="13"{spacing}>{html.escape(name)}</text>'
            f'<text x="{x + 173}" y="{y}" text-anchor="end" font-size="13" fill="{theme["muted"]}">{html.escape(label)}</text>'
        )
        for dot in range(dot_count):
            dot_x = 40 + 8.65 * dot
            sampled_x = 24 + 369 * (dot + 0.5) / dot_count
            if start <= sampled_x < start + span:
                dots.append(f'<circle cx="{dot_x:.2f}" cy="220" r="2.7" fill="{color}"/>')
        start += span

    stats = "\n    ".join(parts)
    if languages:
        status = f"Each dot ≈ {100 / dot_count:g}% of code bytes · notebooks excluded"
        first_x, last_x = 31, 385
        timing = 'keyTimes="0;.90;1" dur="6.6s" repeatCount="indefinite"'
        mouth_open = "M5 -4 A6.5 6.5 0 1 0 5 4 L0 0Z"
        mouth_closed = "M6.4 -.5 A6.5 6.5 0 1 0 6.4 .5 L0 0Z"
        pacman = f"""<rect x="24" y="202" width="369" height="36" rx="6" fill="{theme['surface']}" stroke="{theme['line']}"/>
    <defs>
      <g id="language-dots">{''.join(dots)}</g>
      <clipPath id="uneaten-dots">
        <rect x="{first_x + 5}" y="202" width="369" height="36">
          <animate attributeName="x" values="{first_x + 5};{last_x + 5};{last_x + 5}" {timing}/>
        </rect>
      </clipPath>
    </defs>
    <use class="still" href="#language-dots"/>
    <use class="motion" href="#language-dots" clip-path="url(#uneaten-dots)"/>
    <g transform="translate({first_x} 220)" class="still">
      <path d="{mouth_open}" fill="{theme['pac']}"/>
    </g>
    <g transform="translate({first_x} 220)" class="motion">
      <path d="{mouth_open}" fill="{theme['pac']}">
        <animate attributeName="d" values="{mouth_open};{mouth_closed};{mouth_open}" dur=".36s" repeatCount="indefinite"/>
      </path>
      <animateTransform attributeName="transform" type="translate" values="{first_x} 220;{last_x} 220;{last_x} 220" {timing}/>
    </g>"""
    else:
        status = "No language bytes reported by GitHub"
        pacman = ""
    return f"""  <g fill="{theme['text']}">
    {card(418, 300, theme)}
    <text x="24" y="30" font-size="16" font-weight="650">Languages by code size</text>
    <text x="24" y="52" font-size="13" fill="{theme['muted']}">Code bytes · {repo_count:,} public non-fork repos</text>
    {stats}
    {pacman}
    <text x="24" y="262" font-size="12" fill="{theme['muted']}">{status}</text>
  </g>"""


def monthly_contributions_chart(contrib, theme):
    months = contrib["monthly"]
    peak = max(count for _, count in months)
    baseline, max_height = 229, 106
    bars = []
    for index, (month, count) in enumerate(months):
        x = 39 + 31 * index
        height = max_height * count / peak if peak else 0
        top = baseline - height
        label = calendar.month_abbr[month.month]
        display_count = f"{count / 1000:.1f}k" if count >= 10_000 else f"{count:,}"
        bars.append(f"""<g>
        <title>{label} {month.year} · {count:,} contributions</title>
        <rect x="{x - 9}" y="{top:.4f}" width="18" height="{height:.4f}" rx="2" fill="{theme['green']}"/>
        <text x="{x}" y="{top - 6:.4f}" text-anchor="middle" font-size="10.5">{display_count}</text>
        <text x="{x}" y="248" text-anchor="middle" font-size="11" fill="{theme['muted']}">{label}</text>
      </g>""")

    stat_names = ("Total contributions", "Active days", "Longest streak")
    stat_values = (f"{contrib['total']:,}", str(contrib["active_days"]), f"{contrib['longest_streak']}d")
    stats = []
    for x, name, value in zip((85, 209, 333), stat_names, stat_values):
        stats.append(f"""<text x="{x}" y="78" text-anchor="middle" font-size="18" font-weight="650">{value}</text>
    <text x="{x}" y="95" text-anchor="middle" font-size="11" fill="{theme['muted']}">{name}</text>""")

    period = date_range(contrib["start"], contrib["end"])
    return f"""  <g fill="{theme['text']}">
    {card(418, 300, theme)}
    <text x="24" y="30" font-size="16" font-weight="650">Monthly contributions</text>
    <text x="24" y="52" font-size="13" fill="{theme['muted']}">{period} · UTC</text>
    {"".join(stats)}
    <line x1="24" y1="{baseline}" x2="393" y2="{baseline}" stroke="{theme['line']}"/>
    {"".join(bars)}
    <text x="24" y="277" font-size="12" fill="{theme['muted']}">{contrib['scope']}</text>
  </g>"""


def render_telemetry_arcade_svg(languages, contrib, repo_count, theme, compact):
    width, height = (418, 612) if compact else (850, 300)
    x, y = (0, 312) if compact else (432, 0)
    total_bytes = sum(size for _, size in languages)
    shares = ", ".join(f"{name} {size / total_bytes:.1%}" for name, size in languages)
    description = (
        f"{shares or 'No language data'}. {contrib['scope']}: "
        f"{contrib['total']} contributions, {contrib['active_days']} active days, "
        f"{contrib['longest_streak']}-day best streak. "
        f"{date_range(contrib['start'], contrib['end'])}, UTC."
    )
    content = f"""{language_chart(languages, repo_count, theme)}
  <g transform="translate({x} {y})">
{monthly_contributions_chart(contrib, theme)}
  </g>"""
    return svg(width, height, "Languages by code size and monthly contributions", description, content)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--user", required=True, help="GitHub username")
    parser.add_argument("--out-dir", required=True, type=Path, help="Output directory for SVGs")
    args = parser.parse_args()
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}", args.user):
        parser.error("--user must be a GitHub username")

    workflow_token = os.environ.get("GITHUB_TOKEN", "").strip() or None
    pat = os.environ.get("GH_PAT", "").strip() or None
    token = rest_token(workflow_token)
    now = dt.datetime.now(dt.UTC)
    try:
        contrib = fetch_contribution_metrics(args.user, now, pat, workflow_token)
        repos = list(api_pages(f"{API}/users/{args.user}/repos?type=owner&per_page=100", token))
        public_sources = [
            repo for repo in repos
            if not repo["private"] and not repo["fork"] and repo["name"].casefold() != args.user.casefold()
        ]
        languages = fetch_language_share(public_sources, token)
        rhythm = fetch_commit_rhythm(args.user, public_sources, token, now)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        parser.exit(1, f"Telemetry generation failed: {exc}\n")

    files = {}
    for name, theme in THEMES.items():
        for compact in (False, True):
            suffix = ("-compact" if compact else "") + ("-dark" if name == "dark" else "")
            files[f"hero-pong{suffix}.svg"] = render_hero_pong_svg(rhythm, theme, compact)
            files[f"telemetry-arcade{suffix}.svg"] = render_telemetry_arcade_svg(
                languages, contrib, len(public_sources), theme, compact,
            )

    for document in files.values():
        ET.fromstring(document)
    args.out_dir.mkdir(parents=True, exist_ok=True)
    for filename, document in files.items():
        (args.out_dir / filename).write_text(document, encoding="utf-8", newline="\n")

    print(f"Wrote {len(files)} SVGs using {len(public_sources)} public non-fork repositories.")
    print(f"Calendar source: {contrib['scope']}.")


if __name__ == "__main__":
    main()
