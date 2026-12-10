"""Per-request cost of HTTP Basic vs a session token on SurrealDB's HTTP /rpc endpoint.

    python3 measure.py /path/to/surreal [queries]

Starts `surreal start memory` on a free local port with throwaway credentials, defines a
database-level user, then times sequential `RETURN 1` queries three ways:
Basic for that user, Basic for root, and a Bearer token from one `signin`.
Every query's answer is checked (`RETURN 1` gives 1, status OK) before its time counts; the
script stops on the first error rather than timing it. Standard library only. Nothing leaves
127.0.0.1.
"""
import base64, json, socket, statistics, subprocess, sys, time, urllib.request

surreal, n = sys.argv[1], int(sys.argv[2]) if len(sys.argv) > 2 else 30
ROOT, USER = ("root", "root-throwaway-1"), ("writer", "writer-throwaway-1")
with socket.socket() as s:
    s.bind(("127.0.0.1", 0)); port = s.getsockname()[1]
base = f"http://127.0.0.1:{port}"
server = subprocess.Popen([surreal, "start", "--bind", f"127.0.0.1:{port}", "--user", ROOT[0], "--pass", ROOT[1], "memory"],
                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
H = {"Accept": "application/json", "Content-Type": "application/json", "Surreal-NS": "t", "Surreal-DB": "t"}
def basic(u, p): return "Basic " + base64.b64encode(f"{u}:{p}".encode()).decode()
def post(path, body, extra):
    req = urllib.request.Request(base + path, body if isinstance(body, bytes) else json.dumps(body).encode(), {**H, **extra})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.load(r)
def timed(auth, extra=None):
    out = []
    for _ in range(n):
        t = time.perf_counter()
        answer = post("/rpc", {"id": 1, "method": "query", "params": ["RETURN 1;", {}]}, {"Authorization": auth, **(extra or {})})
        out.append((time.perf_counter() - t) * 1000)
        # Time only real answers: an authentication error is fast and would flatter the result.
        if answer.get("error") or [r.get("status") for r in answer["result"]] != ["OK"] or answer["result"][0]["result"] != 1:
            raise SystemExit(f"query did not succeed: {json.dumps(answer)[:300]}")
    return statistics.median(out)
try:
    for _ in range(150):
        try: urllib.request.urlopen(base + "/health", timeout=1); break
        except Exception: time.sleep(0.1)
    post("/sql", f"DEFINE NAMESPACE t; USE NS t; DEFINE DATABASE t; USE DB t; DEFINE USER {USER[0]} ON DATABASE PASSWORD '{USER[1]}' ROLES EDITOR;".encode(),
         {"Authorization": basic(*ROOT), "Content-Type": "text/plain"})
    scoped = {"Surreal-Auth-NS": "t", "Surreal-Auth-DB": "t"}
    t = time.perf_counter()
    token = post("/rpc", {"id": 1, "method": "signin", "params": [{"user": USER[0], "pass": USER[1], "ns": "t", "db": "t"}]}, {})["result"]
    signin_ms = (time.perf_counter() - t) * 1000
    token = token["access"] if isinstance(token, dict) else token
    if not isinstance(token, str) or not token:
        raise SystemExit("signin did not return a token")
    version = subprocess.run([surreal, "version"], capture_output=True, text=True).stdout.split()[0]
    print(json.dumps({"surreal": version, "queries": n,
                      "median_ms": {"basic_database_user": round(timed(basic(*USER), scoped), 1),
                                    "basic_root": round(timed(basic(*ROOT)), 1),
                                    "bearer_token": round(timed("Bearer " + token), 1)},
                      "one_signin_ms": round(signin_ms, 1)}))
finally:
    server.terminate(); server.wait()
