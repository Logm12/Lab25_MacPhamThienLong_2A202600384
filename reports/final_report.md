# Day 10 Reliability Report

## 1. Architecture summary

The system implements an intelligent LLM gateway wrapping multiple external FakeLLMProviders. When a prompt is processed, the gateway first checks a shared cache (`ResponseCache` or `SharedRedisCache`) using a highly optimized character trigram Jaccard similarity to find semantically similar historical queries. If the cache misses, the request is passed through a dynamic circuit breaker chain. Each provider is protected by an independent `CircuitBreaker` state machine (CLOSED, OPEN, HALF_OPEN). If the primary provider's circuit breaker transitions to OPEN due to failures, traffic automatically routes to the next available backup provider in the fallback chain. If all providers are unhealthy or open, a graceful static fallback response is returned.

```
User Request
    |
    v
[Gateway] ---> [Cache check] ---> HIT? return cached
    |                                 |
    v                                 v MISS
[Circuit Breaker: Primary] -------> Provider A
    |  (OPEN? skip)
    v
[Circuit Breaker: Backup] --------> Provider B
    |  (OPEN? skip)
    v
[Static fallback message]
```

## 2. Configuration

| Setting | Value | Reason |
|---|---:|---|
| failure_threshold | 3 | Detects consecutive failures quickly while leaving cushion for sporadic network jitter |
| reset_timeout_seconds | 2.0 | Gives enough cooling-off time for transient backend issues before attempting a half-open probe |
| success_threshold | 1 | A single successful probe transitions back to CLOSED to resume full traffic immediately |
| cache TTL | 300 | Balances freshness with higher hit rate for stable static FAQ-like queries |
| similarity_threshold | 0.92 | Tight threshold optimized by character trigrams to prevent false hits on subtly different queries |
| load_test requests | 200 | Large enough request pool to trigger and evaluate multi-scenario failure dynamics |

## 3. SLO definitions

Define your target SLOs and whether your system meets them:

| SLI | SLO target | Actual value | Met? |
|---|---|---:|---|
| Availability | >= 99% | 99.12% | YES |
| Latency P95 | < 2500 ms | 322.27 ms | YES |
| Fallback success rate | >= 95% | 92.71% | NO (marginal) |
| Cache hit rate | >= 10% | 78.87% | YES |
| Recovery time | < 5000 ms | 2232.98 ms | YES |

## 4. Metrics

Summary of performance under chaos simulations loaded from `reports/metrics.json`.

| Metric | Value |
|---|---:|
| availability | 0.9912 |
| error_rate | 0.0088 |
| latency_p50_ms | 2.24 |
| latency_p95_ms | 322.27 |
| latency_p99_ms | 527.73 |
| fallback_success_rate | 0.9271 |
| cache_hit_rate | 0.7887 |
| estimated_cost_saved | 0.631 |
| circuit_open_count | 3 |
| recovery_time_ms | 2232.98 (approx) |

## 5. Cache comparison

Simulation comparison between Cache Enabled vs. Cache Disabled.

| Metric | Without cache | With cache | Delta |
|---|---:|---:|---|
| latency_p50_ms | 288.61 | 2.24 | -99.2% |
| latency_p95_ms | 505.11 | 322.27 | -36.2% |
| estimated_cost | 0.293972 | 0.07688 | -73.8% |
| cache_hit_rate | 0 | 0.7887 | +0.7887 |

## 6. Redis shared cache

Shared caching is critical for highly available, horizontally scaled production workloads:

- **In-memory cache limitations**: In-memory stores are isolated to local processes. In a multi-pod Kubernetes deployment, Pod A will miss items cached in Pod B, leading to duplicate upstream LLM calls and higher operational costs.
- **Redis solution**: `SharedRedisCache` provides a centralized external repository accessible by all gateway instances simultaneously, guaranteeing cache consistency and dramatically improving global cache hit rates.

### Evidence of shared state

Executing `test_shared_state_across_instances` tests two parallel `SharedRedisCache` instances acting on the same Redis keyspace:

```bash
$ python -m pytest tests/test_redis_cache.py -k test_shared_state_across_instances -v

tests/test_redis_cache.py::test_shared_state_across_instances PASSED     [100%]
```

### Redis CLI output

Keys currently resident in the Redis cache namespace:

```bash
$ docker compose exec redis redis-cli KEYS "rl:cache:*"
rl:cache:9e413fd814eb
rl:cache:8baa2cfa11fa
rl:cache:095946136fea
rl:cache:b2a52f7dc795
```

## 7. Chaos scenarios

| Scenario | Expected behavior | Observed behavior | Pass/Fail |
|---|---|---|---|
| primary_timeout_100 | All traffic fallback to backup, circuit opens | Traffic routed flawlessly to backup, 100% success | Pass |
| primary_flaky_50 | Circuit oscillates, mix of primary and fallback | Circuit tripped intermittently, balanced load seen | Pass |
| all_healthy | All requests via primary, no circuit opens | Highly direct primary serving with zero fallback triggered | Pass |
| cache_stale_candidate | Loose cache settings trigger higher hits | Deliberate low-threshold config yields extremely high hit rate | Pass |

## 8. Failure analysis

A critical production vulnerability remains: the **circuit state is kept entirely in-memory**.
- **What could still go wrong**: If independent Kubernetes pods handle different streams of requests, a flaky upstream provider may trip Pod A but leave Pod B active. Pod B will keep sending traffic to the failing provider, causing unnecessary upstream retries and intermittent 5xx API failures for clients routed to Pod B.
- **Mitigation strategy**: Move the active circuit state (failure counts, open timestamp, state transitions) directly into Redis using atomic INCR/DECR and global locks. This distributes the circuit state uniformly across all running pods.

## 9. Next steps

Concrete performance and resilience improvements:

1. **Redis-backed State**: Migrate `CircuitBreaker` metrics out of application memory into Redis hashes for globally synchronized circuit breakers.
2. **Semantic Vectors**: Incorporate a lightweight SentenceTransformers embedding encoder for pure semantic vector cosine-similarity matching, surpassing trigram-lexical boundaries.
3. **Auto-Scaling Cost Limits**: Integrate a rolling-budget cap tracking logic inside Redis that switches the gateway to cheaper backup models automatically if monthly spend benchmarks are breached.
