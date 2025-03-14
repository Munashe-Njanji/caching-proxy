# Benchmarks

These numbers come from [`bench/benchmark.py`](../bench/benchmark.py), run on the machine described
below. They show what the cache does under controlled conditions; they are not a claim about any
particular production workload. Rerun them on your own hardware with `make bench`.

## Method

- A local origin ([`bench/origin.py`](../bench/origin.py)) answers every request after a fixed
  **50 ms** delay, with a body of 1 KiB, 64 KiB or 1 MiB and `Cache-Control: max-age=300`.
- The origin, the proxy and the load generator are three separate processes on the same machine,
  talking over `127.0.0.1`. The load generator shares the CPUs with both servers, so absolute
  throughput is lower than it would be with a separate client machine.
- Each scenario sends 1,000 GET requests from 20 concurrent clients:
  - **Direct to origin**: no proxy, the baseline.
  - **Proxy, cold**: every request has a different query string, so every request is a miss. This
    is the proxy's overhead.
  - **Proxy, warm**: one request fills the cache, then every request is a hit.
- A fresh proxy is started for each body size, with persistence off and default limits
  (`--max-cache-bytes` 256 MiB).
- Peak RSS is the proxy process's `VmHWM` from `/proc`.

## Results

Run on Linux-6.18.44-fc-v3140-x86_64-with-glibc2.39, Python 3.13.18, 4 CPUs, 2026-12-20.
1000 requests per scenario, 20 concurrent clients, origin latency 50 ms, everything on 127.0.0.1.

| Scenario | Requests/s | p50 ms | p95 ms | p99 ms | Origin requests | Errors | Proxy peak RSS MiB |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Direct to origin, 1 KiB | 384 | 52.0 | 53.0 | 55.0 | 1000 | 0 | n/a |
| Proxy, cold (every request a miss), 1 KiB | 373 | 53.2 | 55.1 | 63.6 | 1000 | 0 | 45 |
| Proxy, warm (every request a hit), 1 KiB | 8,159 | 2.4 | 2.9 | 3.7 | 0 | 0 | 45 |
| Direct to origin, 64 KiB | 209 | 95.3 | 99.6 | 103.5 | 1000 | 0 | n/a |
| Proxy, cold (every request a miss), 64 KiB | 313 | 58.2 | 90.7 | 96.1 | 1000 | 0 | 107 |
| Proxy, warm (every request a hit), 64 KiB | 7,110 | 2.7 | 3.1 | 5.1 | 0 | 0 | 107 |
| Direct to origin, 1 MiB | 27 | 738.9 | 766.7 | 785.4 | 1000 | 0 | n/a |
| Proxy, cold (every request a miss), 1 MiB | 28 | 702.2 | 731.2 | 738.5 | 1000 | 0 | 302 |
| Proxy, warm (every request a hit), 1 MiB | 2,166 | 9.0 | 11.2 | 17.2 | 0 | 0 | 302 |

Simultaneous requests for one uncached URL (a cache stampede), origin latency 50 ms:

| Concurrent clients | Requests that reached the origin |
| ---: | ---: |
| 10 | 1 |
| 100 | 1 |

## What the numbers say

- **Hits are about 20 times faster.** With 1 KiB bodies, a warm cache answered about 8,200
  requests per second with a median of 2.4 ms, against about 380 per second and 52 ms straight from
  the origin. Once the response is cached, the origin's 50 ms latency disappears.
- **A miss costs about a millisecond.** The cold 1 KiB run's median was 53.2 ms against 52.0 ms
  direct, which is the price of looking up, forwarding, storing and relaying.
- **Stampedes collapse to one origin request.** 100 clients asking for the same uncached URL at the
  same moment produced a single origin request; the other 99 waited for it.
- **Memory stays bounded.** The cold 1 MiB run cached 1,000 distinct 1 MiB responses, about 1 GB of
  data, yet the proxy peaked at about 302 MiB, which is the default 256 MiB cache limit plus the
  interpreter. The least recently used entries were evicted to stay under the limit.

## Caveats

- At 64 KiB and 1 MiB the direct runs are slower than the cold proxy runs. The proxy does not make
  the origin faster; the test origin is a single Python process and is the bottleneck when it sends
  large bodies, and the proxy's pooled keep-alive connections spread that work differently from 20
  direct clients. Treat the large-body direct and cold rows as limited by the test origin.
- Everything runs on loopback, so there is no network latency or bandwidth limit between the
  pieces. On a real network, the gap between hits and misses grows with the distance to the origin.
- One run per scenario; expect a few percent of variation between runs.
