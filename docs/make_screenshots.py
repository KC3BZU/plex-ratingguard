"""Render the README's mock-ups of ratingguard's Telegram messages (docs/*.png).

They are illustrations, not captures: the text follows the bot's real message formats, with
made-up titles, numbers and a generic "Parent" user. Needs `pip install playwright` and a
Chromium (`playwright install chromium`, or set CHROME to a Chrome/Chromium binary).

    python docs/make_screenshots.py
"""
import base64, html, os, re, sys
from playwright.sync_api import sync_playwright

HERE = os.path.dirname(os.path.abspath(__file__))
LOGO = os.path.join(HERE, '..', 'assets', 'ratingguard-logo.png')
OUT = HERE
logo = 'data:image/png;base64,' + base64.b64encode(open(LOGO, 'rb').read()).decode()

CSS = """
*{box-sizing:border-box;margin:0}
body{background:#0e1621;font:15px/1.38 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,Helvetica,Arial,sans-serif;color:#e9edf1;width:440px}
.top{display:flex;align-items:center;gap:10px;padding:10px 14px;background:#17212b;border-bottom:1px solid #0b1219}
.top img{width:40px;height:40px;border-radius:50%}
.top b{display:block;font-size:16px}.top span{font-size:13px;color:#7f91a4}
.feed{padding:12px 10px 16px;display:flex;flex-direction:column;gap:8px;
 background:radial-gradient(circle at 20% 10%,#1a2633 0,#0e1621 60%)}
.m{max-width:86%;padding:7px 11px 6px;border-radius:14px;white-space:pre-wrap;word-wrap:break-word;position:relative}
.in{align-self:flex-start;background:#182533;border-bottom-left-radius:4px}
.out{align-self:flex-end;background:#2b5278;border-bottom-right-radius:4px}
.t{font-size:11.5px;color:#7f91a4;float:right;margin:6px 0 -2px 10px}
.out .t{color:#8fb3d6}
.cmd{color:#6ab3f3}
.wrap{align-self:flex-start;max-width:86%;display:flex;flex-direction:column;gap:3px}
.wrap .m{max-width:100%}
.kb{display:flex;gap:3px}
.kb div{flex:1;text-align:center;padding:8px 6px;border-radius:9px;background:rgba(24,37,51,.85);
 font-size:14px;font-weight:500;color:#fff;border:1px solid #22344a;white-space:nowrap}
.day{align-self:center;font-size:13px;color:#cfd8e1;background:rgba(0,0,0,.35);padding:3px 10px;border-radius:12px;margin:2px 0 4px}
"""

def msg(text, side='in', t='14:02', buttons=None):
    body = html.escape(text).replace('/status', '<span class="cmd">/status</span>') \
        .replace('/review', '<span class="cmd">/review</span>')
    body = re.sub(r'\b(TV|PG)-', '\\1\u2011', body)   # keep ratings on one line
    bubble = f'<div class="m {side}">{body}<span class="t">{t}</span></div>'
    if not buttons:
        return bubble
    rows = ''.join('<div class="kb">' + ''.join('<div>' + html.escape(b).replace('TV-', 'TV\u2011') + '</div>' for b in row) + '</div>'
                   for row in buttons)
    return f'<div class="wrap">{bubble}{rows}</div>'

def page(parts):
    return (f'<html><head><meta charset="utf-8"><style>{CSS}</style></head><body>'
            f'<div class="top"><img src="{logo}"><div><b>ratingguard</b><span>bot</span></div></div>'
            f'<div class="feed"><div class="day">Saturday</div>{"".join(parts)}</div></body></html>')

SCENES = {
'hold': [
    msg("🛑 Held from the kids profile: BoJack Horseman season 6 (16 episodes)\n"
        "Plex had it as TV-Y; I changed it to TV-MA and locked it.\n"
        "Why: the show is rated TV-MA; Sonarr says TV-MA", t='07:41',
        buttons=[['↩️ Allow original (TV-Y)', '✋ Keep held']]),
    msg("🛑 Held from the kids profile: Watership Down (1978)\n"
        "Plex had it as G; I changed it to PG and locked it.\n"
        "Why: Deep review: Animated, but it has bloody fights between rabbits and several "
        "frightening deaths. Parental guides commonly suggest it for ages 10 and up, well past "
        "what a G rating promises.\n\n"
        "✋ Kept held by Parent, Sat 09:15.", t='09:12'),
],
'chat': [
    msg("Which of our PG or unrated movies could work for a 5 year old? I'd like to add a few "
        "to the kids profile.", 'out', t='14:01'),
    msg("Out of 38 PG and unrated movies, these look like the best fits:\n\n"
        "Good picks\n"
        "- Ponyo (2008, no rating): gentle and sweet. A big storm and flood is the only tense part.\n"
        "- The Iron Giant (1999, PG): warm and funny. Some mild language, and the army attacks "
        "the giant in the last act.\n"
        "- Kiki's Delivery Service (1989, no rating): nothing worrying, just a slower pace.\n\n"
        "Maybe later\n"
        "- The Dark Crystal (1982, PG): the Skeksis scare many young kids.\n\n"
        "Want me to send any of these to you for approval?", t='14:02'),
    msg("Add Ponyo and The Iron Giant", 'out', t='14:03'),
    msg("✏️ Change Ponyo (2008): no rating → G (locked)\n"
        "Gentle story; the storm scene is the only peril.\n"
        "If applied, kid profiles would see it.\n\n"
        "✅ Applied by Parent, Sat 14:04: G, locked.", t='14:03'),
    msg("✏️ Change The Iron Giant (1999): PG → G (locked)\n"
        "Mild language and an action climax; fine for most 5 year olds with a parent nearby.\n"
        "If applied, kid profiles would see it.", t='14:03', buttons=[['✅ Apply', '✖ Skip']]),
    msg("I've sent both for you to confirm. Nothing changes until you tap Apply.", t='14:03'),
],
'status': [
    msg("/status", 'out', t='18:20'),
    msg("ratingguard: OK (report-only)\nItems tracked: 2184\nHolds waiting for you: 0\n"
        "Report-only findings: 1 (/review)\nLLM retries pending: 0\n"
        "API spend today: $0.031 (checks budget $0.50, chat $0.018 of $1.00)", t='18:20'),
    msg("/review", 'out', t='18:21'),
    msg("1 finding waiting for you:", t='18:21'),
    msg("🧪 Report-only: would hold Over the Garden Wall\n"
        "Rated TV-G in Plex; would change it to TV-PG.\n"
        "Why: Quick check: Spooky imagery and peril throughout; usually rated TV-PG (expects TV-PG)\n\n"
        "Nothing was changed. Allow keeps it as is for good (locks the rating, which ratingguard "
        "treats as your decision).", t='18:21',
        buttons=[['✅ Allow as is (lock TV-G)', '✋ Hold now (TV-PG)']]),
],
}

with sync_playwright() as p:
    b = p.chromium.launch(executable_path=os.environ.get('CHROME') or None)
    pg = b.new_page(viewport={'width': 440, 'height': 400}, device_scale_factor=2)
    for name, parts in SCENES.items():
        pg.set_content(page(parts))
        pg.locator('body').screenshot(path=f'{OUT}/{name}.png')
        print(name)
    b.close()
