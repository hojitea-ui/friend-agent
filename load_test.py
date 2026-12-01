"""서비스 URL에 동시 요청을 보내고 응답 코드와 응답 시간을 요약한다.
사용법: python load_test.py <서비스 URL>/slow 50
"""
import sys
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor

url = sys.argv[1]
total = int(sys.argv[2]) if len(sys.argv) > 2 else 50


def send(_):
    start = time.time()
    try:
        with urllib.request.urlopen(url, timeout=120) as response:
            code = str(response.status)
    except urllib.error.HTTPError as error:
        code = str(error.code)
    except Exception:
        code = "연결 실패"
    return code, time.time() - start


with ThreadPoolExecutor(max_workers=total) as pool:
    results = list(pool.map(send, range(total)))

counts = {}
for code, _ in results:
    counts[code] = counts.get(code, 0) + 1
times = sorted(seconds for _, seconds in results)
print(f"보낸 요청: {total}개")
print("응답 코드별 개수:", counts)
print(f"응답 시간: p50 {times[len(times) // 2]:.1f}초, p95 {times[int(len(times) * 0.95) - 1]:.1f}초, 최대 {times[-1]:.1f}초")
