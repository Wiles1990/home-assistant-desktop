"""Render README.md and SETUP.md to standalone HTML pages (icon embedded, no external files)."""
import base64
import html
import re

import markdown

ICON = base64.b64encode(open("icon.png", "rb").read()).decode()

PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{title}</title>
<link rel="icon" href="data:image/png;base64,{icon}">
<style>
:root{{--bg:#f5f7fa;--card:#fff;--text:#1f2933;--muted:#5f6b7a;--line:#e3e8ef;--accent:#03a9f4;--accent2:#0288d1;--code:#eef3f8}}
@media (prefers-color-scheme:dark){{:root{{--bg:#111418;--card:#1a1f25;--text:#e6e9ee;--muted:#9aa5b1;--line:#2c333c;--code:#232a32}}}}
*{{box-sizing:border-box}}
body{{margin:0;background:var(--bg);color:var(--text);font:16px/1.6 "Segoe UI",system-ui,-apple-system,sans-serif}}
header{{background:linear-gradient(135deg,#18bcf2,#0288d1);color:#fff;padding:34px 20px 30px}}
header .in{{max-width:880px;margin:0 auto;display:flex;align-items:center;gap:20px}}
header img{{width:84px;height:84px;filter:drop-shadow(0 4px 10px rgba(0,0,0,.25))}}
header h1{{margin:0;font-size:2rem;line-height:1.2}}
header p{{margin:4px 0 0;opacity:.92}}
main{{max-width:880px;margin:-14px auto 40px;background:var(--card);border-radius:14px;padding:10px 40px 34px;
  box-shadow:0 6px 24px rgba(0,0,0,.08)}}
h1.doc{{display:none}}
h2{{margin:34px 0 10px;padding-bottom:6px;border-bottom:2px solid var(--line);font-size:1.4rem}}
h3{{margin:24px 0 8px;font-size:1.1rem;color:var(--accent2)}}
a{{color:var(--accent2)}}
code{{background:var(--code);padding:2px 6px;border-radius:5px;font:0.9em Consolas,"Cascadia Mono",monospace}}
pre{{background:#1e252d;color:#e6edf3;padding:16px;border-radius:10px;overflow-x:auto}}
pre code{{background:none;padding:0;color:inherit;white-space:pre}}
table{{border-collapse:collapse;width:100%;margin:12px 0;font-size:.95rem}}
th,td{{border:1px solid var(--line);padding:9px 12px;text-align:left;vertical-align:top}}
th{{background:var(--code)}}
blockquote{{margin:16px 0;padding:10px 16px;border-left:4px solid var(--accent);background:var(--code);border-radius:0 8px 8px 0;color:var(--muted)}}
blockquote p{{margin:0}}
ol li,ul li{{margin:4px 0}}
hr{{border:none;border-top:1px solid var(--line);margin:30px 0}}
em{{color:var(--muted)}}
footer{{text-align:center;color:var(--muted);font-size:.85rem;margin:-20px 0 30px}}
@media (max-width:640px){{main{{padding:6px 18px 24px;border-radius:0}} header h1{{font-size:1.5rem}} header img{{width:60px;height:60px}}}}
</style></head><body>
<header><div class="in"><img src="data:image/png;base64,{icon}" alt="">
<div><h1>{title}</h1><p>{subtitle}</p></div></div></header>
<main>{body}</main>
<footer>HA Desktop 1.2.0 · unofficial community app</footer>
</body></html>"""


def render(src, out, title, subtitle):
    md = open(src, encoding="utf-8").read()
    md = re.sub(r"^# .*\n", "", md, count=1)  # title goes in the header
    body = markdown.markdown(md, extensions=["tables", "fenced_code", "sane_lists"])
    body = body.replace("<a href=\"http", "<a target=\"_blank\" rel=\"noopener\" href=\"http")
    with open(out, "w", encoding="utf-8") as f:
        f.write(PAGE.format(title=html.escape(title), subtitle=html.escape(subtitle), icon=ICON, body=body))
    print("wrote", out)


import os
os.makedirs("docs", exist_ok=True)
render("README.md", "docs/README.html", "HA Desktop",
       "Home Assistant dashboard app for Windows with a built-in voice assistant")
render("SETUP.md", "docs/SETUP.html", "HA Desktop setup guide",
       "Get your dashboard and voice assistant running in a few minutes")
