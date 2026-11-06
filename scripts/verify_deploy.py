"""Check a deployed lab: the Worker serves the expected revision and every path needs a login.

    python3 scripts/verify_deploy.py https://hl-live-lab-staging.<sub>.workers.dev <sha>
"""

import sys
import time
import urllib.error
import urllib.request


def get(url: str, method: str = "GET") -> tuple[int, dict]:
    req = urllib.request.Request(url, method=method, data=b"{}" if method == "POST" else None,
                                 headers={"User-Agent": "live-lab-verify/1"})  # CF blocks Python-urllib's UA
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return r.status, dict(r.headers)
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers)


def main() -> None:
    base, sha = sys.argv[1].rstrip("/"), sys.argv[2]
    for _ in range(30):
        status, headers = get(base + "/live")
        if headers.get("X-Lab-Revision") == sha:
            break
        time.sleep(10)
    else:
        sys.exit(f"{base} never served revision {sha}")
    assert status == 401, f"/live without a session returned {status}"
    status, _ = get(base + "/api/live/session", "POST")
    assert status == 401, f"/api/live/session without a session returned {status}"
    print(f"{base}: revision {sha[:7]}, login required")


if __name__ == "__main__":
    main()
