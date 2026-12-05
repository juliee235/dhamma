"""Web app: FastAPI backend + static frontend.

  GET  /                      chat page
  POST /api/chat              SSE stream: step | token | final | error
  GET  /api/passage/{key}     one paragraph ("10:274") or a range ("10:274-287") for the reader
  GET  /api/volumes           loaded volumes for the welcome screen
  GET  /api/toc/{volume}      a volume's divisions and suttas

Usage: uv run python -m tipitaka_qa.api.server   -> http://127.0.0.1:8000
"""
from __future__ import annotations

from urllib.parse import quote
import json
from html import escape
import logging
import os
import re
import hashlib
import hmac
import ipaddress
import queue
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterator, Literal

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from tipitaka_qa.agent.cli import describe_call
from tipitaka_qa.config import settings
from tipitaka_qa.graph import queries as q
from tipitaka_qa.refs import citation_prefix, format_ref, ref_key, split_ref
from tipitaka_qa.verify.citations import STATUS_LABEL, VerifiedAnswer, parse_citations

log = logging.getLogger("tipitaka_qa.api")

STATIC = Path(__file__).parent / "static"
MAX_QUESTION_CHARS = 500
MAX_HISTORY_MESSAGES = 8          # last 4 exchanges are sent to the agent
RATE_LIMIT = int(os.getenv("RATE_LIMIT_PER_DAY", "10"))     # questions per IP per day (Thai time)
# all visitors together: caps the model bill even if someone asks from many addresses
SITE_LIMIT = int(os.getenv("SITE_LIMIT_PER_DAY", "300"))
THAI_TZ = timezone(timedelta(hours=7))                      # Asia/Bangkok, no daylight saving
MAX_RANGE = 200


# ---------- daily limit and the answer counter (in Neo4j, shared by every server instance) ----------
# Per-process memory would reset on every cold start and differ between instances, so both live in the database.
# IPs are never stored: only an HMAC of (IP, day), so a key cannot be traced back or linked across days.

_SECRET = (os.getenv("RATE_SALT") or settings.neo4j_password).encode()   # any stable secret both envs already have
_schema_ready = False


def _ensure_schema() -> None:
    global _schema_ready
    if not _schema_ready:
        q.get_driver().execute_query("CREATE CONSTRAINT ratelimit_key IF NOT EXISTS FOR (r:RateLimit) REQUIRE r.key IS UNIQUE")
        q.get_driver().execute_query("CREATE CONSTRAINT chatjob_id IF NOT EXISTS FOR (j:ChatJob) REQUIRE j.id IS UNIQUE")
        _schema_ready = True


def today() -> str:
    return datetime.now(THAI_TZ).date().isoformat()


def quota_key(ip: str, day: str) -> str:
    return hmac.new(_SECRET, f"{ip}|{day}".encode(), hashlib.sha256).hexdigest()[:32]


class DailyLimiter:
    def __init__(self, limit: int):
        self.limit = limit

    def allow(self, ip: str) -> bool:
        day = today()
        key = quota_key(ip, day)
        _ensure_schema()   # a database error propagates: chat() refuses rather than ask the model uncounted
        # the first SET takes the node's write lock, so concurrent requests count one after another
        rec = q.get_driver().execute_query(
            "MERGE (r:RateLimit {key: $key}) ON CREATE SET r.day = $day, r.n = 0 "
            "SET r.day = $day WITH r WHERE r.n < $limit SET r.n = r.n + 1 RETURN r.n AS n",
            key=key, day=day, limit=self.limit).records
        return bool(rec)

    def remaining(self, ip: str) -> int | None:
        """Questions this IP has left today (None if the database can't be read)."""
        try:
            rec = q.get_driver().execute_query("MATCH (r:RateLimit {key: $key}) RETURN r.n AS n",
                                               key=quota_key(ip, today())).records
        except Exception:
            log.exception("could not read the quota")
            return None
        return max(0, self.limit - (rec[0]["n"] if rec else 0))


limiter = DailyLimiter(RATE_LIMIT)
site_budget = DailyLimiter(SITE_LIMIT)   # one shared count, under the fixed name SITE_KEY
SITE_KEY = "*site*"


def count_answer() -> None:
    try:
        q.get_driver().execute_query("MERGE (s:Stats {id: 'site'}) SET s.answered = coalesce(s.answered, 0) + 1")
    except Exception:
        log.exception("could not count the answer")


def answered() -> int:
    rec = q.get_driver().execute_query("MATCH (s:Stats {id: 'site'}) RETURN s.answered AS n").records
    return int(rec[0]["n"] or 0) if rec else 0


def forget_old_limits() -> None:
    """Drop the counts of past days (run by the daily cron)."""
    q.get_driver().execute_query("MATCH (r:RateLimit) WHERE r.day < $day DELETE r", day=today())


# ---------- answers being written (in Neo4j), so a page that lost its live stream can still get the answer ----------
# A phone that puts the browser to sleep drops the stream; the answer is written by its own thread, not by the stream,
# and kept here. Only the steps shown, the finished answer and a heartbeat are kept, never the question; a job is
# deleted two hours after it starts. If a job's writer goes quiet (its server instance was stopped or frozen), the
# page's next request writes the answer itself (see resume()).

JOB_TTL_MS = 2 * 3600 * 1000
STALE_MS = 60_000          # no step or token for this long: the writer is gone (a step can take ~20 s)
MAX_CLAIMS = 2             # how many times a job may be taken over


def _now_ms() -> int:
    return int(time.time() * 1000)


class Jobs:
    def _run(self, cypher: str, **kw):
        return q.get_driver().execute_query(cypher, **kw).records

    def create(self, jid: str) -> None:
        now = _now_ms()
        self._run("CREATE (j:ChatJob {id: $id, status: 'running', steps: '[]', beat: $now, created: $now, claims: 0})",
                  id=jid, now=now)
        self._run("MATCH (o:ChatJob) WHERE o.created < $cut DETACH DELETE o", cut=now - JOB_TTL_MS)

    def update(self, jid: str, **fields) -> None:
        self._run("MATCH (j:ChatJob {id: $id}) SET j += $f, j.beat = $now", id=jid, f=fields, now=_now_ms())

    def get(self, jid: str) -> dict | None:
        rec = self._run("MATCH (j:ChatJob {id: $id}) RETURN j", id=jid)
        return dict(rec[0]["j"]) if rec else None

    def claim(self, jid: str) -> bool:
        """Take over a running job whose writer went quiet: one taker at a time (the SET locks the node)."""
        now = _now_ms()
        return bool(self._run(
            "MATCH (j:ChatJob {id: $id}) WHERE j.status = 'running' AND j.beat < $stale AND j.claims < $max "
            "SET j.beat = $now, j.claims = j.claims + 1 RETURN j.id", id=jid, stale=now - STALE_MS, max=MAX_CLAIMS, now=now))


jobs = Jobs()


def _save(jid: str | None, **fields) -> None:
    """Record progress; a database hiccup must not stop the live answer, so it is only logged."""
    if jid is None:
        return
    try:
        jobs.update(jid, **fields)
    except Exception:
        log.exception("could not record the answer's progress")


# ---------- payloads ----------

def tokenize_answer(raw: str) -> tuple[str, list[list[str]]]:
    """Replace each citation in the answer with a ⟦i⟧ token; return the unit keys per token.
    The client renders tokens as citation chips coloured by the verifier's status."""
    parts: list[str] = []
    groups: list[list[str]] = []
    pos = 0
    for c in parse_citations(raw, loose=True):
        parts.append(raw[pos:c.start])
        parts.append(f"⟦{len(groups)}⟧")
        groups.append([u.key for u in c.units])
        pos = c.end
    parts.append(raw[pos:])
    return "".join(parts), groups


def final_payload(r: VerifiedAnswer, steps: int) -> dict:
    text, groups = tokenize_answer(r.raw_answer)
    return {
        "answer": text,
        "citations": groups,
        "cards": {c.ref: {"citation": c.citation, "status": c.status, "status_label": STATUS_LABEL[c.status],
                          "sutta": c.sutta, "section_path": c.section_path, "context": c.context,
                          "path": q.full_path(c.sutta, c.context, c.section_path) if c.sutta else [],
                          "page_start": c.page_start, "page_end": c.page_end} for c in r.cards},
        "quotes": [{"quote": x.quote, "ok": x.ok} for x in r.quotes],
        "warnings": r.warnings,
        "steps": steps,
        "history_text": r.raw_answer,
    }


def _sse(event: str, data: dict) -> str:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


CHAT_ERROR = "เกิดข้อผิดพลาดระหว่างค้นคว้า กรุณาลองใหม่อีกครั้ง"


def write_answer(jid: str | None, question: str, history: list[dict], out: queue.Queue | None = None) -> None:
    """Write the answer of job `jid`, recording its steps and the result. `out` gets each SSE event for the live
    stream, then None; it runs on its own thread, so the answer is finished even if the page stops listening."""
    from tipitaka_qa.agent.core import stream_ask

    def send(event: str, data: dict) -> None:
        if out is not None:
            out.put(_sse(event, data))

    steps: list[dict] = []
    beat = time.monotonic()
    try:
        for ev in stream_ask(question, history):
            if ev["type"] in ("tool_call", "notice"):
                steps.append({"tool": ev["name"], "text": describe_call(ev["name"], ev["args"])} if ev["type"] == "tool_call"
                             else {"tool": "notice", "text": ev["text"]})
                send("step", steps[-1])
                _save(jid, steps=json.dumps(steps, ensure_ascii=False)); beat = time.monotonic()
            elif ev["type"] == "token":
                send("token", {"text": ev["text"]})
                if time.monotonic() - beat > 10:
                    _save(jid); beat = time.monotonic()   # a heartbeat while the model writes
            elif ev["type"] == "final":
                payload = final_payload(ev["result"], ev["steps"])
                send("final", payload)
                _save(jid, status="done", final=json.dumps(payload, ensure_ascii=False))
                count_answer()
                return
        raise RuntimeError("the agent stopped without an answer")
    except Exception:
        log.exception("chat failed")
        send("error", {"message": CHAT_ERROR})
        _save(jid, status="error", error=CHAT_ERROR)
    finally:
        if out is not None:
            out.put(None)


def relay(jid: str | None, out: queue.Queue) -> Iterator[str]:
    """The live stream: the job's id first (the page keeps it, to ask for the answer if the stream drops), then the
    writer's events as they come."""
    if jid is not None:
        yield _sse("job", {"id": jid})
    while (item := out.get()) is not None:
        yield item


def job_view(j: dict) -> dict:
    return {"status": j["status"], "steps": json.loads(j.get("steps") or "[]"),
            "final": json.loads(j["final"]) if j.get("final") else None, "error": j.get("error")}


# ---------- app ----------

class Turn(BaseModel):
    role: Literal["user", "assistant"]
    content: str = Field(max_length=20_000)


class ChatIn(BaseModel):
    question: str = Field(min_length=1, max_length=MAX_QUESTION_CHARS)
    history: list[Turn] = Field(default_factory=list, max_length=8)   # the page sends the last 8


app = FastAPI(title="Tipitaka QA", docs_url=None, redoc_url=None, openapi_url=None)
app.mount("/static", StaticFiles(directory=STATIC), name="static")


@app.middleware("http")
async def revalidate_pages(request: Request, call_next):
    """The page and its scripts change together: make browsers check the ETag each load (a cheap 304) instead of
    pairing a new index.html with a heuristically cached old app.js."""
    response = await call_next(request)
    if request.url.path.startswith("/static/") and "v" in request.query_params and response.status_code == 200:
        # the page names each asset with ?v=N and bumps N when it changes, so this exact URL never changes;
        # s-maxage lets Vercel's CDN answer it too (a deploy clears that cache)
        response.headers["Cache-Control"] = "public, max-age=31536000, s-maxage=31536000, immutable"
    elif request.url.path == "/" or request.url.path.startswith("/static/"):
        response.headers.setdefault("Cache-Control", "no-cache")
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    response.headers.setdefault("X-Frame-Options", "DENY")
    return response
# Drama videos live in public/videos: on Vercel the CDN serves public/ (a function can't return files that big);
# locally this mount serves the same paths.
VIDEOS = Path(__file__).resolve().parents[3] / "public" / "videos"
if VIDEOS.is_dir():
    app.mount("/videos", StaticFiles(directory=VIDEOS), name="videos")


SITE = "https://www.dhammamitima.com"
FACEBOOK = "https://www.facebook.com/profile.php?id=61597051580905"   # the page that runs the site
PUBLISHER = {"@type": "Organization", "name": "ธรรมะมีที่มา", "url": FACEBOOK, "sameAs": [FACEBOOK]}
# Each tab has its own address, title and description so search engines can list it on its own.
PAGES = {
    "/": ("พระไตรปิฎก AI · ถามตอบพระไตรปิฎกภาษาไทย พร้อมอ้างอิงตัวบท",
          "ถามเรื่องธรรมะ พระสูตร และพระวินัย ได้คำตอบจากพระไตรปิฎกภาษาไทย พร้อมบอกเล่มและข้อที่มา "
          "กดอ่านตัวบทต้นฉบับได้ทันที ใช้ฟรี ไม่แสวงหากำไร"),
    "/timer": ("จับเวลาเดินจงกรมและนั่งสมาธิ · พระไตรปิฎก AI",
               "นาฬิกาจับเวลาภาวนาฟรี ตั้งรอบเดินจงกรมและนั่งสมาธิ เช่น เดิน 20 นั่ง 20 "
               "มีเสียงระฆังและเสียงบอกเมื่อเปลี่ยนอิริยาบถ ใช้บนมือถือได้ ไม่ต้องติดตั้งแอป"),
    "/chant": ("สวดมนต์ก่อนนั่งสมาธิ รับศีล ๕ และแผ่เมตตา · บทสวดพร้อมคำแปล · พระไตรปิฎก AI",
               "บทสวดก่อนภาวนา คำกราบพระ นะโม ไตรสรณคมน์ ศีล ๕ อิติปิ โส "
               "และบทแผ่เมตตาให้ตนเองและสรรพสัตว์ อุทิศส่วนบุญ (อิทัง เม มาตาปิตูนัง) หลังภาวนา พร้อมคำแปลและเล่มข้อในพระไตรปิฎกที่เป็นที่มา"),
    "/drama": ("ละครสั้นจากพระไตรปิฎก · องคุลิมาล ปฏาจารา กาลามสูตร",
               "ละครสั้นแนวตั้งเล่าเรื่องจากพระไตรปิฎกตามตัวบท เช่น องคุลิมาล ปฏาจารา กิสาโคตมี กาลามสูตร "
               "แต่ละตอนบอกเล่มและข้อที่มา มีบทพากย์ให้อ่าน กดอ่านตัวบทต้นฉบับได้"),
}
VIEW_OF = {"/": "chat", "/timer": "timer", "/chant": "chant", "/drama": "drama"}
DRAMAS = json.loads((STATIC / "dramas.json").read_text(encoding="utf-8"))
# each episode has its own page at /drama/<video file name>, e.g. /drama/angulimala-1
EPISODES = {Path(e["video"]).stem: (s, i, e) for s in DRAMAS for i, e in enumerate(s["episodes"])}


def ep_url(e: dict) -> str:
    return f"/drama/{Path(e['video']).stem}"


def ld(obj: dict) -> str:
    """JSON-LD for a <script> block; "</" is escaped so no text can close the tag."""
    return json.dumps({"@context": "https://schema.org", **obj}, ensure_ascii=False).replace("</", "<\\/")


def drama_about() -> str:
    """The drama stories as plain text in the page, so readers and crawlers that skip JavaScript still see them."""
    out = ['<section class="drama-about" aria-labelledby="drama-about-h"><h2 id="drama-about-h">เรื่องในชุดนี้</h2>']
    for s in DRAMAS:
        eps = "".join(f"<li><a href=\"{ep_url(e)}\"><b>{escape(e['title'])}</b></a> · {escape(e['source'])}<br>"
                      f"{escape(e['summary'])}</li>" for e in s["episodes"])
        out.append(f"<article><h3>{escape(s['title'])}</h3><p>{escape(s['summary'])}</p>"
                   f"<p class=\"src\">ที่มา: พระไตรปิฎก {escape(s['source'])}</p>{f'<ol>{eps}</ol>' if eps else ''}</article>")
    out.append('<p class="src"><a href="/about">เกี่ยวกับเว็บนี้และที่มาของตัวบท</a></p>')
    return "".join(out) + "</section>"


PAGE_HTML = (STATIC / "index.html").read_text(encoding="utf-8").replace("<!--DRAMA_ABOUT-->", drama_about())
DOC_HTML = (STATIC / "page.html").read_text(encoding="utf-8")
# structured data that only one tab's address carries
PAGE_LD = {
    "/timer": {"@type": "WebApplication", "name": "จับเวลาเดินจงกรมและนั่งสมาธิ", "url": SITE + "/timer",
               "applicationCategory": "LifestyleApplication", "operatingSystem": "เว็บเบราว์เซอร์",
               "inLanguage": "th", "isAccessibleForFree": True,
               "offers": {"@type": "Offer", "price": "0", "priceCurrency": "THB"}},
    "/drama": {"@type": "ItemList", "name": "ละครสั้นจากพระไตรปิฎก",
               "itemListElement": [{"@type": "ListItem", "position": n, "url": SITE + ep_url(e), "name": e["title"]}
                                   for n, e in enumerate((e for s in DRAMAS for e in s["episodes"]), 1)]},
}


def page(path: str) -> HTMLResponse:
    title, desc = PAGES[path]
    html = (PAGE_HTML.replace("__TITLE__", escape(title)).replace("__DESC__", escape(desc))
            .replace("__URL__", SITE + path))
    html = html.replace("<body>", f'<body data-tab="{VIEW_OF[path]}">', 1)   # the scene shows before any script runs
    extra = PAGE_LD.get(path)
    html = html.replace("<!--PAGE_JSONLD-->", f'<script type="application/ld+json">{ld(extra)}</script>' if extra else "")
    for view in VIEW_OF.values():   # this address's tab is visible and carries the page's one h1
        on = view == VIEW_OF[path]
        html = html.replace(f"__HIDDEN_{view}__", "" if on else "hidden").replace(f"__H_{view}__", "h1" if on else "h2")
    return HTMLResponse(html, headers={"Cache-Control": "no-cache"})


@app.get("/")
def index() -> HTMLResponse:
    return page("/")


@app.get("/timer")
def timer_page() -> HTMLResponse:
    return page("/timer")


@app.get("/chant")
def chant_page() -> HTMLResponse:
    return page("/chant")


@app.get("/drama")
def drama_page() -> HTMLResponse:
    return page("/drama")


def doc(path: str, title: str, desc: str, body: str, data: dict, og_type: str = "website",
        image: str = SITE + "/og.png") -> HTMLResponse:
    """A plain server-rendered page (about, one drama episode) in the site's look, without the app around it."""
    html = DOC_HTML
    for k, v in (("__TITLE__", escape(title)), ("__DESC__", escape(desc)), ("__URL__", SITE + path),
                 ("__OG_TYPE__", og_type), ("__OG_IMAGE__", image), ("__JSONLD__", ld(data)), ("__BODY__", body)):
        html = html.replace(k, v)
    return HTMLResponse(html, headers={"Cache-Control": "no-cache"})


@app.get("/drama/{slug}")
def episode_page(slug: str) -> HTMLResponse:
    if slug not in EPISODES:
        raise HTTPException(404, "ไม่พบตอนนี้")
    s, i, e = EPISODES[slug]
    title, url, poster = e["title"], SITE + ep_url(e), SITE + e["poster"]
    eps = "".join(f'<li><a href="{ep_url(x)}"{" aria-current=page" if j == i else ""}>{escape(x["title"])}</a></li>'
                  for j, x in enumerate(s["episodes"]))
    others = "".join(f'<li><a href="{ep_url(o["episodes"][0])}">{escape(o["title"])}</a> · {escape(o["summary"])}</li>'
                     for o in DRAMAS if o is not s and o["episodes"])
    nxt = s["episodes"][i + 1] if i + 1 < len(s["episodes"]) else None
    next_html = f'<p><a class="next" href="{ep_url(nxt)}">ตอนต่อไป: {escape(nxt["title"])}</a></p>' if nxt else ""
    others_html = f'<h2>เรื่องอื่น</h2><ul class="ep-list">{others}</ul>' if others else ""
    # captions on the player, the narration as text (for readers with the sound off and for search), and questions that
    # open the chat with the question typed in (rel=nofollow: the chat only sends when a person presses send)
    track = f'<track kind="subtitles" srclang="th" label="ไทย" src="{escape(e["vtt"])}">' if e.get("vtt") else ""   # off by default: the films carry their subtitles in the picture
    lines = e.get("transcript", [])
    transcript_html = ('<h2>บทพากย์</h2><div class="transcript">' + "".join(f"<p>{escape(t)}</p>" for t in lines) + "</div>") if lines else ""
    asks = "".join(f'<li><a rel="nofollow" href="/?q={quote(q)}">{escape(q)}</a></li>' for q in s.get("ask", []))
    ask_html = f'<h2>ถามต่อจากเรื่องนี้</h2><ul class="ask-list">{asks}</ul>' if asks else ""
    body = f"""    <nav class="crumbs" aria-label="ตำแหน่ง"><a href="/drama">ละครสั้น</a> › {escape(s["title"])}</nav>
    <h1>{escape(title)}</h1>
    <video class="ep-video" src="{escape(e["video"])}" poster="{escape(e["poster"])}" controls playsinline preload="none">{track}</video>
    <p>{escape(e["summary"])}</p>
    <p class="src">ที่มา: พระไตรปิฎก {escape(e["source"])} · <a href="/?read={escape(e["ref"])}">อ่านตัวบท</a></p>
    {ask_html}
    {next_html}
    {transcript_html}
    <h2>ตอนทั้งหมดของเรื่อง{escape(s["title"])}</h2>
    <ol class="ep-list">{eps}</ol>
    {others_html}
    <p class="src"><a href="/about">เกี่ยวกับเว็บนี้และที่มาของตัวบท</a></p>"""
    data = {"@graph": [
        {"@type": "VideoObject", "name": title, "description": e["summary"], "thumbnailUrl": [poster],
         "uploadDate": e["uploaded"], "duration": e["duration"], "contentUrl": SITE + e["video"], "inLanguage": "th",
         "url": url, "isBasedOn": f"พระไตรปิฎกภาษาไทย {e['source']}", **({"transcript": " ".join(lines)} if lines else {})},
        {"@type": "BreadcrumbList", "itemListElement": [
            {"@type": "ListItem", "position": 1, "name": "ละครสั้น", "item": SITE + "/drama"},
            {"@type": "ListItem", "position": 2, "name": title, "item": url}]}]}
    desc = f"{e['summary']} ({e['source']})"
    return doc(ep_url(e), f"{title} · ละครสั้นจากพระไตรปิฎก", desc, body, data, "video.episode", poster)


ABOUT_BODY = f"""    <h1>เกี่ยวกับพระไตรปิฎก AI</h1>
    <p>เว็บนี้ให้ถามเรื่องในพระไตรปิฎกภาษาไทย แล้วตอบจากตัวบท ทุกคำตอบบอกเล่มและข้อที่มา และกดเปิดอ่านตัวบทต้นฉบับได้ในหน้าเดียวกัน
    จัดทำโดยเพจ ธรรมะมีที่มา เพื่อการศึกษา ไม่แสวงหากำไร ไม่มีโฆษณา</p>
    <h2>ตัวบทที่ใช้</h2>
    <p>พระไตรปิฎกภาษาไทย 45 เล่ม จากชุดข้อมูลเปิด
    <a href="https://huggingface.co/datasets/uisp/tripitaka-siamrath" rel="noopener">uisp/tripitaka-siamrath</a>
    เลขเล่มและหน้าตามฉบับสยามรัฐ อ้างอิงในรูป "เล่ม 13 ข้อ 521" เพื่อให้เปิดตรวจกับฉบับพิมพ์ได้</p>
    <h2>คำตอบมาจากไหน</h2>
    <ol>
      <li>AI ค้นตัวบทที่เกี่ยวข้องจากฐานข้อมูลที่จัดตามเล่ม หมวด พระสูตร และข้อ</li>
      <li>เปิดอ่านข้อที่เกี่ยวข้อง แล้วเรียบเรียงคำตอบจากตัวบท โดยต้องอ้างเล่มและข้อทุกครั้ง</li>
      <li>หลังตอบ มีระบบตรวจอีกชั้นหนึ่งซึ่งไม่ใช่ AI ตรวจทุกอ้างอิงกับฐานข้อมูล และตรวจคำพูดในเครื่องหมายคำพูดว่าตรงกับตัวบทที่อ้าง
      แล้วแสดงสถานะของแต่ละอ้างอิง
        <ul>
          <li><b>อ่านตัวบทแล้ว</b>: AI ได้เปิดอ่านข้อนั้นจริง</li>
          <li><b>อ้างทั้งหมวด</b>: อ้างหมวดหรือพระสูตรทั้งชุด ตรงกับโครงสร้างของตัวบท</li>
          <li><b>ไม่มีอยู่จริง</b>: เล่มหรือข้อนั้นไม่มีในพระไตรปิฎก คำตอบจะติดธงไว้</li>
        </ul>
      </li>
    </ol>
    <h2>ข้อจำกัด</h2>
    <p>คำตอบเรียบเรียงโดย AI อาจสรุปผิด ตีความเกินตัวบท หรือไม่พบตัวบทที่เกี่ยวข้อง ควรอ่านตัวบทที่อ้างประกอบทุกครั้ง
    และปรึกษาครูบาอาจารย์ในเรื่องการปฏิบัติ คำตอบในเว็บนี้ไม่ใช่คำวินิจฉัยทางศาสนา</p>
    <h2>ละครสั้นและนาฬิกาภาวนา</h2>
    <p><a href="/drama">ละครสั้นจากพระไตรปิฎก</a> เล่าเรื่องตามเนื้อความในตัวบท แต่ละตอนบอกเล่มและข้อที่มา
    ส่วน<a href="/timer">นาฬิกาจับเวลาเดินจงกรมและนั่งสมาธิ</a> ตั้งรอบเดินและนั่งได้ มีเสียงระฆังและเสียงบอกเมื่อเปลี่ยนอิริยาบถ</p>
    <h2>ผู้จัดทำและการแจ้งข้อผิดพลาด</h2>
    <p>เว็บนี้จัดทำและดูแลโดยเพจ Facebook <a href="{FACEBOOK}" rel="noopener"><b>ธรรมะมีที่มา</b></a> หากพบคำตอบที่ไม่ตรงกับตัวบท อ้างอิงผิด
    หรือเนื้อหาในละครคลาดเคลื่อน แจ้งได้ทาง<a href="{FACEBOOK}" rel="noopener">ข้อความของเพจ ธรรมะมีที่มา</a> โปรดระบุคำถามหรือตอนที่พบด้วย</p>"""


@app.get("/about")
def about_page() -> HTMLResponse:
    desc = ("ที่มาของตัวบท วิธีที่ AI ตอบและตรวจอ้างอิงทุกข้อ และข้อจำกัดของพระไตรปิฎก AI "
            "เว็บถามตอบพระไตรปิฎกภาษาไทย เพื่อการศึกษา ไม่แสวงหากำไร")
    data = {"@type": "AboutPage", "name": "เกี่ยวกับพระไตรปิฎก AI", "url": SITE + "/about", "inLanguage": "th",
            "isPartOf": {"@type": "WebSite", "name": "พระไตรปิฎก AI", "url": SITE + "/"}, "publisher": PUBLISHER}
    return doc("/about", "เกี่ยวกับพระไตรปิฎก AI · ที่มาของตัวบทและวิธีตรวจคำตอบ", desc, ABOUT_BODY, data)


@app.get("/sitemap.xml")
def sitemap() -> Response:
    """Built from the pages and dramas.json, so a new episode is listed as soon as it is added."""
    urls = [*PAGES, "/about", *(f"/drama/{k}" for k in EPISODES)]
    xml = ('<?xml version="1.0" encoding="UTF-8"?>\n<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
           + "".join(f"  <url><loc>{SITE}{u}</loc></url>\n" for u in urls) + "</urlset>\n")
    return Response(xml, media_type="application/xml")


def client_ip(request: Request) -> str:
    """The address the daily limit counts. Behind Vercel / a proxy, request.client is the proxy: use the first
    X-Forwarded-For hop (Vercel overwrites that header, so a client cannot set it). An IPv6 address counts as its
    /64 network: one home or phone line gets a whole /64 and could otherwise ask from a new address every time."""
    fwd = request.headers.get("x-forwarded-for", "")
    ip = fwd.split(",")[0].strip() if fwd else (request.client.host if request.client else "unknown")
    try:
        if ipaddress.ip_address(ip).version == 6:
            return str(ipaddress.ip_network(f"{ip}/64", strict=False))
    except ValueError:
        pass
    return ip


@app.get("/api/ping")
def ping() -> dict:
    """Touches the database, so a daily cron keeps a free AuraDB instance from being deleted; clears old limits."""
    n = q.get_driver().execute_query("MATCH (v:Volume) RETURN count(v) AS n").records[0]["n"]
    forget_old_limits()
    return {"ok": True, "volumes": n}


@app.get("/api/stats")
def stats(request: Request) -> dict:
    return {"answered": answered(), "remaining": limiter.remaining(client_ip(request)), "limit": RATE_LIMIT}


@app.get("/api/health")
def health() -> dict:
    return {"ok": True}


@app.get("/api/volumes")
def volumes() -> list[dict]:
    return q.list_volumes()


@app.get("/api/toc/{volume}")
def toc(volume: int) -> dict:
    t = q.volume_toc(volume)
    if t is None:
        raise HTTPException(404, f"ไม่มีเล่ม {volume} ในระบบ")
    return t


_KEY = re.compile(r"(\d+)(?:\.(\d+))?:(\d+)(?:-(\d+))?")   # "10:274", "33.2:5-9"


@app.get("/api/passage/{key}")
def passage(key: str) -> dict:
    m = _KEY.fullmatch(key)
    if not m:
        raise HTTPException(400, "รูปแบบอ้างอิงไม่ถูกต้อง")
    vol, part, a = int(m.group(1)), int(m.group(2) or 1), int(m.group(3))
    b = int(m.group(4)) if m.group(4) else a
    if b < a or b - a >= MAX_RANGE:
        raise HTTPException(400, "ช่วงข้อไม่ถูกต้อง")

    if b > a:
        refs = [ref_key(vol, n, part) for n in range(a, b + 1)]
        found = q.get_passages(refs)
        if len(found) != len(refs):
            raise HTTPException(404, "ไม่พบบางข้อในช่วงนี้")
        items = [found[r] for r in refs]
        # common path of all items (context › unit › sections)
        paths = [q.full_path(i["sutta"], i["context"], i["section_path"]) for i in items]
        common: list[str] = []
        for xs in zip(*paths):
            if all(x == xs[0] for x in xs):
                common.append(xs[0])
            else:
                break
        return {
            "kind": "range", "key": key, "volume": vol,
            "citation": f"{citation_prefix(vol, part)} ข้อ {a}–{b}", "path": common,
            "items": [{"ref": i["ref"], "citation": i["citation"], "para_no": split_ref(i["ref"])[2],
                       "path": p[len(common):], "snippet": i["text"][:160]} for i, p in zip(items, paths)],
        }

    ref = ref_key(vol, a, part)
    p = q.get_passage(ref)
    if p is None:
        raise HTTPException(404, f"ไม่พบ {format_ref(ref)}")
    c = q.get_context(ref) or {}
    s = p["sutta"]
    return {
        "kind": "passage", "key": ref, "volume": vol, "citation": p["citation"], "para_no": p["para_no"],
        "text": p["text"], "trailer": p.get("trailer") or "", "page_start": p["page_start"], "page_end": p["page_end"],
        "sutta": {k: s.get(k) for k in ("id", "title", "nikaya_no", "first_para", "last_para", "synthetic")},
        "path": q.full_path(s["title"], p["context"], p["section_path"]),
        "unit_range": (ref_key(vol, s["first_para"], part) + f"-{s['last_para']}"
                       if s["last_para"] > s["first_para"] else None),
        "prev": c.get("prev"), "next": c.get("next"), "outline": c.get("sutta_outline", []),
    }


@app.post("/api/chat")
def chat(body: ChatIn, request: Request) -> StreamingResponse:
    try:
        # the address first, so one that is already over its limit cannot use up everyone's share
        own_ok = limiter.allow(client_ip(request))
        site_ok = own_ok and site_budget.allow(SITE_KEY)
    except Exception:
        log.exception("quota check failed; refusing the question")
        raise HTTPException(503, "ระบบตรวจโควตาขัดข้องชั่วคราว ลองใหม่อีกสักครู่")
    if not own_ok:
        raise HTTPException(429, f"วันนี้ถามครบ {RATE_LIMIT} คำถามแล้ว พรุ่งนี้มาถามต่อได้นะ")
    if not site_ok:
        raise HTTPException(429, "วันนี้มีผู้ถามครบจำนวนที่เว็บรับได้แล้ว พรุ่งนี้มาถามต่อได้นะ")
    history = [t.model_dump() for t in body.history][-MAX_HISTORY_MESSAGES:]
    jid = uuid.uuid4().hex
    try:
        jobs.create(jid)
    except Exception:
        log.exception("could not create the job; answering live only")
        jid = None
    out: queue.Queue = queue.Queue()
    threading.Thread(target=write_answer, args=(jid, body.question.strip(), history, out), daemon=True).start()
    return StreamingResponse(relay(jid, out), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@app.post("/api/chat/{jid}")
def resume(jid: str, body: ChatIn) -> dict:
    """The answer of a job, for a page whose live stream dropped. The page sends its question again (the server
    never stored it). Waits up to ~20 s while the job is being written; if its writer has gone quiet, this request
    writes the answer itself. A taken-over job is not counted against the daily limit a second time."""
    if not re.fullmatch(r"[0-9a-f]{32}", jid):
        raise HTTPException(404, "ไม่พบคำถามนี้")
    deadline = time.monotonic() + 20
    while True:
        j = jobs.get(jid)
        if j is None:
            raise HTTPException(404, "คำตอบนี้หมดอายุแล้ว กรุณาถามใหม่")
        if j["status"] != "running" or time.monotonic() > deadline:
            return job_view(j)
        if jobs.claim(jid):
            history = [t.model_dump() for t in body.history][-MAX_HISTORY_MESSAGES:]
            write_answer(jid, body.question.strip(), history)
            return job_view(jobs.get(jid) or {"status": "error", "error": CHAT_ERROR})
        time.sleep(1)


def main() -> None:
    import uvicorn

    from tipitaka_qa.embeddings import get_embeddings

    logging.basicConfig(level=logging.INFO)
    print(f"embeddings: {type(get_embeddings()).__name__}", flush=True)   # load once at startup
    uvicorn.run(app, host=os.getenv("HOST", "127.0.0.1"), port=int(os.getenv("PORT", "8000")))


if __name__ == "__main__":
    main()
