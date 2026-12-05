import json

import pytest
from fastapi.testclient import TestClient

from tipitaka_qa.api import server
from tipitaka_qa.api.server import app, tokenize_answer
from tipitaka_qa.verify.citations import verify

client = TestClient(app)


class Quota:
    """Stands in for the database-backed daily limiter: allows `n` questions in all."""
    def __init__(self, n: int):
        self.n = n

    def allow(self, ip: str) -> bool:
        self.n -= 1
        return self.n >= 0

    def remaining(self, ip: str) -> int:
        return max(0, self.n)


class MemJobs:
    """Stands in for the database-backed job store."""
    def __init__(self):
        self.d = {}

    def create(self, jid):
        self.d[jid] = {"id": jid, "status": "running", "steps": "[]", "beat": server._now_ms(), "claims": 0}

    def update(self, jid, **f):
        self.d[jid].update(f, beat=server._now_ms())

    def get(self, jid):
        return dict(self.d[jid]) if jid in self.d else None

    def claim(self, jid):
        j = self.d.get(jid)
        if j and j["status"] == "running" and j["beat"] < server._now_ms() - server.STALE_MS and j["claims"] < server.MAX_CLAIMS:
            j.update(beat=server._now_ms(), claims=j["claims"] + 1)
            return True
        return False


@pytest.fixture(autouse=True)
def _no_counting(monkeypatch):
    monkeypatch.setattr(server, "count_answer", lambda: None)   # tests must not touch the site's answer count
    monkeypatch.setattr(server, "site_budget", Quota(1000))       # nor the site-wide daily budget
    monkeypatch.setattr(server, "jobs", MemJobs())                # nor the database's job store


def _events(text: str) -> list[tuple[str, dict]]:
    out = []
    for block in text.strip().split("\n\n"):
        lines = dict(line.split(": ", 1) for line in block.split("\n"))
        out.append((lines["event"], json.loads(lines["data"])))
    return out


def test_tokenize_answer():
    text, groups = tokenize_answer("ก [เล่ม 10 ข้อ 274] ข [เล่ม 10 ข้อ 274–287, 290] ค เล่ม 20 ข้อ 505")
    assert text == "ก ⟦0⟧ ข ⟦1⟧ ค ⟦2⟧"
    assert groups == [["10:274"], ["10:274-287", "10:290"], ["20:505"]]


def test_index_and_static():
    r = client.get("/")
    assert r.status_code == 200 and "พระไตรปิฎก AI" in r.text
    assert client.get("/static/app.js").status_code == 200


def test_chat_streams_steps_tokens_and_verified_final(monkeypatch):
    fake_db = {"10:274": {"ref": "10:274", "citation": "เล่ม 10 ข้อ 274", "sutta": "มหาสติปัฏฐานสูตร",
                          "section_path": ["กายานุปัสสนา", "อานาปานบรรพ"], "text": "มีสติหายใจออก",
                          "page_start": 216, "page_end": 217}}
    answer = "มีสติหายใจออก [เล่ม 10 ข้อ 274] และ [เล่ม 10 ข้อ 999]"
    result = verify(answer, [("get_passage", "[เล่ม 10 ข้อ 274] ...")],
                    lookup=lambda refs: {r: fake_db[r] for r in refs if r in fake_db})

    def fake_stream(question, history):
        assert question == "ถาม" and history == [{"role": "user", "content": "ก่อนหน้า"}]
        yield {"type": "tool_call", "name": "search", "args": {"query": "สติ"}}
        yield {"type": "token", "text": "มีสติ"}
        yield {"type": "final", "result": result, "steps": 1}

    monkeypatch.setattr("tipitaka_qa.agent.core.stream_ask", fake_stream)
    monkeypatch.setattr(server, "limiter", Quota(100))
    r = client.post("/api/chat", json={"question": " ถาม ", "history": [{"role": "user", "content": "ก่อนหน้า"}]})
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/event-stream")
    events = _events(r.text)
    assert [e for e, _ in events] == ["job", "step", "token", "final"]
    jid = events[0][1]["id"]
    assert events[1][1]["text"] == "ค้นหา “สติ”"
    final = events[3][1]
    assert final["answer"] == "มีสติหายใจออก ⟦0⟧ และ ⟦1⟧"
    assert final["citations"] == [["10:274"], ["10:999"]]
    assert final["cards"]["10:274"]["status"] == "verified"
    assert final["cards"]["10:999"]["status"] == "invalid"
    assert final["history_text"] == answer
    # the answer was also kept, for a page whose stream dropped
    kept = client.post(f"/api/chat/{jid}", json={"question": "ถาม"}).json()
    assert kept["status"] == "done" and kept["final"] == final and kept["steps"][0]["text"] == "ค้นหา “สติ”"


def test_resume_takes_over_a_job_whose_writer_went_quiet(monkeypatch):
    def fake_stream(question, history):
        assert question == "ถาม" and history == [{"role": "user", "content": "ก่อนหน้า"}]
        yield {"type": "final", "result": verify("ตอบ", [], lookup=lambda refs: {}), "steps": 0}

    monkeypatch.setattr("tipitaka_qa.agent.core.stream_ask", fake_stream)
    server.jobs.create("a" * 32)
    server.jobs.d["a" * 32]["beat"] -= server.STALE_MS + 1         # its server was frozen a while ago
    r = client.post("/api/chat/" + "a" * 32, json={"question": "ถาม", "history": [{"role": "user", "content": "ก่อนหน้า"}]})
    assert r.status_code == 200 and r.json()["status"] == "done" and r.json()["final"]["history_text"] == "ตอบ"
    assert server.jobs.d["a" * 32]["claims"] == 1
    assert client.post("/api/chat/" + "b" * 32, json={"question": "ถาม"}).status_code == 404   # unknown or expired
    assert client.post("/api/chat/not-an-id", json={"question": "ถาม"}).status_code == 404


def test_chat_error_becomes_error_event(monkeypatch):
    def boom(question, history):
        raise RuntimeError("upstream down")
        yield  # pragma: no cover

    monkeypatch.setattr("tipitaka_qa.agent.core.stream_ask", boom)
    monkeypatch.setattr(server, "limiter", Quota(100))
    events = _events(client.post("/api/chat", json={"question": "ถาม"}).text)
    assert events[-1][0] == "error" and "upstream" not in events[-1][1]["message"]


def test_chat_validation_and_rate_limit(monkeypatch):
    monkeypatch.setattr("tipitaka_qa.agent.core.stream_ask", lambda q, h: iter(()))
    monkeypatch.setattr(server, "limiter", Quota(2))
    assert client.post("/api/chat", json={"question": ""}).status_code == 422
    assert client.post("/api/chat", json={"question": "ก" * 501}).status_code == 422
    assert client.post("/api/chat", json={"question": "a"}).status_code == 200
    assert client.post("/api/chat", json={"question": "b"}).status_code == 200
    assert client.post("/api/chat", json={"question": "c"}).status_code == 429


def test_site_budget_and_failing_quota(monkeypatch):
    monkeypatch.setattr("tipitaka_qa.agent.core.stream_ask", lambda q, h: iter(()))
    monkeypatch.setattr(server, "limiter", Quota(100))
    monkeypatch.setattr(server, "site_budget", Quota(1))
    assert client.post("/api/chat", json={"question": "a"}).status_code == 200
    r = client.post("/api/chat", json={"question": "b"})                 # everyone's share is used up
    assert r.status_code == 429 and "เว็บรับได้" in r.json()["detail"]

    class Broken:
        def allow(self, ip):
            raise RuntimeError("database down")
    monkeypatch.setattr(server, "limiter", Broken())
    assert client.post("/api/chat", json={"question": "c"}).status_code == 503   # refuse, never ask uncounted


def test_ipv6_counts_per_network():
    from starlette.requests import Request

    def req(ip):
        return Request({"type": "http", "headers": [(b"x-forwarded-for", ip.encode())], "client": None})
    assert server.client_ip(req("2001:db8:1:2:aaaa::1")) == server.client_ip(req("2001:db8:1:2:bbbb::9"))
    assert server.client_ip(req("2001:db8:1:2::1")) != server.client_ip(req("2001:db8:1:3::1"))
    assert server.client_ip(req("203.0.113.7, 10.0.0.1")) == "203.0.113.7"


from tests.test_graph import _graph_ready  # noqa: E402

graph = pytest.mark.skipif(not _graph_ready(), reason="Neo4j not running or volume 10 not loaded (v2)")


@graph
def test_passage_endpoint():
    d = client.get("/api/passage/10:274").json()
    assert d["kind"] == "passage" and d["citation"] == "เล่ม 10 ข้อ 274"
    assert d["path"] == ["ทีฆนิกาย มหาวรรค", "มหาสติปัฏฐานสูตร", "กายานุปัสสนา", "อานาปานบรรพ"]
    assert d["prev"]["ref"] == "10:273" and d["next"]["ref"] == "10:275"
    assert d["sutta"]["title"] == "มหาสติปัฏฐานสูตร" and d["unit_range"] == "10:273-300"
    assert any(o["title"] == "กายานุปัสสนา" for o in d["outline"])


@graph
def test_range_endpoint_and_errors():
    d = client.get("/api/passage/10:274-287").json()
    assert d["kind"] == "range" and len(d["items"]) == 14
    assert d["path"][-1] == "กายานุปัสสนา"
    assert client.get("/api/passage/10:999").status_code == 404
    assert client.get("/api/passage/10:325-335").status_code == 404
    assert client.get("/api/passage/abc").status_code == 400
    assert client.get("/api/passage/10:1-300").status_code == 400


@graph
def test_volumes_and_toc_endpoints():
    vols = client.get("/api/volumes").json()
    assert any(v["no"] == 10 and v["title"] == "ทีฆนิกาย มหาวรรค" for v in vols)
    toc = client.get("/api/toc/10").json()
    assert len(toc["units"]) == 10 and toc["units"][8]["title"] == "มหาสติปัฏฐานสูตร"
    assert client.get("/api/toc/99").status_code == 404


@graph
def test_book_part_passages_and_toc():
    d = client.get("/api/passage/33.2:1").json()
    assert d["citation"] == "เล่ม 33 พุทธวงศ์ ข้อ 1" and d["key"] == "33.2:1"
    assert "พุทธวงศ์" in d["path"]
    assert client.get("/api/passage/33:1").json()["citation"] == "เล่ม 33 ข้อ 1"   # main numbering unaffected
    r = client.get("/api/passage/33.3:1-3").json()
    assert r["citation"] == "เล่ม 33 จริยาปิฎก ข้อ 1–3" and [i["ref"] for i in r["items"]] == ["33.3:1", "33.3:2", "33.3:3"]
    toc = client.get("/api/toc/33").json()
    assert {u["part"] for u in toc["units"]} == {1, 2, 3}
    vols = {v["no"]: v for v in client.get("/api/volumes").json()}
    assert [p["name"] for p in vols[33]["parts"]] == ["พุทธวงศ์", "จริยาปิฎก"]


@graph
def test_daily_limit_and_counter_in_the_database(monkeypatch):
    from datetime import datetime
    from tipitaka_qa.graph import queries as q

    lim, ip = server.DailyLimiter(2), f"test-{datetime.now().timestamp()}"
    try:
        assert lim.remaining(ip) == 2
        assert [lim.allow(ip) for _ in range(3)] == [True, True, False]
        assert lim.remaining(ip) == 0
        assert lim.allow(ip + "-other")                       # another address has its own count
    finally:
        keys = [server.quota_key(x, server.today()) for x in (ip, ip + "-other")]
        q.get_driver().execute_query("MATCH (r:RateLimit) WHERE r.key IN $keys DELETE r", keys=keys)
    monkeypatch.setattr(server, "limiter", Quota(7))
    st = client.get("/api/stats").json()
    assert isinstance(st["answered"], int) and st["remaining"] == 7 and st["limit"] == server.RATE_LIMIT


def test_pages_render_whole():
    """Every page the sitemap lists comes back filled in: no template placeholder left, one h1, valid JSON-LD."""
    import re
    sm = client.get("/sitemap.xml")
    assert sm.status_code == 200 and sm.headers["content-type"].startswith("application/xml")
    paths = [u.removeprefix(server.SITE) or "/" for u in re.findall(r"<loc>([^<]+)</loc>", sm.text)]
    assert {"/", "/timer", "/chant", "/drama", "/about", "/drama/angulimala-1"} <= set(paths)
    for path in paths:
        html = client.get(path).text
        assert not re.search(r"__[A-Za-z_]+__|<!--(PAGE_JSONLD|DRAMA_ABOUT)-->", html), path
        assert len(re.findall(r"<h1[ >]", html)) == 1, path
        for block in re.findall(r'<script type="application/ld\+json">(.*?)</script>', html, re.S):
            json.loads(block)
    assert client.get("/drama/nope").status_code == 404


def test_episode_page_extras():
    """An episode page carries captions, the narration as text (in the page and the VideoObject), and ask-next links
    that only fill in the chat (rel=nofollow, URL-encoded)."""
    import re
    html = client.get("/drama/patacara-2").text
    assert '<track kind="subtitles" srclang="th"' in html and 'src="/videos/patacara-2.vtt"' in html
    assert "<h2>บทพากย์</h2>" in html and "ใจก็หลุดพ้น" in html
    asks = re.findall(r'<a rel="nofollow" href="/\?q=([^"]+)">', html)
    assert asks and all("%" in q and " " not in q for q in asks)
    data = json.loads(re.search(r'<script type="application/ld\+json">(.*?)</script>', html, re.S).group(1))
    video = next(x for x in data["@graph"] if x["@type"] == "VideoObject")
    assert "ใจก็หลุดพ้น" in video["transcript"]


def test_cache_and_security_headers():
    """Versioned assets cache for a year; the page and unversioned files revalidate; every response is nosniff."""
    v = client.get("/static/app.js?v=1")
    assert "immutable" in v.headers["cache-control"] and v.headers["x-content-type-options"] == "nosniff"
    for path in ("/", "/static/dramas.json"):
        assert client.get(path).headers["cache-control"] == "no-cache", path
    assert "immutable" not in client.get("/static/nope.js?v=1").headers.get("cache-control", "")
