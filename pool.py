"""pool.py — proxy pool on SQLite, sized for millions, flat in memory.

Why a database instead of a list: at 5,000,000 entries a Python list of
strings costs roughly 350 MB before a single health record, and the panel
runs in 512 MB. SQLite keeps the working set on disk, answers the two hot
queries with an index, and survives a restart without a 300 MB JSON rewrite
on every save.

The two hot queries are:
    lease()   pick the fastest proxy that is not rate-limited, for a chat call
    live()    list proxies that passed a real request recently, for export

Both hit `health`, which is keyed (proxy_id, lane) because a proxy can be
alive on one lane and dead on another.

Tuning knobs (env):
    NEXORA_PROXY_MAX       hard row cap, default 5,000,000
    NEXORA_PROXY_DISK_MB   database budget before a trim, default 512
    NEXORA_PROXY_TIMEOUT   per-proxy validation timeout, default 25
"""
from __future__ import annotations

import os
import random
import socket
import ssl
import sqlite3
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor

MAX_ROWS = int(os.environ.get("NEXORA_PROXY_MAX", "5000000"))
# Ceiling is not a quota. The pool fills toward TARGET_ROWS and stops; the
# cap only exists so a runaway source cannot eat the disk.
TARGET_ROWS = int(os.environ.get("NEXORA_PROXY_TARGET", "200000"))
DISK_MB = int(os.environ.get("NEXORA_PROXY_DISK_MB", "512"))
PROBE_TIMEOUT = float(os.environ.get("NEXORA_PROXY_TIMEOUT", "25"))
PREFILTER = int(os.environ.get("NEXORA_PREFILTER", "300"))

SCHEMA = """
CREATE TABLE IF NOT EXISTS proxies (
    id      INTEGER PRIMARY KEY,
    url     TEXT UNIQUE NOT NULL,
    added   INTEGER NOT NULL,
    source  TEXT
);
CREATE TABLE IF NOT EXISTS health (
    proxy_id INTEGER NOT NULL,
    lane     TEXT NOT NULL,
    alive    INTEGER NOT NULL DEFAULT 1,
    checked  INTEGER NOT NULL DEFAULT 0,
    ms       INTEGER NOT NULL DEFAULT 0,
    fails    INTEGER NOT NULL DEFAULT 0,
    requests INTEGER NOT NULL DEFAULT 0,
    tokens   INTEGER NOT NULL DEFAULT 0,
    next_free REAL NOT NULL DEFAULT 0,
    PRIMARY KEY (proxy_id, lane)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS idx_health_live ON health(alive, ms);
CREATE INDEX IF NOT EXISTS idx_health_lane ON health(lane, alive, ms);
"""


class SqlPool:
    """Thread-safe proxy store. One writer lock, one connection per thread."""

    def __init__(self, path: str = "proxies.db", max_rows: int = MAX_ROWS,
                 target_rows: int = TARGET_ROWS):
        self.path = path
        self.max_rows = max(1, int(max_rows))
        self.target = max(1000, min(int(target_rows), self.max_rows))
        self._local = threading.local()
        self._write_lock = threading.RLock()
        self._openers: OrderedDict[str, urllib.request.OpenerDirector] = OrderedDict()
        self._openers_lock = threading.Lock()
        self._cursor = 0
        self._init()

    # ------------------------------------------------------------- plumbing

    def _conn(self) -> sqlite3.Connection:
        conn = getattr(self._local, "conn", None)
        if conn is None:
            conn = sqlite3.connect(self.path, timeout=30, check_same_thread=False)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute("PRAGMA busy_timeout=15000")
            conn.execute("PRAGMA temp_store=MEMORY")
            self._local.conn = conn
        return conn

    def _init(self) -> None:
        conn = self._conn()
        with self._write_lock:
            conn.executescript(SCHEMA)
            conn.commit()

    def close(self) -> None:
        conn = getattr(self._local, "conn", None)
        if conn is not None:
            try:
                conn.close()
            finally:
                self._local.conn = None

    def size_bytes(self) -> int:
        total = 0
        for suffix in ("", "-wal", "-shm"):
            try:
                total += os.path.getsize(self.path + suffix)
            except OSError:
                continue
        return total

    # ---------------------------------------------------------------- writes

    @staticmethod
    def normalise(raw: str) -> str:
        """Accept every shape a proxy list or a vendor hands over.

        host:port                  -> http://host:port
        host:port:user:pass        -> http://user:pass@host:port
        scheme://[user:pass@]hp    -> unchanged
        """
        line = (raw or "").strip().strip(",")
        if not line or line.startswith("#"):
            return ""
        if "://" in line:
            return line
        parts = line.split(":")
        if len(parts) == 4 and parts[1].isdigit():
            host, port, user, pw = parts
            return f"http://{user}:{pw}@{host}:{port}"
        return "http://" + line

    def add(self, lines: list[str], source: str = "") -> int:
        """Insert host:port lines, dedupe, then hold the row cap."""
        now = int(time.time())
        rows = []
        seen = set()
        for raw in lines:
            line = self.normalise(raw)
            if not line or line.startswith("#"):
                continue
            scheme = line.split("://", 1)[0].lower()
            if scheme.startswith("socks"):
                continue  # urllib has no SOCKS transport without PySocks
            if ":" not in line.rsplit("://", 1)[-1]:
                continue
            if line in seen:
                continue
            seen.add(line)
            rows.append((line, now, source[:40]))
        if not rows:
            return 0
        conn = self._conn()
        with self._write_lock:
            before = conn.total_changes
            conn.executemany(
                "INSERT OR IGNORE INTO proxies(url, added, source) VALUES (?,?,?)", rows)
            conn.commit()
            added = conn.total_changes - before
        if added:
            self._enforce_cap()
        return added

    def add_many(self, lines: list[str], source: str = "") -> dict:
        total_before = self.count()
        added = self.add(lines, source=source)
        return {"added": added,
                "skipped": len([x for x in lines if (x or "").strip()]) - added,
                "total": self.count(), "before": total_before}

    def _enforce_cap(self) -> int:
        over = self.count() - self.max_rows
        if over <= 0:
            return 0
        return self._delete_worst(min(over, 50_000))

    def _delete_worst(self, n: int) -> int:
        """Drop never-validated first, then stale, then slowest."""
        if n <= 0:
            return 0
        conn = self._conn()
        with self._write_lock:
            ids = [r[0] for r in conn.execute(
                """SELECT p.id FROM proxies p
                   LEFT JOIN health h ON h.proxy_id = p.id AND h.alive = 1
                   GROUP BY p.id
                   ORDER BY (h.proxy_id IS NULL) DESC,
                            COALESCE(h.checked, 0) ASC,
                            COALESCE(h.ms, 999999) DESC
                   LIMIT ?""", (int(n),)).fetchall()]
            if not ids:
                return 0
            marks = ",".join("?" * len(ids))
            conn.execute(f"DELETE FROM health WHERE proxy_id IN ({marks})", ids)
            conn.execute(f"DELETE FROM proxies WHERE id IN ({marks})", ids)
            conn.commit()
        return len(ids)

    def trim(self, budget_mb: int | None = None) -> dict:
        """Keep the database inside the disk budget and the row cap."""
        budget = (budget_mb if budget_mb is not None else DISK_MB) * 1024 * 1024
        before_rows, before_bytes = self.count(), self.size_bytes()
        dropped = 0
        while self.size_bytes() > budget and self.count() > 1000:
            step = max(1000, self.count() // 10)
            gone = self._delete_worst(step)
            dropped += gone
            if not gone:
                break
        dropped += self._enforce_cap()
        if dropped:
            conn = self._conn()
            with self._write_lock:
                conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        return {"dropped": dropped, "rows_before": before_rows,
                "rows_after": self.count(),
                "bytes_before": before_bytes, "bytes_after": self.size_bytes()}

    # ---------------------------------------------------------------- reads

    def count(self, alive: bool | None = None, lane: str | None = None) -> int:
        conn = self._conn()
        if alive is None:
            return int(conn.execute("SELECT COUNT(*) FROM proxies").fetchone()[0])
        if alive:
            row = conn.execute(
                "SELECT COUNT(DISTINCT proxy_id) FROM health WHERE alive=1"
                + (" AND lane=?" if lane else ""),
                ((lane,) if lane else ())).fetchone()
        else:
            row = conn.execute(
                "SELECT COUNT(*) FROM (SELECT proxy_id FROM health"
                " WHERE alive=0" + (" AND lane=?" if lane else "")
                + " GROUP BY proxy_id HAVING SUM(alive)=0)",
                ((lane,) if lane else ())).fetchone()
        return int(row[0])

    def opener(self, proxy: str | None):
        key = proxy or ""
        with self._openers_lock:
            hit = self._openers.get(key)
            if hit is not None:
                self._openers.move_to_end(key)
                return hit
        if proxy:
            opener = urllib.request.build_opener(
                urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
        else:
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with self._openers_lock:
            self._openers[key] = opener
            if len(self._openers) > 256:
                self._openers.popitem(last=False)
        return opener

    def lease(self, lane: str, quota: int = 1,
              window: float = 20.0) -> tuple[str | None, float]:
        """Return (proxy, wait). proxy None means direct; wait < 0 means dry."""
        now = time.time()
        conn = self._conn()
        row = conn.execute(
            """SELECT p.url, h.next_free, h.ms FROM health h
               JOIN proxies p ON p.id = h.proxy_id
               WHERE h.lane=? AND h.alive=1
               ORDER BY h.next_free ASC, h.ms ASC LIMIT 1""", (lane,)).fetchone()
        if row is None:
            return None, 0.0
        url, next_free, _ms = row[0], float(row[1] or 0), row[2]
        wait = max(0.0, next_free - now)
        slot = window / max(1, int(quota))
        with self._write_lock:
            conn.execute(
                """UPDATE health SET next_free=?
                   WHERE lane=? AND proxy_id=(SELECT id FROM proxies WHERE url=?)""",
                (max(now, next_free) + slot, lane, url))
            conn.commit()
        return url, wait

    def report(self, lane: str, proxy: str | None, status: int,
               tokens: int = 0, ms: int = 0) -> None:
        if proxy is None:
            return  # direct is not a pool member
        conn = self._conn()
        now = int(time.time())
        with self._write_lock:
            pid = conn.execute("SELECT id FROM proxies WHERE url=?",
                               (proxy,)).fetchone()
            if pid is None:
                return
            ok = 200 <= status < 300
            if ok:
                conn.execute(
                    """INSERT INTO health(proxy_id, lane, alive, checked, ms,
                                          fails, requests, tokens, next_free)
                       VALUES (?,?,1,?,?,0,1,?,0)
                       ON CONFLICT(proxy_id, lane) DO UPDATE SET
                         alive=1, checked=excluded.checked, ms=excluded.ms,
                         fails=0, requests=requests+1, tokens=tokens+excluded.tokens""",
                    (pid[0], lane, now, ms, tokens))
            else:
                conn.execute(
                    """INSERT INTO health(proxy_id, lane, alive, checked, ms,
                                          fails, requests, tokens, next_free)
                       VALUES (?,?,0,?,?,1,1,?,?)
                       ON CONFLICT(proxy_id, lane) DO UPDATE SET
                         alive=0, checked=excluded.checked, ms=excluded.ms,
                         fails=fails+1, requests=requests+1,
                         next_free=excluded.next_free""",
                    (pid[0], lane, now, ms, tokens,
                     time.time() + (20.0 if status == 429 else 0.0)))
            conn.commit()

    # ------------------------------------------------------------ validation

    def _slice(self, size: int, lane: str | None = None) -> list[tuple[int, str]]:
        """Random ids, not a sequential cursor.

        A public list is appended in source order, and the first rows of every
        source are the oldest IPs — the worst proxies in the file. Walking by
        id spends whole cycles on them. Random ids hit the whole table evenly
        and cost one index lookup each.

        When `lane` is set, rows this lane already killed twice are skipped and
        the slice tops itself up, so a caller asking for 3000 always gets 3000
        candidates that are still worth a probe.
        """
        conn = self._conn()
        lo, hi = conn.execute("SELECT MIN(id), MAX(id) FROM proxies").fetchone()
        if not lo:
            return []
        wanted = min(size, self.count())
        picked: dict[int, str] = {}
        dead: set[int] = set()
        for _ in range(12):
            if len(picked) >= wanted:
                break
            need = wanted - len(picked)
            ids = [random.randint(lo, hi) for _ in range(max(need * 3, 64))]
            marks = ",".join("?" * len(ids))
            for row in conn.execute(
                    f"SELECT id, url FROM proxies WHERE id IN ({marks})", ids):
                pid = int(row[0])
                if pid not in picked:
                    picked[pid] = str(row[1])
            if lane and len(picked) < wanted:
                pool_ids = list(picked)
                marks = ",".join("?" * len(pool_ids))
                dead |= {int(r[0]) for r in conn.execute(
                    f"""SELECT proxy_id FROM health
                        WHERE lane=? AND alive=0 AND fails>=2
                          AND proxy_id IN ({marks})""",
                    [lane] + pool_ids)}
                for pid in dead:
                    picked.pop(pid, None)
        out = [(pid, url) for pid, url in picked.items() if pid not in dead]
        return out[:wanted]

    def validate_batch(self, lane: str, provider: dict, workers: int = 48,
                       size: int = 400, timeout: float = PROBE_TIMEOUT,
                       prefilter: bool = True, deadline: float | None = None) -> dict:
        targets = self._slice(size, lane)
        if not targets:
            return {"lane": lane, "checked": 0, "alive": 0, "total": 0}
        return self._probe(lane, provider, targets, workers, timeout, prefilter,
                           deadline=deadline)

    def validate_lane(self, lane: str, provider: dict | None = None, workers: int = 32,
                      limit: int | None = None,
                      timeout: float = PROBE_TIMEOUT,
                      prefilter: bool = True,
                      rotating: bool = False,
                      deadline: float | None = None) -> dict:
        if rotating:
            targets = self._slice(int(limit) if limit else 400, lane)
        else:
            conn = self._conn()
            rows = conn.execute(
                "SELECT id, url FROM proxies ORDER BY id LIMIT ?",
                (int(limit) if limit else self.max_rows,)).fetchall()
            targets = [(int(r[0]), str(r[1])) for r in rows]
        return self._probe(lane, provider, targets, workers, timeout, prefilter,
                           deadline=deadline)

    # ------------------------------------------------------------- prefilter
    #
    # A public proxy list is 1-4% alive. Probing all of them with a model call
    # caps throughput at a few per second and couples proxy health to whichever
    # provider answered. The canary is one CONNECT, one TLS handshake and one
    # small GET: the same throughput as the old tunnel prefilter, but it also
    # proves the proxy can carry a real request.

    @staticmethod
    def _host_port(url: str) -> tuple[str, int] | None:
        scheme, _, rest = url.partition("://")
        rest = rest.rpartition("@")[2]          # credentials are not the host
        host, sep, port = rest.partition("/")[0].rpartition(":")
        if not sep:
            # https://host/path has no port in it, but it does have one.
            host = rest.partition("/")[0]
            default = 80 if scheme == "http" else 443
            return (host, default) if host else None
        try:
            return host, int(port)
        except ValueError:
            return None

    # A proxy is alive if it carries a real HTTPS request to a real host. That
    # has nothing to do with any AI lane: a model call mixes proxy health with
    # provider health, and a provider having a bad day marks good proxies dead.
    # The canary is a small neutral page over TLS, so a proxy that MITMs, lies
    # about CONNECT, or returns a captive portal fails the handshake or the
    # body check.
    CANARIES = [
        ("api.ipify.org", 443, "/", b"{"),
        ("httpbin.org", 443, "/get", b"httpbin"),
        ("www.cloudflare.com", 443, "/cdn-cgi/trace", b"h="),
    ]
    CANARY_UA = "nexora-proxycheck/1"
    SSL_CTX = ssl.create_default_context()

    def canary(self, url: str, timeout: float = 8.0, index: int = 0):
        """Fetch a neutral canary through `url`. Returns (ok, ms, detail).

        Stage 1 is the CONNECT handshake. Stage 2 wraps the same socket in TLS
        and issues GET. Only a 2xx with a plausible body counts: a proxy that
        answers CONNECT 200 and then drops the tunnel is the common failure and
        the model probe used to call it alive.
        """
        hp = self._host_port(url)
        if not hp:
            return False, 0, "bad url"
        host, port = hp
        target = self.CANARIES[index % len(self.CANARIES)]
        t_host, t_port, t_path, marker = target
        started = time.time()
        sock = None
        try:
            sock = socket.create_connection((host, port), timeout=timeout)
            sock.settimeout(timeout)
            sock.sendall((f"CONNECT {t_host}:{t_port} HTTP/1.1\r\n"
                          f"Host: {t_host}:{t_port}\r\n"
                          f"User-Agent: {self.CANARY_UA}\r\n\r\n").encode())
            head = sock.recv(512)
            if not head.startswith(b"HTTP/"):
                return False, 0, "no connect reply"
            first = head.split(b"\r\n", 1)[0]
            if b" 200" not in first[:24]:
                return False, 0, "connect " + first.split(b" ")[1].decode("latin1", "replace") \
                    if len(first.split(b" ")) > 1 else "connect refused"
            # the tunnel is open; anything buffered after the header is body
            extra = b""
            if b"\r\n\r\n" in head:
                extra = head.split(b"\r\n\r\n", 1)[1]

            tls = self.SSL_CTX.wrap_socket(sock, server_hostname=t_host)
            sock = tls
            tls.sendall((f"GET {t_path} HTTP/1.1\r\n"
                         f"Host: {t_host}\r\n"
                         f"User-Agent: {self.CANARY_UA}\r\n"
                         "Accept: */*\r\nConnection: close\r\n\r\n").encode())
            buf = extra
            deadline = started + timeout
            while len(buf) < 8192 and time.time() < deadline:
                chunk = tls.recv(4096)
                if not chunk:
                    break
                buf += chunk
                if b"\r\n\r\n" in buf and marker in buf.split(b"\r\n\r\n", 1)[1]:
                    break
            ms = int((time.time() - started) * 1000)
            if not buf.startswith(b"HTTP/"):
                return False, ms, "no http reply"
            status_line = buf.split(b"\r\n", 1)[0]
            parts = status_line.split(b" ")
            if len(parts) < 2 or not parts[1].isdigit():
                return False, ms, "bad status line"
            code = int(parts[1])
            if not 200 <= code < 300:
                return False, ms, f"http {code}"
            body = buf.split(b"\r\n\r\n", 1)[1] if b"\r\n\r\n" in buf else b""
            if marker not in body:
                return False, ms, "empty body"
            return True, ms, "ok"
        except ssl.SSLError:
            return False, int((time.time() - started) * 1000), "tls"
        except socket.timeout:
            return False, int((time.time() - started) * 1000), "timeout"
        except Exception:
            return False, int((time.time() - started) * 1000), "refused"
        finally:
            if sock is not None:
                try:
                    sock.close()
                except Exception:
                    pass

    def _tunnel(self, url: str, target: tuple[str, int], timeout: float = 6.0) -> bool:
        hp = self._host_port(url)
        if not hp:
            return False
        host, port = hp
        try:
            with socket.create_connection((host, port), timeout=timeout) as sock:
                req = (f"CONNECT {target[0]}:{target[1]} HTTP/1.1\r\n"
                       f"Host: {target[0]}:{target[1]}\r\n\r\n").encode()
                sock.sendall(req)
                sock.settimeout(timeout)
                head = sock.recv(128)
                return head.startswith(b"HTTP/") and b" 200" in head[:24]
        except Exception:
            return False

    def _probe(self, lane: str, provider: dict | None,
               targets: list[tuple[int, str]], workers: int,
               timeout: float, prefilter: bool = True,
               deadline: float | None = None) -> dict:
        """Scan a batch with the canary, never past `deadline`.

        `provider` is kept for signature compatibility but is no longer used:
        a proxy's health is a property of the proxy, not of whichever model
        happened to be asked through it. The canary is a CONNECT plus a TLS
        GET to a neutral host, which is what "this proxy works" actually means.

        Both stages are chunked so the deadline is checked between batches. A
        24k batch on a 0.1-CPU free instance takes 40 minutes; without the
        deadline it would still be running when the next cycle starts.
        """
        def expired() -> bool:
            return deadline is not None and time.time() >= deadline

        conn = self._conn()
        alive = 0
        checked = 0
        width = max(1, workers)
        # canary() does the tunnel and the fetch in one socket, so there is no
        # cheap prefilter to run first: every candidate costs one attempt.
        with ThreadPoolExecutor(max_workers=width) as ex:
            for i in range(0, len(targets), width * 2):
                if expired():
                    break
                part = targets[i:i + width * 2]

                def one(item, idx=i):
                    pid, url = item
                    ok, ms, why = self.canary(url, timeout=timeout,
                                              index=pid + idx)
                    return pid, url, ok, ms, why

                for pid, url, ok, ms, why in ex.map(one, part):
                    alive += 1 if ok else 0
                    checked += 1
                    with self._write_lock:
                        conn.execute(
                            """INSERT INTO health(proxy_id, lane, alive, checked, ms,
                                                  fails, requests, tokens, next_free)
                               VALUES (?,?,?,?,?,?,0,0,0)
                               ON CONFLICT(proxy_id, lane) DO UPDATE SET
                                 alive=excluded.alive, checked=excluded.checked,
                                 ms=excluded.ms,
                                 fails=CASE WHEN excluded.alive=1 THEN 0
                                            ELSE health.fails + 1 END""",
                            (pid, lane, 1 if ok else 0, int(time.time()), ms,
                             0 if ok else 1))
                        conn.commit()
        return {"lane": lane, "checked": checked, "alive": alive,
                "tunnelled": alive, "scanned": len(targets),
                "prefiltered": len(targets), "budget_hit": expired(),
                "total": self.count(), "cursor": self._cursor}

    def check(self, urls: list[str], provider: dict | None = None,
              workers: int = 32, timeout: float = PROBE_TIMEOUT,
              prefilter: bool = True, deadline: float | None = None) -> dict:
        """Check an arbitrary list without touching the store.

        Standalone checker: paste a list, get a verdict per line, nothing
        written. Each line costs one canary fetch, so a proxy that answers is
        a proxy that works for every lane at once.
        """
        urls = [u.strip() for u in urls if u and u.strip()][:5000]

        def expired() -> bool:
            return deadline is not None and time.time() >= deadline

        rows = [{"url": u, "ok": False, "ms": 0, "stage": "pending"} for u in urls]

        def probe(idx_row):
            idx, row = idx_row
            ok, ms, why = self.canary(row["url"], timeout=timeout, index=idx)
            row.update({"ok": ok, "ms": ms, "stage": why})
            return row

        width = max(1, workers)
        with ThreadPoolExecutor(max_workers=width) as ex:
            for i in range(0, len(rows), width * 2):
                if expired():
                    break
                list(ex.map(probe, [(i + j, r) for j, r in enumerate(rows[i:i + width * 2])]))

        alive = sum(1 for r in rows if r["ok"])
        return {"checked": len(rows), "alive": alive, "rows": rows,
                "lane": "canary", "base": "https://api.ipify.org",
                "budget_hit": expired()}

    def recheck(self, lane: str, provider: dict | None = None, limit: int = 200,
                age: float = 1800.0, workers: int = 32,
                timeout: float = PROBE_TIMEOUT,
                deadline: float | None = None) -> dict:
        """Re-probe proxies that are currently marked alive.

        Export promises freshness; without this pass the promise decays to
        whatever the last scan happened to say.
        """
        cutoff = int(time.time() - age)
        rows = self._conn().execute(
            """SELECT p.id, p.url FROM health h JOIN proxies p ON p.id = h.proxy_id
               WHERE h.lane=? AND h.alive=1 AND h.checked<=?
               ORDER BY h.checked ASC LIMIT ?""",
            (lane, cutoff, int(limit))).fetchall()
        targets = [(int(r[0]), str(r[1])) for r in rows]
        if not targets:
            return {"checked": 0, "alive": 0, "rechecked": 0}
        out = self._probe(lane, provider, targets, workers, timeout, prefilter=True,
                          deadline=deadline)
        out["rechecked"] = len(targets)
        return out

    def purge_dead(self, age: float = 86_400.0, min_fails: int = 3,
                   limit: int = 50_000) -> int:
        """Delete proxies that are dead and have been dead for a while.

        `dead_drop` clears the floor when the pool is at the cap. This is the
        quieter housekeeping: a proxy that failed three times and has not been
        checked in a day is never coming back, and keeping it only slows every
        slice down.
        """
        cutoff = int(time.time() - max(3600.0, float(age)))
        conn = self._conn()
        with self._write_lock:
            ids = [r[0] for r in conn.execute(
                """SELECT p.id FROM proxies p JOIN health h ON h.proxy_id = p.id
                   GROUP BY p.id
                   HAVING SUM(h.alive) = 0 AND SUM(h.fails) >= ?
                      AND MAX(h.checked) <= ?
                   LIMIT ?""",
                (int(min_fails), cutoff, int(limit))).fetchall()]
            if not ids:
                return 0
            marks = ",".join("?" * len(ids))
            conn.execute(f"DELETE FROM health WHERE proxy_id IN ({marks})", ids)
            conn.execute(f"DELETE FROM proxies WHERE id IN ({marks})", ids)
            conn.commit()
        self._alive_cache = None
        return len(ids)

    def mark_alive(self, urls: list[str], lane: str, ms: int = 0) -> int:
        """Record proxies that answered somewhere else.

        A kaggle node has 4 vCPUs and no 0.1-CPU ceiling, so it can do the
        prefilter at a hundred scans a second and hand back only survivors.
        This is the receiving end of that split.
        """
        urls = [u for u in dict.fromkeys(urls) if u]
        if not urls:
            return 0
        conn = self._conn()
        now = int(time.time())
        hit = 0
        with self._write_lock:
            for url in urls:
                row = conn.execute("SELECT id FROM proxies WHERE url=?", (url,)).fetchone()
                if not row:
                    continue
                conn.execute(
                    """INSERT INTO health(proxy_id, lane, alive, checked, ms,
                                          fails, requests, tokens, next_free)
                       VALUES (?,?,1,?,?,0,0,0,0)
                       ON CONFLICT(proxy_id, lane) DO UPDATE SET
                         alive=1, checked=excluded.checked, ms=excluded.ms, fails=0""",
                    (int(row[0]), lane, now, int(ms)))
                hit += 1
            conn.commit()
        self._alive_cache = None
        return hit

    def mark_dead_urls(self, urls: list[str], lane: str) -> int:
        urls = [u for u in dict.fromkeys(urls) if u]
        if not urls:
            return 0
        conn = self._conn()
        now = int(time.time())
        hit = 0
        with self._write_lock:
            for url in urls:
                row = conn.execute("SELECT id FROM proxies WHERE url=?", (url,)).fetchone()
                if not row:
                    continue
                conn.execute(
                    """INSERT INTO health(proxy_id, lane, alive, checked, ms,
                                          fails, requests, tokens, next_free)
                       VALUES (?,?,0,?,0,1,0,0,0)
                       ON CONFLICT(proxy_id, lane) DO UPDATE SET
                         alive=0, checked=excluded.checked, ms=0,
                         fails=health.fails + 1""",
                    (int(row[0]), lane, now))
                hit += 1
            conn.commit()
        self._alive_cache = None
        return hit

    def mark_dead(self, lane: str, targets: list[tuple[int, str]]) -> int:
        """Record a stage-1 miss without spending a model call on it."""
        conn = self._conn()
        now = int(time.time())
        with self._write_lock:
            for pid, _url in targets:
                conn.execute(
                    """INSERT INTO health(proxy_id, lane, alive, checked, ms,
                                          fails, requests, tokens, next_free)
                       VALUES (?,?,0,?,0,1,0,0,0)
                       ON CONFLICT(proxy_id, lane) DO UPDATE SET
                         alive=0, checked=excluded.checked, ms=0,
                         fails=health.fails + 1""",
                    (pid, lane, now))
            conn.commit()
        return len(targets)

    # ---------------------------------------------------------------- output

    def live(self, limit: int = 500, masked: bool = True,
             max_age: float = 900.0, lane: str | None = None) -> list[dict]:
        """Only proxies that answered a real request inside `max_age`."""
        cutoff = int(time.time() - max_age)
        conn = self._conn()
        rows = conn.execute(
            """SELECT p.url, h.lane, h.ms, h.requests, h.checked
               FROM health h JOIN proxies p ON p.id = h.proxy_id
               WHERE h.alive=1 AND h.checked>=? AND (? IS NULL OR h.lane=?)
               ORDER BY h.ms ASC LIMIT ?""",
            (cutoff, lane, lane, int(limit))).fetchall()
        seen = set()
        out = []
        for row in rows:
            url = row["url"]
            if url in seen:
                continue
            seen.add(url)
            out.append({"proxy": self._mask(url) if masked else url,
                        "ms": row["ms"], "requests": row["requests"],
                        "checked": row["checked"], "lane": row["lane"]})
        return out

    @staticmethod
    def _mask(url: str) -> str:
        """Never show credentials. Export asks for masked=False and gets them;
        the UI and the logs only ever see this shape."""
        scheme, _, rest = url.partition("://")
        creds, at, hostport = rest.rpartition("@")
        host, _, port = hostport.rpartition(":")
        if len(host) > 9:
            host = host[:4] + "***" + host[-3:]
        tail = f"{host}:{port}"
        if at:
            tail = "***@" + tail
        return f"{scheme}://{tail}" if scheme else tail

    def dead_drop(self, min_fails: int = 2) -> int:
        conn = self._conn()
        with self._write_lock:
            ids = [r[0] for r in conn.execute(
                """SELECT proxy_id FROM health
                   GROUP BY proxy_id
                   HAVING SUM(alive)=0 AND SUM(fails) >= ?""", (int(min_fails),)).fetchall()]
            if not ids:
                return 0
            marks = ",".join("?" * len(ids))
            conn.execute(f"DELETE FROM health WHERE proxy_id IN ({marks})", ids)
            conn.execute(f"DELETE FROM proxies WHERE id IN ({marks})", ids)
            conn.commit()
        return len(ids)

    def stats(self, lane: str | None = None) -> dict:
        conn = self._conn()
        rows = conn.execute(
            """SELECT lane, COUNT(*) ips, SUM(alive) alive,
                      SUM(requests) requests, SUM(tokens) tokens
               FROM health WHERE (? IS NULL OR lane=?) GROUP BY lane""",
            (lane, lane)).fetchall()
        out = {}
        for row in rows:
            ms_rows = [r[0] for r in conn.execute(
                "SELECT ms FROM health WHERE lane=? AND alive=1 AND ms>0 ORDER BY ms",
                (row["lane"],)).fetchall()]
            p50 = ms_rows[len(ms_rows) // 2] if ms_rows else 0
            out[row["lane"]] = {
                "ips": int(row["ips"] or 0), "alive": int(row["alive"] or 0),
                "requests": int(row["requests"] or 0),
                "tokens": int(row["tokens"] or 0), "p50_ms": p50,
                "fastest_ms": ms_rows[0] if ms_rows else 0,
            }
        return out

    def alive_count(self, ttl: float = 30.0) -> int:
        """How many proxies are known alive right now, cached for `ttl`.

        The chat path asks this before every call. A COUNT over a 5M-row
        health table is not something to run per request, and the answer only
        needs to be roughly current to decide whether rotation is worth it.
        """
        now = time.time()
        cached = getattr(self, "_alive_cache", None)
        if cached and now - cached[0] < ttl:
            return cached[1]
        try:
            value = int(self._conn().execute(
                "SELECT COUNT(DISTINCT proxy_id) FROM health WHERE alive=1"
            ).fetchone()[0])
        except Exception:
            value = 0
        self._alive_cache = (now, value)
        return value

    def summary(self) -> dict:
        conn = self._conn()
        total = self.count()
        alive = int(conn.execute(
            "SELECT COUNT(DISTINCT proxy_id) FROM health WHERE alive=1").fetchone()[0])
        dead = int(conn.execute(
            """SELECT COUNT(*) FROM (SELECT proxy_id FROM health
               GROUP BY proxy_id HAVING SUM(alive)=0)""").fetchone()[0])
        ms_rows = [r[0] for r in conn.execute(
            "SELECT ms FROM health WHERE alive=1 AND ms>0 ORDER BY ms").fetchall()]
        return {
            "total": total, "alive": alive, "dead": dead,
            "unchecked": max(0, total - alive - dead),
            "p50_ms": ms_rows[len(ms_rows) // 2] if ms_rows else 0,
            "fastest_ms": ms_rows[0] if ms_rows else 0,
            "cap": self.max_rows,
            "target": self.target,
            "db_mb": round(self.size_bytes() / 1048576, 2),
        }

    def seed_text(self, limit_alive: int = 20_000,
                  limit_unchecked: int = 40_000) -> str:
        """What a cold start needs: every alive proxy, plus a working set.

        Alive alone is too thin when the pool is young. A restart that finds
        twenty alive and nothing else spends its first hour refetching lists it
        already had. Alive first, then a random slice of what was never
        checked, is the useful shape of the previous instance.
        """
        conn = self._conn()
        alive = [str(r[0]) for r in conn.execute(
            """SELECT p.url FROM health h JOIN proxies p ON p.id = h.proxy_id
               WHERE h.alive=1 GROUP BY p.id ORDER BY MIN(h.ms) ASC LIMIT ?""",
            (int(limit_alive),)).fetchall()]
        unchecked = [str(r[0]) for r in conn.execute(
            """SELECT p.url FROM proxies p
               LEFT JOIN health h ON h.proxy_id = p.id
               WHERE h.proxy_id IS NULL
               ORDER BY RANDOM() LIMIT ?""",
            (int(limit_unchecked),)).fetchall()]
        lines = alive + [u for u in unchecked if u not in set(alive)]
        return "\n".join(lines) + ("\n" if lines else "")

    def alive_text(self, limit: int = 20_000) -> str:
        """Durable seed: the alive set only, one URL per line.

        The database is scratch space on a host without a disk. What has value
        is the list of proxies that actually answered, and that list is small
        enough to keep in the repo with the panel's own store.
        """
        rows = self._conn().execute(
            """SELECT p.url, MIN(h.ms) AS best FROM health h
               JOIN proxies p ON p.id = h.proxy_id
               WHERE h.alive = 1
               GROUP BY p.id ORDER BY best ASC LIMIT ?""", (int(limit),)).fetchall()
        return "\n".join(str(r[0]) for r in rows) + ("\n" if rows else "")

    def export(self, limit: int = 500, max_age: float = 900.0,
               lane: str | None = None) -> str:
        rows = self.live(limit=limit, masked=False, max_age=max_age, lane=lane)
        return "\n".join(r["proxy"] for r in rows) + ("\n" if rows else "")

    def lanes(self) -> list[str]:
        conn = self._conn()
        return [r[0] for r in conn.execute(
            "SELECT DISTINCT lane FROM health ORDER BY lane").fetchall()]
