# Benchmarks

These numbers come from [`bench/benchmark.py`](../bench/benchmark.py), run on the machine described
below. They show what the cache does under controlled conditions; they are not a claim about any
particular production workload. Rerun them on your own hardware with `make bench`.

## Method

- A local origin ([`bench/origin.py`](../bench/origin.py)) answers every request after a fixed
  **50 ms** delay, with a body of the requested size and `Cache-Control: max-age=300`.
- The origin, the proxy and the load generator are three separate processes on the same machine,
  talking over `127.0.0.1`. The load generator shares the CPUs with both servers, so absolute
  throughput is lower than it would be with a separate client machine.
- **Latency and throughput.** Each scenario sends 1,000 GET requests from 20 concurrent clients,
  at 1 KiB, 64 KiB and 1 MiB:
  - **Direct to origin**: no proxy, the baseline.
  - **Proxy, cold**: every request has a different query string, so every request is a miss. This
    is the proxy's overhead.
  - **Proxy, warm**: one request fills the cache, then every request is a hit.

  Each scenario runs three times with a fresh proxy, persistence off and default limits. The
  table shows the median of each figure across the three runs (errors are summed, and peak memory
  is the highest of the three).
- **Many large misses at once.** 20, 50 or 100 clients each ask, at the same moment, for a
  different 9 MiB response (just under the default 10 MiB `--max-body-bytes`, so each one would
  be buffered and cached), once with the default 128 MiB `--max-buffered-bytes` and once with it
  set so high that it never applies.
- **Persistence.** 200 different 1 MiB responses are cached, then the proxy idles for three
  seconds, with no cache file and with one saved every second. A new proxy is then started from
  that file and asked for the same 200 URLs.
- Peak memory is the proxy process's `VmHWM` from `/proc`; memory "after" is `VmRSS`.

## Results

Run on Linux-6.18.44-fc-v3140-x86_64-with-glibc2.39, Python 3.13.18, aiohttp 3.14.5, 4 CPUs,
2026-12-20, version 3.0.0.

### Latency and throughput (median of 3 runs)

| Scenario | Requests/s | p50 ms | p95 ms | p99 ms | Origin requests | Errors | Proxy peak RSS MiB |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Direct to origin, 1 KiB | 383 | 51.9 | 53.6 | 56.9 | 1000 | 0 | n/a |
| Proxy, cold (every request a miss), 1 KiB | 365 | 54.2 | 58.2 | 66.3 | 1000 | 0 | 45 |
| Proxy, warm (every request a hit), 1 KiB | 6,064 | 3.0 | 4.3 | 6.0 | 0 | 0 | 45 |
| Direct to origin, 64 KiB | 383 | 52.0 | 54.0 | 56.9 | 1000 | 0 | n/a |
| Proxy, cold (every request a miss), 64 KiB | 362 | 54.6 | 58.3 | 70.0 | 1000 | 0 | 107 |
| Proxy, warm (every request a hit), 64 KiB | 5,754 | 3.2 | 5.0 | 6.0 | 0 | 0 | 107 |
| Direct to origin, 1 MiB | 374 | 52.5 | 57.8 | 67.3 | 1000 | 0 | n/a |
| Proxy, cold (every request a miss), 1 MiB | 340 | 55.1 | 78.5 | 109.2 | 1000 | 0 | 306 |
| Proxy, warm (every request a hit), 1 MiB | 1,606 | 12.2 | 16.6 | 17.6 | 0 | 0 | 306 |

### Cache stampede

Simultaneous requests for one uncached URL:

| Concurrent clients | Requests that reached the origin |
| ---: | ---: |
| 10 | 1 |
| 100 | 1 |

### Many large misses at once

| Concurrent 9 MiB misses | Buffering budget | Proxy peak RSS MiB | Streamed instead | Cached | Seconds | Errors |
| ---: | --- | ---: | ---: | ---: | ---: | ---: |
| 20 | 128 MiB (default) | 277 | 6 | 14 | 0.5 | 0 |
| 20 | off | 367 | 0 | 20 | 0.5 | 0 |
| 50 | 128 MiB (default) | 285 | 36 | 14 | 1.0 | 0 |
| 50 | off | 761 | 0 | 28 | 1.3 | 0 |
| 100 | 128 MiB (default) | 284 | 86 | 14 | 1.5 | 0 |
| 100 | off | 1,219 | 0 | 28 | 2.3 | 0 |

### Persistence

200 different 1 MiB responses (200 MiB) cached, then three seconds idle:

| Cache file | Proxy RSS after, MiB | Proxy peak RSS MiB |
| --- | ---: | ---: |
| None | 250 | 250 |
| Saved every second | 250 | 255 |

Restarting from that file:

| File size MiB | Start-up until healthy, s | Peak RSS after loading, MiB | Entries restored | Origin requests for the same 200 URLs | Errors |
| ---: | ---: | ---: | ---: | ---: | ---: |
| 267 | 1.6 | 248 | 200 | 0 | 0 |

## What the numbers say

- **Hits are about 17 times faster.** With 1 KiB bodies, a warm cache answered about 6,100
  requests per second with a median of 3.0 ms, against about 380 per second and 51.9 ms straight
  from the origin. Once the response is cached, the origin's 50 ms latency disappears.
- **A miss costs 2 to 3 ms.** The cold 1 KiB median was 54.2 ms against 51.9 ms direct: the price
  of looking up, forwarding, storing and relaying. With 1 MiB bodies the tail grows (p99 109 ms
  against 67 ms), because each miss also copies the body into the cache and evicts older entries.
- **Stampedes collapse to one origin request.** 100 clients asking for the same uncached URL at the
  same moment produced a single origin request; the other 99 waited for it.
- **The buffering budget holds memory flat.** With 100 simultaneous 9 MiB misses, the proxy peaked
  at 284 MiB with the default budget, about the same as with 20, against 1.2 GiB without it.
  The cost is that responses beyond the budget are streamed and not cached (86 of 100 here), and
  the next request for them is a miss again.
- **The cache limit holds.** The cold 1 MiB runs cached 1,000 distinct 1 MiB responses, about
  1 GB, and the proxy peaked at about 306 MiB: the 256 MiB cache limit plus the interpreter.
  Without the budget, the 100-miss run still cached only 28 of the 9 MiB responses for the same
  reason.
- **Saving costs almost no extra memory.** Saving 200 MiB every second raised peak memory from 250
  to 255 MiB, and a restart from the 267 MiB file took 1.6 s and answered all 200 URLs from the
  cache. Before 3.0.0 the file was encoded as one JSON document, and the same test peaked at
  516 MiB while saving and 577 MiB while loading.

## Caveats

- Everything runs on loopback, so there is no network latency or bandwidth limit between the
  pieces. On a real network, the gap between hits and misses grows with the distance to the origin.
- The load generator, written in Python like the proxy, competes with it for the same 4 CPUs.
  Warm-cache throughput in particular is partly a measure of the client.
- Three runs per scenario is enough to smooth out one-off stalls, not to give confidence
  intervals; expect a few percent of variation between runs and machines.
- The 2.0.0 report showed large-body direct runs slower than cold proxy runs. That came from the
  test origin rebuilding every body on each request, fixed in 3.0.0; the figures above are with
  the fixed origin.
