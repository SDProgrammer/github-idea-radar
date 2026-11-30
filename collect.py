"""读取 GitHub 周榜和新仓库搜索，生成一份供编辑筛选的 Markdown。"""

import html
import json
import os
import re
import subprocess
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urlencode


ROOT = Path(__file__).resolve().parent
WEEKLY_URL = "https://github.com/trending?since=weekly"
SHANGHAI = timezone(timedelta(hours=8))
REPO_NAME = r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+"


def fetch(url):
    result = subprocess.run(
        ["curl", "--fail", "--silent", "--show-error", "--location",
         "--connect-timeout", "8", "--max-time", "25", "--retry", "1",
         "--user-agent", "Geek-Idea-Reader", url],
        capture_output=True, text=True, encoding="utf-8",
    )
    if result.returncode:
        raise ValueError(result.stderr.strip() or "GitHub 请求失败")
    return result.stdout


class WeeklyParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.rows = []
        self.row = None
        self.field = None
        self.words = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "article" and "Box-row" in attrs.get("class", "").split():
            self.row = {"description": ""}
            self.words = []
            self.field = None
        if self.row is None:
            return
        if tag == "p":
            self.field = ("p", "description", [])
        elif tag == "a":
            match = re.fullmatch(f"/({REPO_NAME})/stargazers", attrs.get("href", ""))
            if match:
                self.row["name"] = match[1]
                self.field = ("a", "total", [])

    def handle_data(self, data):
        if self.row is not None:
            self.words.append(data)
            if self.field:
                self.field[2].append(data)

    def handle_endtag(self, tag):
        if self.row is None:
            return
        if self.field and tag == self.field[0]:
            value = " ".join(" ".join(self.field[2]).split())
            key = self.field[1]
            self.row[key] = int(value.replace(",", "")) if key == "total" else value
            self.field = None
        if tag == "article":
            match = re.search(r"([\d,]+)\s+stars? this week\b", " ".join(self.words))
            if not match or "total" not in self.row:
                raise ValueError("GitHub 周榜结构有变化，无法完整读取 Star 数据")
            self.row["weekly"] = int(match[1].replace(",", ""))
            self.rows.append(self.row)
            self.row = None


def parse_weekly(page):
    parser = WeeklyParser()
    parser.feed(page)
    parser.close()
    if not parser.rows or parser.row is not None:
        raise ValueError("未取得完整的 GitHub 周榜")
    return sorted(parser.rows, key=lambda row: -row["weekly"])


def parse_search(page):
    data = json.loads(page)
    if data.get("incomplete_results") is not False or not isinstance(data.get("items"), list):
        raise ValueError("GitHub 返回的搜索结果不完整，请稍后重试")
    rows = []
    for repo in data["items"]:
        name = repo["full_name"]
        if not re.fullmatch(REPO_NAME, name):
            raise ValueError("仓库名称格式异常")
        rows.append(dict(name=name, description=repo["description"] or "",
                         total=repo["stargazers_count"], created=repo["created_at"][:10]))
    return rows


def table_text(description):
    value = html.escape(" ".join(description.split()), quote=False)
    return re.sub(r"([\\|`*\[\]_~])", r"\\\1", value) or "仓库未填写简介"


def repo_link(name):
    return f"[{name}](https://github.com/{name})"


PENDING = "中文描述暂缺，下次刷新时重试。"


def previous_descriptions(folder):
    """Reuse a translation only while the repo and the displayed original still match."""
    known = {}
    for report in sorted(folder.glob("????-??-??.md")):
        bilingual = False
        for line in report.read_text(encoding="utf-8").splitlines():
            if line.startswith("| 项目 |"):
                bilingual = line.endswith(" | 中文描述 | 仓库简介 |")
            elif bilingual and line.startswith("| ["):
                cells = line[2:-2].split(" | ")
                if len(cells) == 5 and cells[3] and cells[3] != PENDING:
                    known[cells[0], cells[4]] = cells[3]
    return known


def translate_description(source):
    # MyMemory accepts up to 500 UTF-8 bytes per query.
    remaining = " ".join(source.split())
    translated = []
    while remaining:
        chunk = remaining.encode("utf-8")[:500].decode("utf-8", errors="ignore")
        if len(chunk) < len(remaining):
            boundary = max(chunk.rfind(char) for char in " 。！？.!?\n")
            if boundary > 0:
                chunk = chunk[:boundary + 1]
        params = urlencode({"q": chunk.strip(), "langpair": "autodetect|zh-CN"})
        data = json.loads(fetch("https://api.mymemory.translated.net/get?" + params))
        if data.get("quotaFinished") or str(data.get("responseStatus")) == "429":
            raise ValueError("公开翻译服务本次额度已用完")
        if str(data.get("responseStatus")) != "200":
            return PENDING
        value = (data.get("responseData") or {}).get("translatedText")
        if not isinstance(value, str) or not value.strip():
            return PENDING
        translated.append(html.unescape(value).strip())
        remaining = remaining[len(chunk):].lstrip()
    result = " ".join(translated)
    return table_text(result) if re.search(r"[\u3400-\u9fff]", result) else PENDING


def add_description_columns(rows, folder):
    known = previous_descriptions(folder)
    available = True
    for row in rows:
        original = table_text(row["description"])
        key = (repo_link(row["name"]), original)
        if key not in known:
            chinese = PENDING
            if not row["description"].strip():
                chinese = "作者未填写仓库简介。"
            elif available:
                try:
                    chinese = translate_description(row["description"])
                except (OSError, ValueError) as error:
                    available = False
                    print(f"翻译服务暂不可用。{error}", file=sys.stderr)
            known[key] = chinese
        row["description_cells"] = f"{known[key]} | {original}"


def refresh():
    now = datetime.now(SHANGHAI)
    # GitHub creation timestamps are UTC. Keep the window at exactly 30 days.
    start = (now - timedelta(days=30)).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    query = f"created:>{start} stars:>1000 archived:false fork:false"
    params = dict(q=query, sort="stars", order="desc", per_page=30)
    weekly = parse_weekly(fetch(WEEKLY_URL))
    new = parse_search(fetch("https://api.github.com/search/repositories?" + urlencode(params)))
    folder = ROOT / "榜单"
    add_description_columns(weekly + new, folder)
    search_url = "https://github.com/search?" + urlencode(dict(q=query, type="repositories", s="stars", o="desc"))
    lines = [
        f"# GitHub 选题候选 · {now:%Y-%m-%d}",
        "", f"采集于北京时间 {now:%Y-%m-%d %H:%M}。仓库简介保留作者原文，中文描述概括项目用途。",
        "", "## 周榜里哪些项目涨星最快", "",
        f"本次周榜共 {len(weekly)} 个项目，按页面列出的本周新增 Star 排序，范围仅限本次上榜仓库。[GitHub Trending 周榜]({WEEKLY_URL})",
        "", "| 项目 | 本周新增 | 累计 Star | 中文描述 | 仓库简介 |", "|---|---:|---:|---|---|",
    ]
    for row in weekly:
        lines.append(f"| {repo_link(row['name'])} | +{row['weekly']:,} | {row['total']:,} | {row['description_cells']} |")
    lines += [
        "", "## 最近 30 天创建的热门项目", "",
        f"收录创建未满 30 天、累计超过 1,000 Star 的非归档、非 fork 仓库，按累计 Star 取前 30 个。本次返回 {len(new)} 个。[在 GitHub 查看搜索结果]({search_url})",
        "", "| 项目 | 创建日期（UTC） | 累计 Star | 中文描述 | 仓库简介 |", "|---|---|---:|---|---|",
    ]
    for row in new:
        lines.append(f"| {repo_link(row['name'])} | {row['created']} | {row['total']:,} | {row['description_cells']} |")
    if not new:
        lines.append("\n本次没有符合条件的新仓库。")
    lines += ["", "## 怎么留下选题", "",
              "每周从候选里挑 2–3 个。点进 README 或演示，确认项目能做什么，再把这三行记进选题池。", "",
              "- 是什么？用一句话讲给没看过项目的观众听。",
              "- 有什么好玩的？写出观众能亲眼看到的变化。",
              "- 套进什么生活场景？写下用什么道具、拍谁、试什么。"]
    folder.mkdir(exist_ok=True)
    output = folder / f"{now:%Y-%m-%d}.md"
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=folder, delete=False) as f:
        temp = Path(f.name)
        try:
            f.write("\n".join(lines) + "\n")
            f.close()
            os.replace(temp, output)
        finally:
            temp.unlink(missing_ok=True)
    print(output)


if __name__ == "__main__":
    try:
        refresh()
    except (OSError, ValueError, KeyError) as error:
        sys.exit(f"刷新失败，已有榜单保留。{error}")
